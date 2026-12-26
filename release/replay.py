"""Replay recorded npm traffic through the whole pipeline and compare the records byte for byte.

This is the last check before a version goes out. The poller and the worker are the real ones. The
clock jumps, so an hour of traffic takes seconds. If one byte of the records differs from the file
we keep, the check fails and says which packages changed and how. The number of questions we asked
npm is compared as well: a version that asks more often would run us into npm's limit.

    python -m release.replay check  cases release/tapes/*.jsonl.gz
    python -m release.replay accept cases          # the records changed on purpose

"cases" is the made-up traffic in cases.py. Everything else is a recording.
"""

from __future__ import annotations

import argparse
import difflib
import gzip
import sys
import tempfile
import time
from pathlib import Path

import orjson

from feedlag import books
from feedlag.adapters.memory import JumpClock
from feedlag.core.people import People
from feedlag.onebox import OneBox
from feedlag.ports import State
from tools.tape import TapeNpm

from . import cases

EXPECTED = Path(__file__).parent / "expected"
PEOPLE = People(b"the key used for replays only")
FINISH = 330.0  # keep reading a little longer than the tape, so the look back happens once more
SHOW = 5
BOOKS = "#books"  # the first line of each file; no package name starts with "#"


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
    books_say = {
        "_id": BOOKS,
        "updates": report.seen,
        "recorded": report.recorded,
        "gone": report.gone,
        "set_aside": {
            e.update.package: e.reason for e in box.ledger.everything() if e.state is State.PARKED
        },
        "questions_to_npm": npm.questions,
    }
    everything = [books_say, *(box.records.packages[name] for name in sorted(box.records.packages))]
    return {str(x["_id"]): orjson.dumps(x, option=orjson.OPT_SORT_KEYS) for x in everything}


def save(path: Path, records: dict[str, bytes]) -> None:
    body = b"".join(line + b"\n" for line in records.values())
    path.write_bytes(gzip.compress(body, mtime=0) if path.suffix == ".gz" else body)


def load(path: Path) -> dict[str, bytes]:
    body = path.read_bytes()
    lines = (gzip.decompress(body) if path.suffix == ".gz" else body).splitlines()
    return {orjson.loads(line)["_id"]: line for line in lines}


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


def check(name: str, tape: Path, expected: Path) -> bool:
    began = time.perf_counter()
    got = records_after(tape)
    took = time.perf_counter() - began
    if not expected.exists():
        print(f"{name}: nothing to compare with, {expected} is missing")
        return False
    found = differences(load(expected), got)
    if not found:
        said = orjson.loads(got[BOOKS])
        print(
            f"{name}: {said['updates']} updates, {len(got) - 1} records, every byte the same"
            f" ({took:.1f} s)"
        )
        return True
    print(f"{name}: {len(found)} of {len(got)} lines are different\n")
    print("\n\n".join(found[:SHOW]))
    if len(found) > SHOW:
        print(f"\n... and {len(found) - SHOW} more")
    return False


def main(argv: list[str] | None = None) -> int:
    cli = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    cli.add_argument("what", choices=["check", "accept"])
    cli.add_argument("tapes", nargs="+")
    given = cli.parse_args(argv)
    fine = True
    with tempfile.TemporaryDirectory() as folder:
        for name in given.tapes:
            tape, expected = Path(name), EXPECTED / Path(name).name
            if name == "cases":
                tape, expected = Path(folder) / "cases.jsonl.gz", EXPECTED / "cases.jsonl"
                cases.write(tape)
            if given.what == "accept":
                save(expected, records_after(tape))
                print(f"{name}: wrote {expected}")
            else:
                fine &= check(name, tape, expected)
    return 0 if fine else 1


if __name__ == "__main__":
    sys.exit(main())
