"""Prove that nothing was lost, by comparing things that were written separately.

First book: every line we ever took from the feed (kept raw, before anything else happened) must
have a ledger entry, and every entry must have reached an end. Second book: read the same stretch
of the feed again, today, and check that for every package in it we hold that revision or a newer
one. The second book does not trust our own counting at all.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from itertools import batched

from .ports import Ledger, Npm, Raw, Records, State


@dataclass
class Report:
    seen: int = 0  # different updates in the raw pages
    recorded: int = 0
    gone: int = 0
    parked: int = 0
    still_open: int = 0
    without_entry: list[tuple[str, int]] = field(default_factory=list)
    checked_with_npm: int = 0  # packages compared with the feed
    behind_npm: list[tuple[str, int, int]] = field(default_factory=list)  # package, npm's, ours

    @property
    def balanced(self) -> bool:
        ended = self.recorded + self.gone + self.parked
        return not self.without_entry and self.seen == ended + self.still_open

    @property
    def lost(self) -> int:
        return len(self.without_entry) + len(self.behind_npm)


def first_book(ledger: Ledger, raw: Raw) -> Report:
    seen = {(u.package, u.rev) for page in raw.pages() for u in page}
    states = {(e.update.package, e.update.rev): e.state for e in ledger.everything()}
    count = Counter(states[key] for key in seen if key in states)
    return Report(
        seen=len(seen),
        recorded=count[State.RECORDED],
        gone=count[State.GONE],
        parked=count[State.PARKED],
        still_open=count[State.OPEN],
        without_entry=sorted(seen - states.keys()),
    )


def second_book(
    report: Report, npm: Npm, ledger: Ledger, records: Records, since: int, until: int
) -> Report:
    """Read the feed again from `since` to `until` and compare revisions with what we hold.

    A package that changed again after `until` has moved further down the feed, so it does not show
    up here. Parked updates are left out too: they are known, and they are counted above.
    """
    parked = {e.update.package for e in ledger.everything() if e.state is State.PARKED}
    latest: dict[str, int] = {}
    place = since
    while place < until:
        page = npm.page(place, 10_000)
        for u in page.updates:
            if u.seq <= until and u.package not in parked:
                latest[u.package] = max(u.rev, latest.get(u.package, 0))
        if not page.updates:
            break
        place = page.last_seq
    for some in batched(latest, 500, strict=False):
        held = records.revisions(some)
        report.behind_npm += [
            (p, latest[p], held.get(p, 0)) for p in some if held.get(p, 0) < latest[p]
        ]
    report.checked_with_npm = len(latest)
    return report
