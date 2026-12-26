"""The queue on SQS, the ledger on DynamoDB, the raw lines on S3."""

from __future__ import annotations

import gzip
import hashlib
import math
import time
import uuid
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import asdict
from itertools import batched
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import orjson
from botocore.exceptions import ClientError

from ..core.record import Record
from ..ports import (
    PUT_BACK,
    SEEN,
    Counts,
    Entry,
    Job,
    NotQueued,
    Position,
    State,
    Update,
    ending,
)

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.client import DynamoDBClient
    from mypy_boto3_s3.client import S3Client
    from mypy_boto3_sqs.client import SQSClient

LONGEST_DELAY = 900  # SQS will not hold a new message back for more than 15 minutes


class SqsQueue:
    def __init__(self, client: SQSClient, url: str, *, hold: int = 180, listen: int = 10) -> None:
        self.client, self.url, self.hold, self.listen = client, url, hold, listen

    def put(self, updates: Sequence[Update], wait: float) -> None:
        """Ten at a time. The call can succeed while single messages in it fail, so look inside."""
        delay, refused = min(LONGEST_DELAY, math.ceil(wait)), list[Update]()
        for ten in batched(updates, 10, strict=False):
            left = {
                str(i): {
                    "Id": str(i),
                    "DelaySeconds": delay,
                    "MessageBody": orjson.dumps(asdict(update)).decode(),
                }
                for i, update in enumerate(ten)
            }
            for pause in (0.2, 0.4, 0.8, 0.0):
                sent = self.client.send_message_batch(
                    QueueUrl=self.url,
                    Entries=list(left.values()),  # type: ignore[arg-type]
                )
                left = {bad["Id"]: left[bad["Id"]] for bad in sent.get("Failed", [])}
                if not left:
                    break
                time.sleep(pause)
            refused += [ten[int(i)] for i in left]
        if refused:
            raise NotQueued(refused)

    def take(self, most: int) -> list[Job]:
        """Wait up to `listen` seconds for work. Nobody else sees these for `hold` seconds."""
        got = self.client.receive_message(
            QueueUrl=self.url,
            MaxNumberOfMessages=min(10, most),
            WaitTimeSeconds=self.listen,
            VisibilityTimeout=self.hold,
        )
        return [
            Job(Update(**orjson.loads(m["Body"])), m["ReceiptHandle"])
            for m in got.get("Messages", [])
        ]

    def done(self, job: Job) -> None:
        self.client.delete_message(QueueUrl=self.url, ReceiptHandle=job.receipt)

    def later(self, job: Job, wait: float) -> None:
        """Put this one message back until `wait` has passed. The others are not held up."""
        self.client.change_message_visibility(
            QueueUrl=self.url, ReceiptHandle=job.receipt, VisibilityTimeout=math.ceil(wait)
        )

    def counts(self) -> Counts:
        """SQS calls these approximate, and they are. Good for a graph, not for bookkeeping."""
        got = self.client.get_queue_attributes(QueueUrl=self.url, AttributeNames=["All"])
        n = got["Attributes"]
        waiting = int(n["ApproximateNumberOfMessagesNotVisible"])
        delayed = int(n["ApproximateNumberOfMessagesDelayed"])
        return Counts(ready=int(n["ApproximateNumberOfMessages"]), held=waiting + delayed)


def _ms(t: float) -> int:
    return round(t * 1000)


def _pack(value: Any) -> dict[str, Any]:
    """Python value -> DynamoDB's typed form. Only the few types the ledger uses."""
    match value:
        case bool():
            return {"BOOL": value}
        case int():
            return {"N": str(value)}
        case str():
            return {"S": value}
        case list() | tuple():
            return {"L": [_pack(x) for x in value]}
    raise TypeError(type(value))


def _unpack(value: Any) -> Any:
    [(kind, raw)] = value.items()
    match kind:
        case "N":
            return int(raw)
        case "L":
            return [_unpack(x) for x in raw]
        case _:
            return raw


