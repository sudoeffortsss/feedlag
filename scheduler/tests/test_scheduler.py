"""The real scheduler process, reached through the adapter that the pipeline uses."""

from __future__ import annotations

import json
import struct
import threading
import time
import zlib
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path

import pytest

from feedlag.adapters.scheduler import PoliteNpm, SchedulerQueue
from feedlag.ports import Job, NotQueued, Queue, Reply, Update
from scheduler.processes import OUT, PROGRAM, Process, Scheduler, changes, worker
from scheduler.tests.slower import SLOWER, ms

# What the other two queues have to do as well. Imported, so that all three run the same tests.
from tests.integration.test_contracts import (
    Clockwork,
    test_a_message_comes_back_if_nobody_finishes_it,
    test_a_message_waits_before_it_is_handed_out,
    test_more_than_ten_at_once,
    test_putting_one_back_does_not_hold_up_the_others,
)

__all__ = [
    "test_a_message_comes_back_if_nobody_finishes_it",
    "test_a_message_waits_before_it_is_handed_out",
    "test_more_than_ten_at_once",
    "test_putting_one_back_does_not_hold_up_the_others",
]


def up(package: str = "left-pad", rev: int = 5) -> Update:
    return Update(package, rev, 1_000 + rev, False, 1_800_000_000.0)


@pytest.fixture
def run(tmp_path: Path) -> Iterator[Callable[..., Scheduler]]:
    started: list[Process] = []

    def start(**flags: object) -> Scheduler:
        started.append(Scheduler(tmp_path, PROGRAM, **flags))
        return started[-1]  # type: ignore[return-value]

    yield start
    for process in started:
        process.stop()


@pytest.fixture
def connect() -> Iterator[Callable[..., SchedulerQueue]]:
    opened: list[SchedulerQueue] = []

    def open_queue(scheduler: Scheduler, name: str = "w", listen: float = 5.0) -> SchedulerQueue:
        opened.append(SchedulerQueue(scheduler.address, name=name, listen=listen * SLOWER))
        return opened[-1]

    yield open_queue
    for queue in opened:
        queue.close()


class SlowQueue(SchedulerQueue):
    """The shared tests say "one second" and mean a second on a quick machine."""

    def put(self, updates: Sequence[Update], wait: float) -> None:
        super().put(updates, wait * SLOWER)

    def later(self, job: Job, wait: float) -> None:
        super().later(job, wait * SLOWER)


class SlowClock(Clockwork):
    def wait(self, seconds: float) -> None:
        time.sleep((seconds + 0.2) * SLOWER)


@pytest.fixture
def queue_and_time(run: Callable[..., Scheduler]) -> Iterator[tuple[Queue, Clockwork]]:
    queue = SlowQueue(run(hold_ms=ms(2)).address, listen=0.5 * SLOWER)
    yield queue, SlowClock(None)
    queue.close()


def eventually(check: Callable[[], object], seconds: float = 20.0) -> None:
    until = time.monotonic() + seconds * SLOWER
    while not check():
        assert time.monotonic() < until, "it never happened"
        time.sleep(0.02)


def test_an_update_arrives_exactly_as_it_was_handed_in(
    run: Callable[..., Scheduler], connect: Callable[..., SchedulerQueue]
) -> None:
    queue = connect(run())
    update = Update("@types/ünicode", 2**40, 119_000_000_000, True, 1_766_700_000.123)
    queue.put([update], 0)
    assert [job.update for job in queue.take(1)] == [update]


def test_handing_in_the_same_updates_again_changes_nothing(
    run: Callable[..., Scheduler], connect: Callable[..., SchedulerQueue]
) -> None:
    queue = connect(run())
    many = [up(f"p{n}", n + 1) for n in range(2_500)]
    queue.put(many, 60)
    queue.put(many, 60)
    assert (queue.counts().ready, queue.counts().held) == (0, 2_500)


def test_three_workers_share_the_work(run: Callable[..., Scheduler], tmp_path: Path) -> None:
    scheduler, log = run(), tmp_path / "log"
    workers = [worker(scheduler.address, f"worker-{n}", log, 0.05) for n in range(3)]
    try:
        queue = SchedulerQueue(scheduler.address)
        queue.put([up(f"p{n}") for n in range(60)], 0.5)
        eventually(lambda: log.exists() and not queue.counts().held + queue.counts().ready)
    finally:
        for one in workers:
            one.stop()
    lines = [json.loads(line) for line in log.read_text().splitlines()]
    took = [line for line in lines if line["did"] == "took"]
    assert Counter(line["package"] for line in took) == {f"p{n}": 1 for n in range(60)}
    assert all(share >= 10 for share in Counter(line["who"] for line in took).values())


