"""Replay recorded npm traffic through the whole pipeline and compare the records byte for byte.

This is the last check before a version goes out. The poller and the worker are the real ones. The
clock jumps, so an hour of traffic takes seconds. If one byte of the records differs from the file
we keep, the check fails and says which packages changed and how.

    python -m release.replay check  release/tapes/five-minutes.jsonl.gz
    python -m release.replay accept release/tapes/five-minutes.jsonl.gz   # changed on purpose
"""

from __future__ import annotations

import argparse
import difflib
import gzip
import sys
import time
from pathlib import Path

import orjson

from feedlag import books
from feedlag.adapters.memory import JumpClock
from feedlag.core.people import People
from feedlag.onebox import OneBox
from tools.tape import TapeNpm

EXPECTED = Path(__file__).parent / "expected"
PEOPLE = People(b"the key used for replays only")
FINISH = 330.0  # keep reading a little longer than the tape, so the look back happens once more
SHOW = 5


class NotFinished(RuntimeError):
    """The replay itself went wrong: an update was lost or never brought to an end."""


def records_after(tape: Path) -> dict[str, bytes]:
    """Every package record at the end of the tape, as the exact bytes we compare."""
    with gzip.open(tape, "rb") as lines:
        start = float(orjson.loads(next(iter(lines)))["at"])
    clock = JumpClock(start)
    npm = TapeNpm(tape, clock, start)
    box = OneBox(npm, clock, PEOPLE)
    box.run(start + npm.length + FINISH)

    report = books.first_book(box.ledger, box.raw)
    position = box.ledger.load_position()
    assert position is not None
    books.second_book(report, npm, box.ledger, box.records, npm.first, position.seq)
    if report.lost or report.still_open or not report.balanced:
        raise NotFinished(str(report))
    return {
        name: orjson.dumps(record, option=orjson.OPT_SORT_KEYS)
        for name, record in sorted(box.records.packages.items())
    }


def pack(records: dict[str, bytes]) -> bytes:
    return gzip.compress(b"".join(line + b"\n" for line in records.values()), mtime=0)


def unpack(body: bytes) -> dict[str, bytes]:
    return {orjson.loads(line)["_id"]: line for line in gzip.decompress(body).splitlines()}


def differences(expected: dict[str, bytes], got: dict[str, bytes]) -> list[str]:
    """One readable diff per package that is new, missing, or different in any byte."""

    def lines(body: bytes | None) -> list[str]:
        if body is None:
            return []
        return orjson.dumps(orjson.loads(body), option=orjson.OPT_INDENT_2).decode().splitlines()

    found = []
    for name in sorted(expected.keys() | got.keys()):
        before, after = expected.get(name), got.get(name)
        if before != after:
            diff = difflib.unified_diff(
                lines(before), lines(after), f"{name} expected", f"{name} now", lineterm="", n=2
            )
            # Same content written in different bytes still counts as a difference.
            found.append("\n".join(diff) or f"{name}: same content, different bytes")
    return found


def check(tape: Path, expected: Path) -> bool:
    began = time.perf_counter()
    got = records_after(tape)
    took = time.perf_counter() - began
    if not expected.exists():
        print(f"{tape.name}: nothing to compare with, {expected} is missing")
        return False
    found = differences(unpack(expected.read_bytes()), got)
    if not found:
        print(f"{tape.name}: {len(got)} records, every byte the same ({took:.1f} s)")
        return True
    print(f"{tape.name}: {len(found)} of {len(got)} records are different\n")
    print("\n\n".join(found[:SHOW]))
    if len(found) > SHOW:
        print(f"\n... and {len(found) - SHOW} more")
    return False


def main(argv: list[str] | None = None) -> int:
    cli = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    cli.add_argument("what", choices=["check", "accept"])
    cli.add_argument("tapes", type=Path, nargs="+")
    given = cli.parse_args(argv)
    fine = True
    for tape in given.tapes:
        expected = EXPECTED / tape.name
        if given.what == "accept":
            expected.write_bytes(pack(records_after(tape)))
            print(f"{tape.name}: wrote {expected}")
        else:
            fine &= check(tape, expected)
    return 0 if fine else 1


if __name__ == "__main__":
    sys.exit(main())
