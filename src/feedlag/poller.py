"""Read the feed and hand every update to the queue.

The order of the four steps is the whole point. Keep the raw lines, put them on the queue, open a
ledger line for each, and only then move our place in the feed. Whatever moment the machine dies,
the next start reads some lines again. It never skips any.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Sequence
from dataclasses import replace

from . import metrics
from .core import waits
from .ports import Clock, Ledger, NotQueued, Npm, Page, Position, Queue, Raw, Update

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
        trail_every: float = TRAIL_EVERY,
        first_wait: Callable[[int], float] = waits.before_first,
    ) -> None:
        self.npm, self.queue, self.ledger, self.raw, self.clock = npm, queue, ledger, raw, clock
        self.every, self.reread_every, self.first_wait = every, reread_every, first_wait
        self.trail_every = trail_every
        self.position = ledger.load_position()
        self._late = 0  # turned up behind our place since that was last saved
        self._reread_at = -math.inf  # right after a start, look back once

    def step(self) -> bool:
        """Read one page forward. True if it was full, so there is probably more right away."""
        if self.position is None:
            self._begin()
            return False
        page = self.npm.page(self.position.seq, PAGE)
        if not page.updates:
            self._check_feed_is_ahead(self.position.seq)
        self._take_in(page.updates)
        # Every line on this page is past our place, so each is counted once: when we move past it.
        # Counting only what is new would leave out a page that we died on half way. A line that has
        # left such a page by the time we come back is in the ledger, but it is not counted here.
        heard = len(page.updates)
        # A quiet feed still leaves a trail, so that a check can tell how far back it may look.
        quiet_for = self.clock.now() - max((t for t, _ in self.position.trail), default=0.0)
        if page.last_seq > self.position.seq or quiet_for >= self.trail_every:
            self._move_to(max(page.last_seq, self.position.seq), heard)
        metrics.LAST_PAGE.set(self.clock.now())
        metrics.PAGES.inc()
        return len(page.updates) >= PAGE

    def reread(self) -> int:
        """Read the last ten minutes again.

        Some lines appear behind a place we have already passed: 100 of 17,012 in the five hours we
        watched for them, none more than 30 seconds late. If a line there has no ledger entry, it is
        one of those.
        """
        if self.position is None or not self.position.trail:
            return 0
        since, found = self.position.trail[0][1], 0
        while since < self.position.seq:
            page = self.npm.page(since, PAGE)
            behind = [u for u in page.updates if u.seq <= self.position.seq]
            found += self._take_in(behind)
            if page.last_seq <= since:  # an empty page repeats the number it was given
                break
            since = page.last_seq
        self._late += found
        metrics.LATE.inc(found)
        return found

    def run_once(self) -> bool:
        """One turn of the loop. True if there is probably more to read right away."""
        more = self.step()
        now = self.clock.now()
        if abs(now - self._reread_at) >= self.reread_every:  # abs: the clock may be set back
            self.reread()
            self._reread_at = now
        return more

    def _begin(self) -> None:
        head = self.npm.head()
        now = self.clock.now()
        start = Position(head, watching_since=now, trail=((now, head),), began=head)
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
        if not fresh:
            return 0
        self.raw.keep_page(fresh)
        by_wait: dict[float, list[Update]] = {}
        for update in fresh:
            by_wait.setdefault(self.first_wait(update.rev), []).append(update)
        refused: list[Update] = []
        for wait, some in by_wait.items():
            try:
                self.queue.put(some, wait)
            except NotQueued as error:
                refused += error.left
        for wait, some in by_wait.items():
            for update in some:
                if update not in refused:
                    self.ledger.announce(update, update.seen_at + wait)
        metrics.ANNOUNCED.inc(len(fresh) - len(refused))
        if refused:
            # The rest have their line now, so the next turn reads this page again and queues only
            # these.
            raise NotQueued(refused)
        return len(fresh)

    def _move_to(self, seq: int, heard: int) -> None:
        assert self.position is not None
        now, trail = self.clock.now(), self.position.trail
        if not trail or now - trail[-1][0] >= self.trail_every:
            trail = (*trail, (now, seq))[-TRAIL_LENGTH:]
        seen = self.position.seen + heard + self._late
        moved = replace(self.position, seq=seq, trail=trail, seen=seen, read_at=now)
        if not self.ledger.save_position(moved, self.position):
            raise SomeoneElseIsReading(f"our place was {self.position.seq}")
        self.position, self._late = moved, 0


def follow(poller: Poller, stop: Sequence[bool]) -> None:
    """Keep reading until `stop` is no longer empty.

    If npm or one of our own services is down we wait and read the same page again. Only the two
    things a person has to look at end the program.
    """
    while not stop:
        started = poller.clock.now()
        try:
            more = poller.run_once()
        except (FeedWentBackwards, SomeoneElseIsReading):
            raise
        except Exception as error:
            metrics.FEED_ERRORS.inc()
            log.warning("could not finish this page, will read it again: %r", error)
            more = False
        if not more:
            spent = max(0.0, poller.clock.now() - started)  # below 0 if the clock was set back
            poller.clock.sleep(max(0.0, poller.every - spent))


__all__ = ["FeedWentBackwards", "Page", "Poller", "SomeoneElseIsReading", "follow"]