def test_the_scheduler_dies_again_and_again_and_every_job_still_runs_exactly_once(
    run: Callable[..., Scheduler], connect: Callable[..., SchedulerQueue]
) -> None:
    scheduler = run(slack=100)  # the journal is written anew every now and then as well
    ran: Counter[str] = Counter()
    stop: list[bool] = []

    def work(queue: SchedulerQueue) -> None:
        while not stop:
            for job in queue.take(1):
                ran[job.update.package] += 1
                time.sleep(0.01)
                queue.done(job)

    queues = [connect(scheduler, f"w{n}", 0.5) for n in range(3)]
    threads = [threading.Thread(target=work, args=[queue], daemon=True) for queue in queues]
    for thread in threads:
        thread.start()
    poller = connect(scheduler)
    try:
        for turn in range(6):
            poller.put([up(f"p{turn}-{n}") for n in range(100)], 0)
            time.sleep(0.2)
            scheduler.kill()
            poller_thread = threading.Thread(target=poller.put, args=[[up(f"late-{turn}")], 0])
            poller_thread.start()  # handed in while nobody is there to take it
            scheduler.start()
            poller_thread.join()
        # Most of this is waiting for the disk, which has to have every step of every job. That is
        # nine seconds on a quiet laptop. With flushes of 28 ms it was 23, and nothing was lost.
        eventually(lambda: sum(ran.values()) >= 606 and not poller.counts().held, seconds=120)
    finally:
        stop.append(True)  # else they go on for ever if this fails, and pytest never ends
    for thread in threads:
        thread.join()
    assert set(ran.values()) == {1}
    assert len(ran) == 606


def test_a_frozen_worker_loses_its_job_and_its_answer_comes_too_late(
    run: Callable[..., Scheduler], connect: Callable[..., SchedulerQueue], tmp_path: Path
) -> None:
    scheduler, log = run(silence_ms=ms(2)), tmp_path / "log"
    frozen = worker(scheduler.address, "frozen", log, 1.0)
    try:
        queue = connect(scheduler, "other")
        queue.put([up()], 0)
        eventually(lambda: log.exists() and "took" in log.read_text())
        frozen.freeze()
        [job] = queue.take(1)
        assert job.update == up()
        frozen.thaw()
        eventually(lambda: "no longer had" in log.read_text())
        [mine] = [w for w in queue.look().workers if w.name == "other"]
        assert [held.ticket for held in mine.holding] == [int(job.receipt)], "still ours"
        queue.done(job)
        assert (queue.counts().ready, queue.counts().held) == (0, 0)
    finally:
        frozen.stop()


def test_the_scheduler_itself_is_frozen_and_nobody_loses_a_job_for_it(
    run: Callable[..., Scheduler], connect: Callable[..., SchedulerQueue]
) -> None:
    scheduler = run(silence_ms=ms(4))
    busy, other = connect(scheduler, "busy"), connect(scheduler, "other", 3.0)
    busy.put([up()], 0)
    [job] = busy.take(1)
    scheduler.freeze()
    time.sleep(6 * SLOWER)  # longer than a worker may be silent, but this time it is not the worker
    scheduler.thaw()
    assert other.take(1) == []
    busy.done(job)
    assert busy.no_longer_ours == 0
    assert busy.counts().held == 0


def test_the_computers_clock_was_set_back(tmp_path: Path) -> None:
    """The journal ends an hour from now, with a job that is due one second after that."""
    if "scheduler.plain" in PROGRAM:
        pytest.skip("the Python version has a journal of its own")
    last = int(time.time() * 1000) + 3_600_000
    put, slot, ticket, rev, seq = 1, 0, 0, 5, 1_005
    job = struct.pack("<BIqQqqd?I", put, slot, last + 1_000, ticket, rev, seq, 1.8e9, False, 8)
    record = struct.pack("<Iq", len(job) + 8, last) + job + b"left-pad"
    checksum = struct.pack("<I", zlib.crc32(record))
    title, mark = b"feedlag journal 2\n", b"\xferecord\n"
    (tmp_path / "journal").write_bytes(title + mark + checksum + record)
    scheduler = Scheduler(tmp_path)
    queue = SchedulerQueue(scheduler.address, listen=5 * SLOWER)
    try:
        started = time.monotonic()
        [found] = queue.take(1)
        assert found.update == up()
        waited = time.monotonic() - started
        assert 0.5 < waited < 3 * SLOWER, "after a second, not after an hour"
    finally:
        queue.close()
        scheduler.stop()


