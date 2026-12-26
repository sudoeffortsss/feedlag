"""A made-up stretch of traffic in which every awkward thing happens once.

Recorded traffic shows that an ordinary half hour still comes out right. Most of this project is
for what is not ordinary, and a recording may well contain none of it. So the release check also
replays this file. What must come out is in expected/cases.jsonl, one readable line per package.
"""

from __future__ import annotations

import gzip
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

START = 1_800_000_000
DAY = 86_400
YEAR = 365 * DAY

Versions = dict[str, dict[str, Any]]


def stamp(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def v(age: float, by: str = "user-1", *, script: bool = False) -> dict[str, Any]:
    """One published version, `age` seconds before the tape starts. Negative means after."""
    made: dict[str, Any] = {"at": START - age, "_npmUser": {"name": by}}
    if script:
        made["scripts"] = {"postinstall": "…"}
    return made


class Tape:
    def __init__(self) -> None:
        self.lines: list[dict[str, Any]] = [{"k": "start", "at": START, "seq": 1_000}]
        self._feed: list[tuple[float, dict[str, Any]]] = []

    def feed(self, t: float, name: str, rev: int, *, gone: bool = False, late: float = 0.0) -> None:
        """npm announces that `name` is now at revision `rev`.

        A line that is late has its place in the feed at `t`, but nobody sees it before `t + late`.
        """
        line = {"k": "line", "t": t + late, "package": name, "rev": rev, "gone": gone}
        self.lines.append(line)
        self._feed.append((t, line))

    def number(self) -> None:
        """The feed counts upwards in time, with gaps."""
        in_order = sorted(self._feed, key=lambda placed: placed[0])
        for n, (_, line) in enumerate(in_order, start=1):
            line["seq"] = 1_000 + 3 * n

    def copy(
        self, t: float, name: str, rev: int, versions: Versions, owners: tuple[int, ...] = (1,)
    ) -> None:
        """From `t` on, this is the document npm hands out."""
        times = {n: stamp(x["at"]) for n, x in versions.items()}
        self._document(
            t,
            name,
            {
                "_id": name,
                "_rev": f"{rev}-0",
                "name": name,
                "dist-tags": {"latest": list(versions)[-1]},
                "maintainers": [{"name": f"user-{n}"} for n in owners],
                "versions": {
                    n: {k: y for k, y in x.items() if k != "at"} for n, x in versions.items()
                },
                "time": {"modified": stamp(START + t), **times},
            },
        )

    def unpublished(self, t: float, name: str, rev: int) -> None:
        """The whole package was taken down. npm keeps a stub that says when."""
        when = {"modified": stamp(START + t), "unpublished": {"time": stamp(START + t)}}
        self._document(t, name, {"_id": name, "_rev": f"{rev}-0", "name": name, "time": when})

    def not_found(self, t: float, name: str) -> None:
        self._document(t, name, None)

    def unreadable(self, t: float, name: str) -> None:
        self._document(t, name, {"_id": name, "name": name})  # no revision in it

    def _document(self, t: float, name: str, body: dict[str, Any] | None) -> None:
        self.lines.append({"k": "copy", "t": t, "package": name, "doc": body})


def story() -> Tape:
    tape = Tape()
    two = {"1.0.0": v(90 * DAY), "1.1.0": v(30 * DAY)}

    # The announcement comes first, and for 40 seconds npm still hands out the copy from before.
    tape.copy(0, "copy-comes-late", 7, two)
    tape.feed(10, "copy-comes-late", 8)
    tape.copy(50, "copy-comes-late", 8, {**two, "1.2.0": v(-10)})

    # A brand new package answers 404 for the first 388 seconds. That was the slowest we measured.
    tape.not_found(0, "brand-new")
    tape.feed(20, "brand-new", 1)
    tape.copy(408, "brand-new", 1, {"1.0.0": v(-20)})

    # Two updates close together. By the time we ask about the first, npm has the second.
    tape.copy(0, "twice-in-a-row", 5, two)
    tape.feed(10, "twice-in-a-row", 5)
    tape.copy(30, "twice-in-a-row", 6, {**two, "1.2.0": v(-30)})
    tape.feed(40, "twice-in-a-row", 6)

    # A line that shows up late, at a place in the feed that we have passed by then. Only looking
    # back finds it.
    tape.copy(0, "shows-up-behind-us", 5, two)
    tape.feed(35, "shows-up-behind-us", 5, late=25)

    # From here on each package is seen twice, so there is something to compare with.
    def then(name: str, before: Versions, after: Versions, **how: Any) -> None:
        tape.copy(0, name, 5, before)
        tape.feed(10, name, 5)
        tape.copy(600, name, 9, after, **how)  # 6, 7 and 8 went by without us seeing them
        tape.feed(600, name, 9)

    then("nothing-changed", two, two)
    then("starts-a-script-on-install", two, {**two, "1.2.0": v(-600, script=True)})
    then("published-by-someone-new", two, {**two, "1.2.0": v(-600, "user-7")})
    then("owners-change", two, two, owners=(2, 3))
    then("a-version-is-pulled", two, {"1.0.0": two["1.0.0"]})
    then("silent-for-a-year", {"1.0.0": v(2 * YEAR)}, {"1.0.0": v(2 * YEAR), "1.0.1": v(-600)})

    # A fix for the old branch, published after 2.0.0. The version before it is 1.0.0, which ran a
    # script too, so this is no news. Going by date would raise a false alarm.
    both = {"1.0.0": v(90 * DAY, script=True), "2.0.0": v(30 * DAY)}
    then("fix-for-an-old-branch", both, {**both, "1.0.1": v(-600, script=True)})

    # npm puts an empty 0.0.0-stage into new packages, and we leave it out. Here somebody else did,
    # into an old one and with a script in it.
    then("no-placeholder-of-npms", two, {**two, "0.0.0-stage": v(-600, script=True)})

    # Taken down, and published again an hour later.
    tape.copy(0, "gone-and-back", 5, two)
    tape.feed(10, "gone-and-back", 5)
    tape.unpublished(600, "gone-and-back", 6)
    tape.feed(600, "gone-and-back", 6)
    tape.copy(4_200, "gone-and-back", 7, {"1.1.1": v(-4_200)})
    tape.feed(4_200, "gone-and-back", 7)

    # Deleted outright: only the feed says so, and the document answers 404. Twice.
    tape.copy(0, "deleted-twice", 5, two)
    tape.feed(10, "deleted-twice", 5)
    tape.not_found(600, "deleted-twice")
    tape.feed(600, "deleted-twice", 6, gone=True)
    tape.feed(900, "deleted-twice", 7, gone=True)

    # These two can never be recorded. They must be set aside with a reason, not dropped.
    tape.not_found(0, "never-arrives")
    tape.feed(10, "never-arrives", 4)
    tape.unreadable(0, "cannot-be-read")
    tape.feed(10, "cannot-be-read", 4)
    tape.number()
    return tape


def write(path: Path) -> None:
    with gzip.open(path, "wt") as out:
        out.writelines(json.dumps(line, ensure_ascii=False) + "\n" for line in story().lines)
