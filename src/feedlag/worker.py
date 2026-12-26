"""Take one update at a time and see it through to an end: recorded, gone, or parked with a
reason.

Every step can be repeated. If a worker dies anywhere in here, the queue hands the same update to
another one, and the ledger and the conditional write make the second run harmless.
"""

from __future__ import annotations

import logging
import math
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace

from . import metrics
from .core import answers, changes, waits
from .core.answers import Answer, Kind
from .core.people import People
from .core.record import Record, build, taken_down
from .ports import Clock, Entry, Job, Ledger, Npm, Queue, Raw, Records, State, Update

log = logging.getLogger("feedlag.worker")

MOST_RACES = 20
MOST_DEATHS = 3
OUR_SIDE = "our side failed"
BIG = 8_000_000  # bytes; the largest document we have seen has 78.7 million


class TooManyRaces(RuntimeError):
    """The same package was rewritten by others twenty times in a row while we tried to save it."""


class Worker:
    def __init__(
        self,
        npm: Npm,
        queue: Queue,
        ledger: Ledger,
        records: Records,
        raw: Raw,
        people: People,
        clock: Clock,
        *,
        watching_since: float,
        name: str = "worker",
        shorten: Callable[[float], float] = lambda seconds: seconds,
    ) -> None:
        self.npm, self.queue, self.ledger = npm, queue, ledger
        self.records, self.raw, self.people, self.clock = records, raw, people, clock
        self.watching_since, self.name, self._shorten = int(watching_since), name, shorten
        self._one_big = threading.Lock()
        # When we last got one from npm all the way into the records, and since when that works.
        self._started, self._through_at, self._well_since = clock.now(), -math.inf, -math.inf

    def handle(self, job: Job) -> State:
        """Returns where the update stands now. OPEN means it will be looked at again later."""
        update = job.update
        # A little less than the queue's own time, because we took the message a moment ago.
        entry = self.ledger.start(update, self.name, self.clock.now(), 0.9 * self.queue.hold)
        if entry.state is not State.OPEN:
            self.queue.done(job)  # a second copy of a message, or a late one
            return entry.state
        if entry.deaths >= MOST_DEATHS:
            # Trying once more would only take down another worker.
            return self._settle(job, State.PARKED, None, f"{entry.deaths} workers died on it")
        try:
            return self._see_through(job, entry)
        except Exception as error:
            # A database that is down, or a bug. Sign off, so this does not look like a death.
            now, event = self.clock.now(), f"{OUR_SIDE}: {type(error).__name__}"
            times = 1 + entry.times(OUR_SIDE)
            if self._too_long(entry, now):
                self._settle(job, State.PARKED, None, f"{event}, {times} times")
                raise
            wait = self._shorten(waits.after_our_fault(times))
            self.ledger.release(update, event, now, now + wait)
            self.queue.later(job, wait)
            raise

    def _see_through(self, job: Job, entry: Entry) -> State:
        update = job.update

        held = self.records.load(update.package)
        if held is not None and held["rev"] >= update.rev:
            # A newer update was handled first, and its document already covered this one.
            return self._settle(job, State.RECORDED, held["rev"])

        answer, fresh = self._ask(update)
        metrics.ANSWERS.labels(answer.kind.value).inc()
        if fresh is None:
            return self._again(job, entry, answer)
        self.raw.keep_record(update, fresh)
        rev = self._save(fresh)
        self._got_through()
        return self._settle(job, State.GONE if answer.kind is Kind.GONE else State.RECORDED, rev)

    def _ask(self, update: Update) -> tuple[Answer, Record | None]:
        """What npm says about it, and the record made from that if it is the copy we wait for."""
        started = self.clock.now()
        reply = self.npm.document(update.package)
        metrics.NPM_SECONDS.observe(max(0.0, self.clock.now() - started))
        # Opened up, the largest one takes 569 MB of memory, seven times its size. Two of them at
        # once would be the end of a worker with 1 GB, so big ones go one at a time.
        with self._one_big if len(reply.body) > BIG else nullcontext():
            answer = answers.read(
                reply.status,
                reply.body,
                name=update.package,
                wanted=update.rev,
                deleted=update.deleted,
                retry_after=reply.retry_after,
            )
            if answer.document is not None:
                try:
                    fresh = build(answer.document, self.people)
                except (LookupError, TypeError, ValueError, AttributeError) as error:
                    detail = f"{type(error).__name__}: {error}"[:200]
                    return Answer(Kind.BROKEN, detail=detail), None
                return replace(answer, document=None), fresh
        if answer.kind is Kind.GONE:
            return answer, taken_down(update.package, update.rev, int(update.seen_at))
        return answer, None

    def _save(self, fresh: Record) -> int:
        """Store the record unless something newer is there. Returns the revision now held.

        Two workers can hold updates for the same package. Both compare with what they read, and
        only the first write goes through. The other one reads again and compares again, so no
        change is named twice and none is skipped.
        """
        for _ in range(MOST_RACES):
            held = self.records.load(fresh["_id"])
            if held is not None and held["rev"] >= fresh["rev"]:
                return held["rev"]
            found = changes.compare(
                held, fresh, watching_since=self.watching_since, now=fresh["modified"]
            )
            if self.records.save(
                changes.merge(held, fresh, found), held["rev"] if held is not None else None
            ):
                today = int(self.clock.now() // 86_400)
                for change in found:
                    metrics.CHANGES.labels(change["kind"]).inc()
                    self.ledger.add_up(f"change-{change['kind']}", today, 1)
                return fresh["rev"]
            metrics.RACES.inc()
        raise TooManyRaces(fresh["_id"])

    def _settle(self, job: Job, state: State, rev: int | None, reason: str = "") -> State:
        now = self.clock.now()
        if self.ledger.settle(job.update, state, now, got_rev=rev, reason=reason):
            metrics.SETTLED.labels(state.value).inc()
            metrics.SETTLE_SECONDS.observe(max(0.0, now - job.update.seen_at))
        self.queue.done(job)
        return state

    def _again(self, job: Job, entry: Entry, answer: Answer) -> State:
        kind, now = answer.kind.value, self.clock.now()
        times = 1 + entry.times(kind)
        wait = waits.before_next(answer, times)
        if wait is None or self._too_long(entry, now):
            reason = f"{kind} {times} times: {answer.detail}"
            return self._settle(job, State.PARKED, None, reason)
        wait = self._shorten(wait)
        self.ledger.note(job.update, f"{kind}: {answer.detail}", now, now + wait)
        self.queue.later(job, wait)
        return State.OPEN

    def _got_through(self) -> None:
        now = self.clock.now()
        if now - max(self._through_at, self._started) >= self._shorten(waits.OUTAGE):
            self._well_since = now
        self._through_at = now

    def _too_long(self, entry: Entry, now: float) -> bool:
        """A whole day of trying, while others got through. If nobody did, npm or our database is
        down, and that says nothing about this update. After an outage the day starts over, because
        what has just come back still fails now and then.
        """
        since = max(entry.trying_since(now), self._well_since)
        return now - since >= self._shorten(waits.GIVE_UP_AFTER) and self._through_at > since


def work(worker: Worker, stop: Sequence[bool], *, at_once: int = 8, idle: float = 1.0) -> None:
    """Run `at_once` threads until `stop` is no longer empty. Each one carries one update at a time.

    Almost all the time goes into waiting for npm, so threads are enough here.
    """
    told, one_at_a_time = set[type[Exception]](), threading.Lock()

    def complain(what: str, error: Exception) -> None:
        """The whole story the first time. After that one line, or an outage would fill the disk."""
        metrics.CRASHES.inc()
        with one_at_a_time:
            log.warning("%s: %r", what, error, exc_info=type(error) not in told)
            told.add(type(error))

    def loop() -> None:
        while not stop:
            try:
                jobs = worker.queue.take(1)
            except Exception as error:
                # This thread has to live on. A thread that ends here is missed by nobody.
                complain("could not ask the queue for work", error)
                jobs = []
            for job in jobs:
                try:
                    worker.handle(job)
                except Exception as error:
                    # Nothing was marked as finished, so the queue will hand this one out again.
                    complain(f"could not finish {job.update.package} {job.update.rev}", error)
            if not jobs:
                worker.clock.sleep(idle)

    with ThreadPoolExecutor(at_once) as pool:
        for running in [pool.submit(loop) for _ in range(at_once)]:
            running.result()
