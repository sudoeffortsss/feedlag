"""What a million updates cost on AWS, counted and not guessed.

    python infra/aws/cost.py release/tapes/2026-12-26-one-hour.jsonl.gz

The recorded hour goes through the real poller, the real worker and our real code for DynamoDB and
S3, on a stand-in for AWS, while the status page and the watcher outside look on as often as they
always do. Every request is counted, and so is the size of what it wrote, because AWS charges by the
kilobyte. The queue runs in memory and its requests are counted as SQS would.
"""

from __future__ import annotations

import gzip
import json
import sys
from collections import Counter
from collections.abc import Sequence
from math import ceil
from pathlib import Path
from typing import Any

import boto3
import orjson
from moto import mock_aws

from feedlag import books, outside, status
from feedlag.adapters.aws import DynamoLedger, S3Raw, make_tables
from feedlag.adapters.memory import JumpClock, MemoryQueue
from feedlag.core.people import People
from feedlag.onebox import OneBox
from feedlag.ports import Job, Update
from tools.tape import TapeNpm

# Dollars for one, in us-east-1, from AWS's public price files of December 10 and 14, 2026:
# https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/index.json
PRICES = {
    "S3, files written": 0.005 / 1_000,
    "S3, files read": 0.0004 / 1_000,
    "DynamoDB, kilobytes written": 0.625 / 1_000_000,
    "DynamoDB, reads": 0.125 / 1_000_000,
    "SQS, requests": 0.40 / 1_000_000,
}
FILES, OPENED, WRITTEN, READ, ASKED = PRICES


def size(value: dict[str, Any]) -> int:
    """Bytes, as DynamoDB counts them."""
    [(kind, x)] = value.items()
    if kind == "S":
        return len(x.encode())
    if kind == "N":
        return len(x) // 2 + 2
    if kind == "L":
        return 3 + sum(1 + size(y) for y in x)
    return 1


def item_size(item: dict[str, Any]) -> int:
    return sum(len(name.encode()) + size(value) for name, value in item.items())


class Meter:
    def __init__(self) -> None:
        self.units: Counter[str] = Counter()
        self._shelves: dict[tuple[str, str], str | None] = {}  # what the index holds of each line

    def before(self, params: dict[str, Any], context: dict[str, Any], **_: Any) -> None:
        context["asked"] = params["body"]

    def after(self, model: Any, parsed: Any, context: Any, http_response: Any, **_: Any) -> None:
        fine = http_response.status_code == 200
        if model.name in ("PutObject", "ListObjectsV2"):  # a list costs as much as a file
            self.units[FILES] += 1
        elif model.name == "GetObject":
            self.units[OPENED] += 1
        elif model.name in ("PutItem", "UpdateItem"):
            item = json.loads(context["asked"]).get("Item") or parsed.get("Attributes") or {}
            self.units[WRITTEN] += max(1, ceil(item_size(item) / 1024))
            if fine and "sk" in item:  # the index: one write to take a line out, one to put it in
                line, shelf = (item["pk"]["S"], item["sk"]["N"]), item.get("shelf", {}).get("S")
                was, self._shelves[line] = self._shelves.get(line), shelf
                if was != shelf:
                    self.units[WRITTEN] += (was is not None) + (shelf is not None)
        elif model.name == "GetItem":
            self.units[READ] += max(1, ceil(item_size(parsed.get("Item") or {}) / 4096))
        elif model.name == "BatchGetItem":
            [keys] = json.loads(context["asked"])["RequestItems"].values()
            self.units[READ] += len(keys["Keys"])
        elif model.name in ("Query", "Scan"):
            read = sum(item_size(x) for x in parsed.get("Items", []))
            self.units[READ] += max(1, ceil(read / 8192))
        else:
            raise NotImplementedError(f"nobody has looked up what {model.name} costs")


class CountedQueue(MemoryQueue):
    """Counts what SQS would. It sends ten at a time, and hands out at worst one by one."""

    def __init__(self, clock: JumpClock, meter: Meter) -> None:
        super().__init__(clock)
        self.units = meter.units

    def put(self, updates: Sequence[Update], wait: float) -> None:
        self.units[ASKED] += ceil(len(updates) / 10)
        super().put(updates, wait)

    def take(self, most: int) -> list[Job]:
        jobs = super().take(most)
        self.units[ASKED] += len(jobs)
        return jobs

    def done(self, job: Job) -> None:
        self.units[ASKED] += 1
        super().done(job)

    def later(self, job: Job, wait: float) -> None:
        self.units[ASKED] += 1
        super().later(job, wait)


def count(tape: Path) -> tuple[Counter[str], int]:
    with gzip.open(tape, "rb") as lines:
        start = float(orjson.loads(next(iter(lines)))["at"])
    meter, clock = Meter(), JumpClock(start)
    npm = TapeNpm(tape, clock, start)
    with mock_aws():
        aws = boto3.Session("x", "x", region_name="us-east-1")
        table, bucket = aws.client("dynamodb"), aws.client("s3")
        make_tables(aws.client("sqs"), table, bucket, "feedlag")
        for client in (table, bucket):
            client.meta.events.register("before-call", meter.before)
            client.meta.events.register("after-call", meter.after)
        ledger, raw = DynamoLedger(table, "feedlag"), S3Raw(bucket, "feedlag")
        box = OneBox(npm, clock, People(b"0" * 16), ledger=ledger, raw=raw)  # type: ignore[arg-type]
        box.queue = box.poller.queue = CountedQueue(clock, meter)
        for minute in range(ceil(npm.length / 60) + 6):  # a little longer, for the last ones
            box.run(start + 60 * (minute + 1), finish=False)
            status.write_down(ledger, box.queue, clock.now())
            if minute % 10 == 0:
                outside.look(ledger, raw, clock.now())
        box.run(clock.now())  # and to the end with those that are still waiting
        updates = books.first_book(ledger, raw).seen  # what the daily check reads
        return meter.units, updates


def main() -> None:
    units, updates = count(Path(sys.argv[1]))
    whole = 0.0
    for what, price in PRICES.items():
        million = units[what] / updates * 1_000_000 * price
        whole += million
        print(
            f"{what:30} {units[what] / updates:6.2f} for one update   ${million:5.2f} for a million"
        )
    print(f"{'together':30} {'':22}   ${whole:5.2f} for a million, from {updates:,} updates")


if __name__ == "__main__":
    main()
