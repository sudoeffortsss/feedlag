"""The pipeline's own poller and workers, not changed in any way, with this queue under them.

An hour of made-up npm traffic goes by in twelve seconds, or in a minute under the thread checker,
and the scheduler is killed all the time. Then the pipeline's own two books say whether anything was
lost.
"""

from __future__ import annotations

import random
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest

from feedlag import books
from feedlag.adapters.memory import MemoryLedger, MemoryRaw, MemoryRecords
from feedlag.adapters.scheduler import PoliteNpm, SchedulerQueue
from feedlag.poller import Poller, follow
from feedlag.ports import Job, Update
from feedlag.worker import Worker, work
from scheduler.processes import Scheduler
from scheduler.tests.slower import SLOWER
from tests.unit.test_whole_run import PEOPLE, START, busy_afternoon

SPEED = 300.0 / SLOWER


class FastClock:
    def __init__(self) -> None:
        self.started = time.monotonic()

    def now(self) -> float:
        return START + (time.monotonic() - self.started) * SPEED

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds / SPEED)


class FastQueue(SchedulerQueue):
    """The scheduler lives in real time. The pipeline here lives 300 times faster."""

    @property
    def hold(self) -> float:
        return super().hold * SPEED

    def put(self, updates: Sequence[Update], wait: float) -> None:
        super().put(updates, wait / SPEED)

    def later(self, job: Job, wait: float) -> None:
        super().later(job, wait / SPEED)


class OneAtATime:
    """The in-memory stores are made for one thread. Here many use them at once."""

    def __init__(self, store: object) -> None:
        self._store, self._lock = store, threading.Lock()

    def __getattr__(self, name: str) -> Any:
        def call(*args: Any, **more: Any) -> Any:
            with self._lock:
                return getattr(self._store, name)(*args, **more)

        return call


@pytest.fixture
def scheduler(tmp_path: Path) -> Iterator[Scheduler]:
    process = Scheduler(tmp_path, slack=300)
    yield process
    process.stop()


def test_nothing_is_lost_while_the_scheduler_dies_again_and_again(scheduler: Scheduler) -> None:
    clock = FastClock()
    npm = busy_afternoon(clock, 7, packages=120, events=600)  # type: ignore[arg-type]
    ledger: Any = OneAtATime(MemoryLedger())
    records: Any = OneAtATime(MemoryRecords())
    raw: Any = OneAtATime(MemoryRaw())
    queues = [FastQueue(scheduler.address, name=f"w{n}", listen=0.5) for n in range(4)]
    poller = Poller(npm, queues[0], ledger, raw, clock)
    poller.run_once()
    stop: list[bool] = []

    def start(run: Callable[..., None], *args: Any, **more: Any) -> threading.Thread:
        thread = threading.Thread(target=run, args=args, kwargs=more, daemon=True)
        thread.start()
        return thread

    threads = [start(follow, poller, stop)]
    for queue in queues[1:]:
        polite = PoliteNpm(npm, queue)
        one = Worker(
            polite,
            queue,
            ledger,
            records,
            raw,
            PEOPLE,
            clock,
            watching_since=START,
            name=queue.name,
        )
        threads.append(start(work, one, stop, at_once=4, idle=1.0))

    rng, deaths = random.Random(7), 0
    try:
        while clock.now() < START + 3_600:
            time.sleep(rng.uniform(0.3, 1.5))
            scheduler.kill()
            time.sleep(rng.uniform(0, 0.3))
            scheduler.start()
            deaths += 1
        until = time.monotonic() + 120 * SLOWER  # much of it is waiting for the disk
        while (first := books.first_book(ledger, raw)).still_open or clock.now() < START + 4_400:
            assert time.monotonic() < until, first
            time.sleep(0.1)
    finally:
        stop.append(True)  # else they go on for ever if this fails, and pytest never ends
    for thread in threads:
        thread.join()
    for queue in queues:
        queue.close()

    position = ledger.load_position()
    report = books.second_book(first, npm, ledger, records, 1_003, position.seq)
    assert deaths >= 5
    assert report.seen > 200
    assert report.balanced, report
    assert report.lost == report.parked == 0, report
    took = [event for entry in ledger.everything() for _, event in entry.log]
    assert not [event for event in took if "never came back" in event], "no worker lost its job"
