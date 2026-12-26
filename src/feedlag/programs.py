"""The programs themselves: read the feed, do the work, compare the books.

Each one takes the services it needs and a `stop` list. It runs until something is put in that list,
finishes what it has in its hands, and returns.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager

from . import books, status
from .config import Services
from .core import waits
from .poller import TRAIL_EVERY, Poller, follow
from .ports import State
from .worker import Worker, work

log = logging.getLogger("feedlag.programs")

COUNT_EVERY = 30.0


@contextmanager
def counting(services: Services) -> Iterator[None]:
    """Add this program's requests to npm to the day's total, twice a minute.

    npm allows only so many a month, so the total has to outlive every one of our programs.
    """
    over, counted = threading.Event(), 0

    def write_down() -> None:
        nonlocal counted
        asked = services.public_npm.pace.turns
        if asked > counted:
            services.ledger.add_up("npm", int(services.clock.now() // 86_400), asked - counted)
            counted = asked

    def now_and_then() -> None:
        while not over.wait(COUNT_EVERY):
            try:
                write_down()
            except Exception:
                log.exception("the requests are counted again in a moment")

    helper = threading.Thread(target=now_and_then, daemon=True)
    helper.start()
    try:
        yield
    finally:
        over.set()
        helper.join()
        try:
            write_down()
        except Exception:
            log.exception("the requests of the last half minute are not counted")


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
    with counting(services):
        follow(poller, stop)


def run_worker(services: Services, stop: Sequence[bool]) -> None:
    worker = make_worker(services, stop)
    if worker is not None:
        with counting(services):
            work(worker, stop, at_once=services.settings.threads)


def serve_status(services: Services, stop: Sequence[bool]) -> None:
    services.records.make_indexes()
    page = status.Page(
        services.ledger,
        services.queue,
        services.records,
        services.clock,
        (services.settings.status_host, services.settings.status_port),
    )
    log.info("the page is at http://%s:%s", *page.http.server_address)
    status.serve(page, stop)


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
    """Compare both books over the last `hours`, and keep the result for the status page.

    An update we never heard of is taken in now. It still counts as lost in this report, because
    until this moment it was.
    """
    now = services.clock.now()
    with counting(services):
        report = books.compare(
            services.npm, services.ledger, services.records, services.raw, now=now, hours=hours
        )
    if report.until > report.since:
        services.ledger.keep_report("books", now, report.summary())
    if report.never_heard:
        log.warning("taking in %s updates that we had never heard of", len(report.never_heard))
        services.raw.keep_page(report.never_heard)
        services.queue.put(report.never_heard, 0)
        for update in report.never_heard:
            services.ledger.announce(update, now)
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
