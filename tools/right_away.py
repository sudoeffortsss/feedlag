"""What if every update were handled the moment it is heard?

Plays a tape twice. Once like that: ask npm right away, take what comes. Once through the real
pipeline. Then counts the updates whose record is not the revision npm had announced.

    python -m tools.right_away release/tapes/2026-12-25-74-updates.jsonl.gz
"""

from __future__ import annotations

import gzip
import sys
from collections import Counter
from pathlib import Path

import orjson

from feedlag.adapters.memory import JumpClock
from feedlag.core import answers
from feedlag.core.people import People
from feedlag.onebox import OneBox

from .tape import TapeNpm

WHAT = {
    "older": "stored the copy from before the update",
    "missing": "npm said 404, so nothing was stored",
}


def right_away(npm: TapeNpm, clock: JumpClock) -> Counter[str]:
    """What npm's very first answer to each update was."""
    count: Counter[str] = Counter()
    for t, u in npm.lines:
        if u.seq <= npm.first:
            continue  # announced before the recording began, the pipeline does not see it either
        clock.time = npm.start + t
        reply = npm.document(u.package)
        got = answers.read(
            reply.status, reply.body, name=u.package, wanted=u.rev, deleted=u.deleted
        )
        count["right" if got.kind.value in ("ready", "gone") else got.kind.value] += 1
    return count


def waiting(npm: TapeNpm, clock: JumpClock) -> tuple[Counter[str], int]:
    """The same traffic through the real poller and worker, and how often npm was asked."""
    clock.time = npm.start
    npm.questions = 0
    box = OneBox(npm, clock, People(b"the key used for replays only"))
    box.run(npm.start + npm.length + 330)
    count: Counter[str] = Counter()
    for entry in box.ledger.everything():
        # What is really stored, not what the worker says that it stored.
        held = box.records.load(entry.update.package)
        fine = held is not None and held["rev"] >= entry.update.rev
        count["right" if fine else entry.state.value] += 1
    return count, npm.questions


def main(path: Path) -> int:
    with gzip.open(path, "rb") as lines:
        first = orjson.loads(next(iter(lines)))
    if first.get("cut"):
        raise SystemExit("this tape was cut out of a run, which never asked right away")
    start = float(first["at"])
    clock = JumpClock(start)
    npm = TapeNpm(path, clock, start)

    naive = right_away(npm, clock)
    print(f"handled right away: {naive.total() - naive['right']} of {naive.total()} wrong")
    for kind, n in naive.most_common():
        if kind != "right":
            print(f"  {n:4} {WHAT.get(kind, kind)}")
    ours, asked = waiting(npm, clock)
    print(f"through the pipeline: {ours.total() - ours['right']} of {ours.total()} wrong", end="")
    print(f", {asked} questions to npm")
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1])))
