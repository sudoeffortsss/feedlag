"""How often is npm's first answer the wrong one?

Follows a pipeline that is running on this machine. From every page of the feed it takes one update
at random and asks npm about it at once, the way a program would that handles updates the moment it
hears of them. What npm said goes into a file, one line per question.

    python -m tools.first_answer watch ~/.feedlag answers.jsonl --hours 6
    python -m tools.first_answer count answers.jsonl

It asks at most once in ten seconds, so the run it follows keeps nearly all of what npm allows.
"""

from __future__ import annotations

import argparse
import gzip
import random
import sqlite3
import sys
import time
from collections import Counter
from pathlib import Path

import orjson

from feedlag.adapters.npm import PublicNpm
from feedlag.core import answers
from feedlag.ports import Npm, Update

PER_SECOND = 0.1
FINE = ("ready", "gone")
WHAT = {
    "older": "the copy from before the update",
    "missing": "404, not found",
    "busy": "npm did not answer",
    "broken": "an answer that made no sense",
}


def watch(home: Path, path: Path, hours: float, npm: Npm, rng: random.Random) -> None:
    raw = sqlite3.connect(f"file:{home}/raw.db?mode=ro", uri=True, timeout=60)
    [(last,)] = raw.execute("SELECT coalesce(max(id), 0) FROM pages")
    until = time.time() + hours * 3600
    with path.open("ab", buffering=0) as out:
        while time.time() < until:
            new = raw.execute("SELECT id, body FROM pages WHERE id > ? ORDER BY id", (last,))
            for n, body in new.fetchall():
                last, page = n, orjson.loads(gzip.decompress(body))
                u = Update(**rng.choice(page))
                asked = time.time()
                reply = npm.document(u.package)
                got = answers.read(
                    reply.status, reply.body, name=u.package, wanted=u.rev, deleted=u.deleted
                )
                line = {
                    "package": u.package,
                    "rev": u.rev,
                    "heard": u.seen_at,
                    "asked": round(asked, 3),
                    "page": len(page),
                    "answer": got.kind.value,
                    "got": got.rev,
                }
                out.write(orjson.dumps(line) + b"\n")
            time.sleep(0.25)


def count(path: Path) -> None:
    lines = [orjson.loads(line) for line in path.read_bytes().splitlines()]
    kinds = Counter(x["answer"] for x in lines)
    wrong = len(lines) - sum(kinds[kind] for kind in FINE)
    hours = (lines[-1]["heard"] - lines[0]["heard"]) / 3600
    late = sorted(x["asked"] - x["heard"] for x in lines)
    print(f"{len(lines)} updates, one from every page of the feed, over {hours:.1f} hours")
    print(f"asked {late[len(late) // 2]:.1f} s after they were heard, the middle one")
    print(f"{wrong} of them, {wrong / len(lines):.0%}, did not get what had been announced:")
    for kind, n in kinds.most_common():
        if kind not in FINE:
            print(f"  {n:5} {WHAT[kind]}")
    # One update speaks for its whole page, and a page with a hundred lines says more than one with
    # three.
    share = sum(x["page"] for x in lines if x["answer"] not in FINE) / sum(x["page"] for x in lines)
    print(f"with every page counted by its number of lines: {share:.0%}")


def main(argv: list[str] | None = None) -> int:
    cli = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    commands = cli.add_subparsers(dest="command", required=True)
    follow = commands.add_parser("watch")
    follow.add_argument("home", type=Path)
    follow.add_argument("path", type=Path)
    follow.add_argument("--hours", type=float, default=1)
    commands.add_parser("count").add_argument("path", type=Path)
    given = cli.parse_args(argv)
    if given.command == "watch":
        npm = PublicNpm(per_second=PER_SECOND)
        watch(given.home.expanduser(), given.path, given.hours, npm, random.Random())
    else:
        count(given.path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