class BusyNpm:
    """Answers 429 to the first question and 200 to all later ones."""

    def __init__(self) -> None:
        self.asked: list[float] = []

    def head(self) -> int:
        raise NotImplementedError

    def page(self, since: int, most: int) -> object:
        raise NotImplementedError

    def document(self, package: str) -> Reply:
        self.asked.append(time.monotonic())
        if len(self.asked) == 1:
            return Reply(429, retry_after=str(2 * SLOWER))
        return Reply(200)


def test_when_npm_tells_one_worker_to_slow_down_everybody_stops(
    run: Callable[..., Scheduler], connect: Callable[..., SchedulerQueue]
) -> None:
    scheduler, npm = run(), BusyNpm()
    first, second = connect(scheduler, "first"), connect(scheduler, "second")
    first.put([up("a"), up("b"), up("c")], 0)
    a, b = first.take(1) + second.take(1)
    assert PoliteNpm(npm, first).document("a").status == 429  # type: ignore[arg-type]
    eventually(second.break_left)
    told = PoliteNpm(npm, second).document("b")  # type: ignore[arg-type]
    assert told.status == 429, "it was not even asked"
    assert float(told.retry_after or 0) > SLOWER
    late = SchedulerQueue(scheduler.address, name="late", listen=0.5 * SLOWER)
    assert late.take(1) == [], "and nobody gets a new job"
    assert late.break_left() > 0, "not even a worker that has only just arrived"
    assert late.counts().ready == 1
    for queue, job in ((first, a), (second, b)):
        queue.later(job, 0)
    [job] = first.take(1)
    PoliteNpm(npm, first).document(job.update.package)  # type: ignore[arg-type]
    assert len(npm.asked) == 2
    assert npm.asked[1] - npm.asked[0] >= 2 * SLOWER
    late.close()


def test_npm_cannot_stop_anybody_for_a_year(
    run: Callable[..., Scheduler], connect: Callable[..., SchedulerQueue]
) -> None:
    scheduler = run()
    first, second = connect(scheduler, "first", 0.5), connect(scheduler, "second", 0.5)
    assert first.take(1) + second.take(1) == []
    first.slow_down(365 * 86_400)
    eventually(lambda: 0 < first.break_left() <= 900 and 0 < second.break_left() <= 900)


def test_never_more_than_so_many_a_second(
    run: Callable[..., Scheduler], connect: Callable[..., SchedulerQueue]
) -> None:
    scheduler = run(per_second=20)
    queues = [connect(scheduler, f"w{n}", 1.0) for n in range(3)]
    queues[0].put([up(f"p{n}") for n in range(200)], 0)

    def work(queue: SchedulerQueue, until: float) -> None:
        while time.monotonic() < until:
            for job in queue.take(5):
                queue.done(job)

    threads = [threading.Thread(target=work, args=[q, time.monotonic() + 3]) for q in queues]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    # By the scheduler's own clock, from its journal. When a job arrives here says little: on a busy
    # machine several come at once.
    if "scheduler.plain" in PROGRAM:
        pytest.skip("the Python version has a journal of its own")
    times = [now for now, kind, _ in changes(scheduler.journal) if kind == OUT]
    assert len(times) >= 40 / SLOWER
    for t in times:
        in_a_second = sum(t <= other < t + 1_000 for other in times)
        assert in_a_second <= 22, "twenty, and two that it may have been late with"


def test_a_scheduler_that_is_away_for_good(
    run: Callable[..., Scheduler], caplog: pytest.LogCaptureFixture
) -> None:
    scheduler = run()
    queue = SchedulerQueue(scheduler.address, listen=2 * SLOWER, patience=0.5 * SLOWER)
    queue.put([up("a")], 0)
    [job] = queue.take(1)
    scheduler.kill()
    with pytest.raises(NotQueued) as refused:
        queue.put([up("b")], 0)
    assert refused.value.left == [up("b")]
    with pytest.raises(OSError, match="did not answer"):
        queue.counts()
    with pytest.raises(OSError, match="did not answer"):
        queue.done(job)
    assert queue.take(1) == []
    queue.done(Job(up("a"), "12345"))  # not ours, so there is nothing to wait for
    [said] = caplog.messages
    assert said == f"no connection to the scheduler at {scheduler.address}: UNAVAILABLE"
    queue.close()