class DynamoLedger:
    """One line per update, keyed by package and revision, so the same update never gets two lines.

    A line that still needs attention also says which shelf it is on: open, or parked. The index is
    built on that field and finished lines do not have it. So the index stays small, and "which one
    is oldest" is a cheap question however long the table gets.
    """

    INDEX = "shelf-by-age"

    def __init__(self, client: DynamoDBClient, table: str, *, keep_days: int = 35) -> None:
        self.client, self.table, self.keep = client, table, keep_days * 86_400
        self.me = uuid.uuid4().hex

    # Writing down updates

    def known(self, updates: Sequence[Update]) -> set[tuple[str, int]]:
        return set(self.states([(u.package, u.rev) for u in updates]))

    def states(self, keys: Sequence[tuple[str, int]]) -> dict[tuple[str, int], State]:
        return {
            (i["pk"]["S"], int(i["sk"]["N"])): State(i["state"]["S"])
            for i in self._read(list(dict.fromkeys(keys)))
        }

    def announce(self, update: Update, next_at: float) -> bool:
        try:
            self.client.put_item(
                TableName=self.table,
                Item={
                    **_key(update.package, update.rev),
                    **{k: _pack(v) for k, v in _facts(update).items()},
                    "next_at": _pack(_ms(next_at)),
                    "log": _pack([[_ms(update.seen_at), SEEN]]),
                },
                ConditionExpression="attribute_not_exists(pk)",
            )
        except self.client.exceptions.ConditionalCheckFailedException:
            return False
        return True

    def find(self, package: str, rev: int) -> Entry | None:
        got = self.client.get_item(
            TableName=self.table, Key=_key(package, rev), ConsistentRead=True
        ).get("Item")
        return _entry(got) if got else None

    def history(self, package: str) -> list[Entry]:
        pages = self.client.get_paginator("query").paginate(
            TableName=self.table,
            KeyConditionExpression="pk = :package",
            ExpressionAttributeValues={":package": {"S": package}},
            ConsistentRead=True,
        )
        return [_entry(item) for page in pages for item in page["Items"]]

    def start(self, update: Update, who: str, now: float, hold: float = 0.0) -> Entry:
        entry = self.find(update.package, update.rev)
        if entry is not None and entry.state is not State.OPEN:
            return entry
        died = 1 if entry is not None and entry.held_by and now >= entry.held_until else 0
        event = f"{entry.held_by} never came back" if entry is not None and died else ""
        facts = {k: v for k, v in _facts(update).items() if k != "shelf"}
        try:
            got = self._change(
                update,
                "SET held_by = :who, held_until = :until, shelf = :open, "
                + ", ".join(f"#{k} = if_not_exists(#{k}, :{k})" for k in facts)
                + ", #log = list_append(if_not_exists(#log, :none), :line)"
                + " ADD deaths :died",
                names={"#log": "log", **{f"#{k}": k for k in facts}},
                values={
                    ":who": who,
                    ":until": _ms(now + hold),
                    ":open": OPEN,
                    ":none": [],
                    ":line": [[_ms(now), event]] if event else [],
                    ":died": died,
                    **{f":{k}": v for k, v in facts.items()},
                },
                only_if="attribute_not_exists(pk) OR shelf = :open",
            )
        except self.client.exceptions.ConditionalCheckFailedException:
            closed = self.find(update.package, update.rev)  # closed between the two calls
            assert closed is not None
            return closed
        return _entry(got)

    def note(self, update: Update, event: str, now: float, next_at: float) -> None:
        self._sign_off(update, event, now, next_at, tries=1)

    def release(self, update: Update, event: str, now: float, next_at: float) -> None:
        self._sign_off(update, event, now, next_at, tries=0)

    def settle(
        self, update: Update, state: State, now: float, *, got_rev: int | None, reason: str = ""
    ) -> bool:
        how = "SET #state = :state, settled_at = :now, got_rev = :got, reason = :reason"
        values = {
            ":open": OPEN,
            ":state": state.value,
            ":now": _ms(now),
            ":got": -1 if got_rev is None else got_rev,
            ":reason": reason,
            ":line": [[_ms(now), ending(state, got_rev, reason)]],
        }
        if state is State.PARKED:  # stays until a person has looked at it
            how += ", shelf = :parked, #log = list_append(#log, :line) REMOVE held_by, held_until"
            values[":parked"] = PARKED
        else:
            how += (
                ", forget_at = :forget, #log = list_append(#log, :line)"
                " REMOVE shelf, held_by, held_until"
            )
            values[":forget"] = int(now) + self.keep
        try:
            self._change(
                update,
                how,
                names={"#state": "state", "#log": "log"},
                values=values,
                only_if="shelf = :open",
            )
        except self.client.exceptions.ConditionalCheckFailedException:
            return False
        return True

    def reopen(self, update: Update, now: float) -> bool:
        try:
            self._change(
                update,
                "SET #state = :open, shelf = :open, tries = :zero, deaths = :zero,"
                " next_at = :now, #log = list_append(#log, :line) REMOVE settled_at, reason",
                names={"#state": "state", "#log": "log"},
                values={
                    ":open": OPEN,
                    ":parked": PARKED,
                    ":zero": 0,
                    ":now": _ms(now),
                    ":line": [[_ms(now), PUT_BACK]],
                },
                only_if="shelf = :parked",
            )
        except self.client.exceptions.ConditionalCheckFailedException:
            return False
        return True

    # Reading it back

    def count(self, state: State) -> int:
        pages = self.client.get_paginator("query").paginate(
            TableName=self.table,
            IndexName=self.INDEX,
            KeyConditionExpression="shelf = :shelf",
            ExpressionAttributeValues={":shelf": {"S": state.value}},
            Select="COUNT",
        )
        return sum(page["Count"] for page in pages)

    def oldest(self, state: State, most: int) -> list[Entry]:
        """The index runs a moment behind the table, so each line is read again from the table."""
        got = self.client.query(
            TableName=self.table,
            IndexName=self.INDEX,
            KeyConditionExpression="shelf = :shelf",
            ExpressionAttributeValues={":shelf": {"S": state.value}},
            Limit=most,
        )
        return [
            _entry(item)
            for item in self._read([(i["pk"]["S"], int(i["sk"]["N"])) for i in got["Items"]])
            if item["state"]["S"] == state.value
        ]

    def everything(self) -> Iterator[Entry]:
        pages = self.client.get_paginator("scan").paginate(
            TableName=self.table, ConsistentRead=True
        )
        for page in pages:
            for item in page["Items"]:
                if not item["pk"]["S"].startswith("#"):
                    yield _entry(item)

    # Our place in the feed

    def load_position(self) -> Position | None:
        got = self.client.get_item(
            TableName=self.table, Key=_key(POSITION, 0), ConsistentRead=True
        ).get("Item")
        if not got:
            return None
        x = {k: _unpack(v) for k, v in got.items()}
        trail = tuple((t / 1000, seq) for t, seq in x["trail"])
        since, read_at = x["since"] / 1000, x["read_at"] / 1000
        return Position(x["seq"], since, trail, x["began"], x["seen"], read_at)

    def save_position(self, position: Position, previous: Position | None) -> bool:
        check: dict[str, Any] = {"ConditionExpression": "attribute_not_exists(pk)"}
        if previous is not None:
            check = {
                "ConditionExpression": "seq = :was",
                "ExpressionAttributeValues": {":was": _pack(previous.seq)},
            }
        try:
            self.client.put_item(
                TableName=self.table,
                Item={
                    **_key(POSITION, 0),
                    "seq": _pack(position.seq),
                    "since": _pack(_ms(position.watching_since)),
                    "trail": _pack([[_ms(t), seq] for t, seq in position.trail]),
                    "began": _pack(position.began),
                    "seen": _pack(position.seen),
                    "read_at": _pack(_ms(position.read_at)),
                    "by": _pack(self.me),
                },
                **check,
            )
        except self.client.exceptions.ConditionalCheckFailedException:
            # If an answer gets lost on the way, the library sends the same write again. The second
            # one is refused because the first went through, and that is not somebody else.
            there = self.client.get_item(
                TableName=self.table, Key=_key(POSITION, 0), ConsistentRead=True
            ).get("Item", {})
            ours = {"seq": _pack(position.seq), "by": _pack(self.me)}
            return all(there.get(k) == v for k, v in ours.items())
        return True

    # Totals per day, and what drills and checks found

    def add_up(self, what: str, day: int, n: int) -> None:
        self.client.update_item(
            TableName=self.table,
            Key=_key(f"#total-{what}", day),
            UpdateExpression="ADD n :n SET forget_at = :forget",
            ExpressionAttributeValues={":n": _pack(n), ":forget": _pack(day * 86_400 + self.keep)},
        )

    def added_up(self, what: str, since_day: int) -> dict[int, int]:
        got = self.client.query(
            TableName=self.table,
            KeyConditionExpression="pk = :what AND sk >= :since",
            ExpressionAttributeValues={
                ":what": {"S": f"#total-{what}"},
                ":since": {"N": str(since_day)},
            },
        )
        return {int(i["sk"]["N"]): int(i["n"]["N"]) for i in got["Items"]}

    def keep_report(self, kind: str, at: float, body: dict[str, Any]) -> None:
        self.client.put_item(
            TableName=self.table,
            Item={
                **_key(f"#report-{kind}", _ms(at)),
                "body": {"S": orjson.dumps(body).decode()},
                "forget_at": _pack(int(at) + self.keep),
            },
        )

    def reports(self, kind: str, most: int) -> list[dict[str, Any]]:
        got = self.client.query(
            TableName=self.table,
            KeyConditionExpression="pk = :kind",
            ExpressionAttributeValues={":kind": {"S": f"#report-{kind}"}},
            ScanIndexForward=False,
            Limit=most,
        )
        return [
            {"at": int(i["sk"]["N"]) / 1000, **orjson.loads(i["body"]["S"])} for i in got["Items"]
        ]

    # Helpers

    def _read(self, keys: Sequence[tuple[str, int]]) -> list[dict[str, Any]]:
        """Many lines at once, in the order asked for. Lines that do not exist are left out."""
        found: dict[tuple[str, int], dict[str, Any]] = {}
        for start in range(0, len(keys), 100):
            ask: dict[str, Any] = {
                self.table: {
                    "Keys": [_key(p, r) for p, r in keys[start : start + 100]],
                    "ConsistentRead": True,
                }
            }
            pause = 0.0
            while ask:  # when DynamoDB has too much to do, it answers only part of the question
                time.sleep(pause)
                pause = min(1.0, 2 * pause or 0.05)
                got = self.client.batch_get_item(RequestItems=ask)
                for item in got["Responses"].get(self.table, []):
                    found[item["pk"]["S"], int(item["sk"]["N"])] = item
                ask = got.get("UnprocessedKeys") or {}
        return [found[key] for key in keys if key in found]

    def _sign_off(
        self, update: Update, event: str, now: float, next_at: float, *, tries: int
    ) -> None:
        try:
            self._change(
                update,
                "SET next_at = :next, #log = list_append(#log, :line)"
                " REMOVE held_by, held_until ADD tries :tries",
                names={"#log": "log"},
                values={
                    ":next": _ms(next_at),
                    ":line": [[_ms(now), event]],
                    ":tries": tries,
                    ":open": OPEN,
                },
                only_if="shelf = :open",
            )
        except self.client.exceptions.ConditionalCheckFailedException:
            return  # another copy of the message closed the line while we were asking

    def _change(
        self,
        update: Update,
        how: str,
        *,
        names: dict[str, str],
        values: dict[str, Any],
        only_if: str,
    ) -> dict[str, Any]:
        return self.client.update_item(
            TableName=self.table,
            Key=_key(update.package, update.rev),
            UpdateExpression=how,
            ConditionExpression=only_if,
            ExpressionAttributeNames=names,
            ExpressionAttributeValues={k: _pack(v) for k, v in values.items()},
            ReturnValues="ALL_NEW",
        )["Attributes"]


