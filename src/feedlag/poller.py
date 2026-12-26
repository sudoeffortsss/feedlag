"""Read the feed and hand every update to the queue.

The order of the four steps is the whole point. Keep the raw lines, put them on the queue, open a
ledger line for each, and only then move our place in the feed. Whatever moment the machine dies,
the next start reads some lines again. It never skips any.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence

from . import metrics
from .core import waits
from .ports import Clock, Ledger, Npm, Page, Position, Queue, Raw, Update

log = logging.getLogger("feedlag.poller")

PAGE = 1_000
TRAIL_EVERY = 60.0
TRAIL_LENGTH = 12
RESET_MARGIN = 10_000  # npm's own copies can differ by a few lines; a real reset is far bigger


class FeedWentBackwards(RuntimeError):
    """npm's newest position is below ours. It has happened once, so stop and call a person."""


class SomeoneElseIsReading(RuntimeError):
    """The saved place moved without us. Two pollers are running, and one of them has to go."""


class Poller:
    def __init__(
        self,
        npm: Npm,
        queue: Queue,
        ledger: Ledger,
        raw: Raw,
        clock: Clock,
        *,
        every: float = 15.0,
        reread_every: float = 300.0,
        first_wait: Callable[[int], float] = waits.before_first,
    ) -> None:
        self.npm, self.queue, self.ledger, self.raw, self.clock = npm, queue, ledger, raw, clock
        self.every, self.reread_every, self.first_wait = every, reread_every, first_wait
        self.position = ledger.load_position()
        self._reread_at = 0.0  # right after a start, look back once

    def step(self) -> int:
        """Read one page forward. Returns how many updates were new to us."""
        if self.position is None:
            self._begin()
            return 0
        page = self.npm.page(self.position.seq, PAGE)
        if not page.updates:
            self._check_feed_is_ahead(self.position.seq)
        new = self._take_in(page.updates)
        if page.last_seq > self.position.seq:
            self._move_to(page.last_seq)
        metrics.LAST_PAGE.set(self.clock.now())
        metrics.PAGES.inc()
        return new

    def reread(self) -> int:
        """Read the last ten minutes again.

        Some lines appear behind a place we have already passed: 100 of 17,012 in one night. If a
        line there has no ledger entry, it is one of those.
        """
        if self.position is None or not self.position.trail:
            return 0
        since, found = self.position.trail[0][1], 0
        while since < self.position.seq:
            page = self.npm.page(since, PAGE)
            behind = [u for u in page.updates if u.seq <= self.position.seq]
            found += self._take_in(behind)
            if not page.updates or page.last_seq <= since:
                break
            since = page.last_seq
        metrics.LATE.inc(found)
        return found

    def run_once(self) -> bool:
        """One turn of the loop. True if there is probably more to read right away."""
        new = self.step()
        now = self.clock.now()
        if now >= self._reread_at:
            self.reread()
            self._reread_at = now + self.reread_every
        return new >= PAGE

    def _begin(self) -> None:
        head = self.npm.head()
        now = self.clock.now()
        start = Position(head, watching_since=now, trail=((now, head),))
        if not self.ledger.save_position(start, None):
            raise SomeoneElseIsReading("a place was saved while we were starting")
        self.position = start
        log.info("starting at %s", head)

    def _check_feed_is_ahead(self, ours: int) -> None:
        """An empty page can mean "nothing new" or "your place no longer exists".

        Asked for lines after a place beyond its newest one, npm answers 200 with no lines and
        repeats our own number back. Without this check a reset would look like a quiet night.
        """
        head = self.npm.head()
        if head + RESET_MARGIN < ours:
            raise FeedWentBackwards(f"the feed is at {head}, we are at {ours}")

    def _take_in(self, updates: Sequence[Update]) -> int:
        known = self.ledger.known(updates)
        fresh = [u for u in updates if (u.package, u.rev) not in known]
        if fresh:
            self.raw.keep_page(fresh)
            by_wait: dict[float, list[Update]] = {}
            for update in fresh:
                by_wait.setdefault(self.first_wait(update.rev), []).append(update)
            for wait, some in by_wait.items():
                self.queue.put(some, wait)
            for wait, some in by_wait.items():
                for update in some:
                    self.ledger.announce(update, update.seen_at + wait)
            metrics.ANNOUNCED.inc(len(fresh))
        return len(fresh)

    def _move_to(self, seq: int) -> None:
        assert self.position is not None
        now, trail = self.clock.now(), self.position.trail
        if not trail or now - trail[-1][0] >= TRAIL_EVERY:
            trail = (*trail, (now, seq))[-TRAIL_LENGTH:]
        moved = Position(seq, self.position.watching_since, trail)
        if not self.ledger.save_position(moved, self.position):
            raise SomeoneElseIsReading(f"our place was {self.position.seq}")
        self.position = moved


def follow(poller: Poller, stop: Sequence[bool]) -> None:
    """Keep reading until `stop` is no longer empty. If npm is down we wait; we do not exit."""
    while not stop:
        started = poller.clock.now()
        try:
            more = poller.run_once()
        except (OSError, ConnectionError) as error:
            metrics.FEED_ERRORS.inc()
            log.warning("the feed did not answer: %s", error)
            more = False
        if not more:
            poller.clock.sleep(max(0.0, poller.every - (poller.clock.now() - started)))


__all__ = ["FeedWentBackwards", "Page", "Poller", "SomeoneElseIsReading", "follow"]
