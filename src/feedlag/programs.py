"""The programs themselves: read the feed, do the work, compare the books.

Each one takes the services it needs and a `stop` list. It runs until something is put in that list,
finishes what it has in its hands, and returns.
"""

from __future__ import annotations

from collections.abc import Sequence

from . import books
from .config import Services
from .core import waits
from .poller import TRAIL_EVERY, Poller, follow
from .ports import State
from .worker import Worker, work


def poll(services: Services, stop: Sequence[bool]) -> None:
    speed = services.settings.speed
    poller = Poller(
        services.npm,
        services.queue,
        services.ledger,
        services.raw,
        services.clock,
        every=15 / speed,
        reread_every=300 / speed,
        trail_every=TRAIL_EVERY / speed,
        first_wait=lambda rev: waits.before_first(rev) / speed,
    )
    follow(poller, stop)


def run_worker(services: Services, stop: Sequence[bool]) -> None:
    worker = make_worker(services, stop)
    if worker is not None:
        work(worker, stop, at_once=services.settings.threads)


def make_worker(services: Services, stop: Sequence[bool]) -> Worker | None:
    """Waits for the poller first. None if we were told to stop before it had started.

    A worker has to know since when we are watching, because everything published before that is the
    starting point and not news. Only the poller's saved place says so.
    """
    while (position := services.ledger.load_position()) is None:
        if stop:
            return None
        services.clock.sleep(0.2)
    speed = services.settings.speed
    return Worker(
        services.npm,
        services.queue,
        services.ledger,
        services.records,
        services.raw,
        services.people,
        services.clock,
        watching_since=position.watching_since,
        name=services.settings.name,
        shorten=lambda seconds: seconds / speed,
    )


def check(services: Services, *, hours: float) -> books.Report:
    """Compare both books over the last `hours`, and keep the result for the status page."""
    now = services.clock.now()
    report = books.compare(
        services.npm, services.ledger, services.records, services.raw, now=now, hours=hours
    )
    services.ledger.keep_report("books", now, report.summary())
    return report


def retry(services: Services, package: str, rev: int) -> bool:
    """Put a parked update back. False if there is no such line, or it is not parked.

    Queue first: if we die in between, the message finds a closed line and is dropped, and the
    update stays parked where a person can still see it.
    """
    entry = services.ledger.find(package, rev)
    if entry is None or entry.state is not State.PARKED:
        return False
    services.queue.put([entry.update], 5 / services.settings.speed)
    return services.ledger.reopen(entry.update, services.clock.now())