POSITION = "#position"  # no package name starts with "#"
OPEN, PARKED = State.OPEN.value, State.PARKED.value


def _key(package: str, rev: int) -> dict[str, Any]:
    return {"pk": {"S": package}, "sk": {"N": str(rev)}}


def _facts(update: Update) -> dict[str, Any]:
    return {
        "seq": update.seq,
        "deleted": update.deleted,
        "seen_at": _ms(update.seen_at),
        "state": OPEN,
        "shelf": OPEN,
    }


def _entry(item: dict[str, Any]) -> Entry:
    x = {k: _unpack(v) for k, v in item.items()}
    settled, got = x.get("settled_at"), x.get("got_rev", -1)
    return Entry(
        update=Update(x["pk"], x["sk"], x["seq"], x["deleted"], x["seen_at"] / 1000),
        state=State(x["state"]),
        tries=x.get("tries", 0),
        deaths=x.get("deaths", 0),
        held_by=x.get("held_by", ""),
        held_until=x.get("held_until", 0) / 1000,
        got_rev=None if got < 0 else got,
        reason=x.get("reason", ""),
        next_at=x.get("next_at", 0) / 1000,
        settled_at=None if settled is None else settled / 1000,
        log=[(t / 1000, event) for t, event in x.get("log", [])],
    )


