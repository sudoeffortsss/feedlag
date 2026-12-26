"""Take one update at a time and see it through to an end: recorded, gone, or parked with a
reason.

Every step can be repeated. If a worker dies anywhere in here, the queue hands the same update to
another one, and the ledger and the conditional write make the second run harmless.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor

from . import metrics
from .core import answers, changes, waits
from .core.answers import Kind
from .core.people import People
from .core.record import BadDocument, Record, build, taken_down
from .ports import Clock, Entry, Job, Ledger, Npm, Queue, Raw, Records, State

log = logging.getLogger("feedlag.worker")

MOST_RACES = 20
MOST_DEATHS = 3
OUR_FAULT_WAIT = 30.0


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

    def handle(self, job: Job) -> State:
        """Returns where the update stands now. OPEN means it will be looked at again later."""
        update = job.update
        entry = self.ledger.start(update, self.name, self.clock.now())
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
            now, event = self.clock.now(), f"our side failed: {type(error).__name__}"
            self.ledger.release(update, event, now, now + OUR_FAULT_WAIT)
            self.queue.later(job, self._shorten(OUR_FAULT_WAIT))
            raise

    def _see_through(self, job: Job, entry: Entry) -> State:
        update = job.update

        held = self.records.load(update.package)
        if held is not None and held["rev"] >= update.rev:
            # A newer update was handled first, and its document already covered this one.
            return self._settle(job, State.RECORDED, held["rev"])

        started = self.clock.now()
        reply = self.npm.document(update.package)
        metrics.NPM_SECONDS.observe(self.clock.now() - started)
        answer = answers.read(
            reply.status,
            reply.body,
            name=update.package,
            wanted=update.rev,
            deleted=update.deleted,
            retry_after=reply.retry_after,
        )
        metrics.ANSWERS.labels(answer.kind.value).inc()

        if answer.kind is Kind.GONE and answer.document is None:
            fresh = taken_down(update.package, update.rev, int(update.seen_at))
        elif answer.document is not None:
            try:
                fresh = build(answer.document, self.people)
            except BadDocument as error:
                return self._again(job, entry.tries, answers.broken(str(error)))
        else:
            return self._again(job, entry.tries, answer)

        self.raw.keep_record(update, fresh)
        rev = self._save(fresh)
        return self._settle(job, State.GONE if answer.kind is Kind.GONE else State.RECORDED, rev)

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
                for change in found:
                    metrics.CHANGES.labels(change["kind"]).inc()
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

    def _again(self, job: Job, tries_before: int, answer: answers.Answer) -> State:
        tries = tries_before + 1
        wait = waits.before_next(answer, tries)
        if wait is None:
            return self._settle(
                job, State.PARKED, None, f"{answer.kind.value} after {tries} tries: {answer.detail}"
            )
        wait = self._shorten(wait)
        now = self.clock.now()
        self.ledger.note(job.update, f"{answer.kind.value}: {answer.detail}", now, now + wait)
        self.queue.later(job, wait)
        return State.OPEN


def work(worker: Worker, stop: Sequence[bool], *, at_once: int = 8, idle: float = 1.0) -> None:
    """Run `at_once` threads until `stop` is no longer empty. Each one carries one update at a time.

    Almost all the time goes into waiting for npm, so threads are enough here.
    """

    def loop() -> None:
        while not stop:
            jobs = worker.queue.take(1)
            for job in jobs:
                try:
                    worker.handle(job)
                except Exception:
                    # Nothing was marked as finished, so the queue will hand this one out again.
                    metrics.CRASHES.inc()
                    log.exception("could not finish %s %s", job.update.package, job.update.rev)
            if not jobs:
                worker.clock.sleep(idle)

    with ThreadPoolExecutor(at_once) as pool:
        for running in [pool.submit(loop) for _ in range(at_once)]:
            running.result()
