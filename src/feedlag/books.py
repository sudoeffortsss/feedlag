"""Prove that nothing was lost, by comparing things that were written separately.

First book: every line we took from the feed was kept raw, before anything else happened. Each of
them must have a line in the ledger, and that line must say how it ended. Second book: read the same
stretch of the feed again, today, and check that for every package in it we hold that revision or a
newer one. The second book does not trust our own counting at all.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass, field
from itertools import batched
from typing import Any

from .ports import Ledger, Npm, Raw, Records, State, Update

LONGEST = 30 * 24.0  # hours; the ledger forgets finished lines a few days after that
EXAMPLES = 20


@dataclass
class Report:
    seen: int = 0  # different updates in the raw pages
    recorded: int = 0
    gone: int = 0
    parked: int = 0
    still_open: int = 0
    replaced: int = 0  # we died before queueing it, and by then a newer update had taken its place
    without_entry: list[tuple[str, int]] = field(default_factory=list)
    checked_with_npm: int = 0  # packages compared with the feed
    not_finished: int = 0  # of those, behind npm, but the ledger has it as open or parked
    behind_npm: list[tuple[str, int, int]] = field(default_factory=list)  # package, npm's, ours
    never_heard: list[Update] = field(default_factory=list)  # of those, without any line of ours
    since: float = 0.0  # the stretch of time this is about; both 0 for "everything there is"
    until: float = 0.0

    @property
    def balanced(self) -> bool:
        """Every update we took in is somewhere. Those without an entry are what is missing."""
        ended = self.recorded + self.gone + self.parked + self.replaced
        return self.seen == ended + self.still_open

    @property
    def lost(self) -> int:
        """Different updates. One that is missing from both books is still one update."""
        return len({*self.without_entry, *((p, rev) for p, rev, _ in self.behind_npm)})

    def summary(self) -> dict[str, Any]:
        counts = {k: v for k, v in vars(self).items() if isinstance(v, int)}
        return {
            "since": self.since,
            "until": self.until,
            **counts,
            "lost": self.lost,
            "without_entry": self.without_entry[:EXAMPLES],
            "behind_npm": self.behind_npm[:EXAMPLES],
            "never_heard": len(self.never_heard),
        }


def first_book(ledger: Ledger, raw: Raw, *, since: float = 0.0, until: float = math.inf) -> Report:
    seen = {(u.package, u.rev) for p in raw.pages(since) for u in p if since <= u.seen_at <= until}
    return _first_book(ledger, seen)


def _first_book(ledger: Ledger, seen: Collection[tuple[str, int]]) -> Report:
    count, missing = Counter[State](), list[tuple[str, int]]()
    for some in batched(seen, 1_000, strict=False):
        states = ledger.states(some)
        count.update(states.values())
        missing += [key for key in some if key not in states]
    # The poller keeps the raw lines first and queues them second. If it dies in between, the next
    # start reads the same stretch again. A package that changed once more in the meantime has moved
    # down the feed, so its old line never comes back. The newer update covers it.
    lost = [(p, r) for p, r in missing if not any(e.update.rev > r for e in ledger.history(p))]
    return Report(
        seen=len(seen),
        recorded=count[State.RECORDED],
        gone=count[State.GONE],
        parked=count[State.PARKED],
        still_open=count[State.OPEN],
        replaced=len(missing) - len(lost),
        without_entry=sorted(lost),
    )


def second_book(
    report: Report, npm: Npm, ledger: Ledger, records: Records, since: int, until: int
) -> Report:
    """Read the feed again from `since` to `until` and compare revisions with what we hold.

    A package that changed again after `until` has moved further down the feed, so it does not show
    up here. An update the ledger has as open or parked is not lost either: we know about it.
    """
    latest: dict[str, Update] = {}
    place = since
    while place < until:
        page = npm.page(place, 10_000)
        for u in page.updates:
            if u.seq <= until and (u.package not in latest or latest[u.package].rev < u.rev):
                latest[u.package] = u
        if not page.updates:
            break
        place = page.last_seq
    for some in batched(latest, 500, strict=False):
        held = records.revisions(some)
        behind = [(p, latest[p].rev) for p in some if held.get(p, 0) < latest[p].rev]
        states = ledger.states(behind)
        known = [key for key in behind if states.get(key) in (State.OPEN, State.PARKED)]
        report.not_finished += len(known)
        report.behind_npm += [(p, r, held.get(p, 0)) for p, r in behind if (p, r) not in known]
        report.never_heard += [latest[p] for p, r in behind if (p, r) not in states]
    report.checked_with_npm = len(latest)
    return report


def compare(
    npm: Npm, ledger: Ledger, records: Records, raw: Raw, *, now: float, hours: float
) -> Report:
    """Both books for the last `hours`, while everything keeps running.

    The last ten minutes are left out. A line that turns up late in the feed is only found when the
    poller looks back, so calling it lost any earlier would be a false alarm.
    """
    position = ledger.load_position()
    if position is None or not position.trail:
        return Report()
    settled_at, settled_seq = position.trail[0]
    since = max(position.watching_since, now - min(hours, LONGEST) * 3600)
    lines = [u for p in raw.pages(since) for u in p if since <= u.seen_at <= settled_at]
    report = _first_book(ledger, {(u.package, u.rev) for u in lines})
    report.since, report.until = since, max(since, settled_at)
    if since == position.watching_since:
        first = position.began
    else:
        first = min((u.seq for u in lines), default=settled_seq + 1) - 1
    return second_book(report, npm, ledger, records, first, settled_seq)