class S3Raw:
    """Every feed line as it came, and every record as it was, so all of it can be run again."""

    def __init__(self, client: S3Client, bucket: str) -> None:
        self.client, self.bucket = client, bucket

    def keep_page(self, updates: Sequence[Update]) -> None:
        """After a crash the same stretch is read again, and a package may have moved on by then.

        The name says what is inside, so the second page never lands on top of the first.
        """
        body = _pack_lines(asdict(u) for u in updates)
        first, last = min(u.seq for u in updates), max(u.seq for u in updates)
        name = f"{first}-{last}-{hashlib.sha256(body).hexdigest()[:12]}.jsonl.gz"
        self.client.put_object(
            Bucket=self.bucket, Key=f"{_hour(updates[0].seen_at)}/{name}", Body=body
        )

    def keep_record(self, update: Update, record: Record) -> None:
        # The revision is padded so that a plain listing comes back in order.
        key = f"{_folder(update.package)}{record['rev']:08d}.json.gz"
        self.client.put_object(Bucket=self.bucket, Key=key, Body=_pack_lines([record]))

    def pages(self, since: float = 0.0) -> Iterable[list[Update]]:
        for lines in self._read("pages/", _hour(since)):
            yield [Update(**line) for line in lines]

    def kept(self, package: str | None = None) -> Iterable[Record]:
        for lines in self._read("records/" if package is None else _folder(package)):
            yield from lines

    def _read(self, folder: str, after: str = "") -> Iterator[list[Any]]:
        """What is in each file of a folder, one entry for each line."""
        for page in self.client.get_paginator("list_objects_v2").paginate(
            Bucket=self.bucket, Prefix=folder, StartAfter=after
        ):
            for item in page.get("Contents", []):
                body = self.client.get_object(Bucket=self.bucket, Key=item["Key"])["Body"].read()
                yield [orjson.loads(line) for line in gzip.decompress(body).splitlines()]


def _folder(package: str) -> str:
    return f"records/{quote(package, safe='')}/"


def _hour(t: float) -> str:
    return time.strftime("pages/%Y/%m/%d/%H", time.gmtime(t))


def _pack_lines(lines: Iterable[Any]) -> bytes:
    return gzip.compress(b"\n".join(orjson.dumps(x) for x in lines), mtime=0)


def make_tables(sqs: SQSClient, dynamo: DynamoDBClient, s3: S3Client, name: str) -> str:
    """Create the three things on a local stand-in for AWS. The real ones come from Terraform."""
    dynamo.create_table(
        TableName=name,
        BillingMode="PAY_PER_REQUEST",
        KeySchema=[
            {"AttributeName": "pk", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "pk", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "N"},
            {"AttributeName": "shelf", "AttributeType": "S"},
            {"AttributeName": "seen_at", "AttributeType": "N"},
        ],
        GlobalSecondaryIndexes=[
            {
                "IndexName": DynamoLedger.INDEX,
                "KeySchema": [
                    {"AttributeName": "shelf", "KeyType": "HASH"},
                    {"AttributeName": "seen_at", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "KEYS_ONLY"},
            }
        ],
    )
    s3.create_bucket(Bucket=name)
    return sqs.create_queue(
        QueueName=name, Attributes={"MessageRetentionPeriod": str(14 * 86_400)}
    )["QueueUrl"]


__all__ = ["ClientError", "DynamoLedger", "NotQueued", "S3Raw", "SqsQueue", "make_tables"]
