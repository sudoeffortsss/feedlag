"""One update from start to end, and everything that can go wrong on the way."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from typing import Any

import pytest

from feedlag.adapters.memory import JumpClock, MemoryQueue, MemoryRecords
from feedlag.core import answers
from feedlag.core.people import People
from feedlag.core.record import Record
from feedlag.onebox import OneBox
from feedlag.ports import Entry, Job, Reply, State, Update
from feedlag.worker import TooManyRaces, work
from tests.fakes.npm import DAY, FakeNpm, document, manifest, unpublished

START = 1_800_000_000.0


@pytest.fixture
def clock() -> JumpClock:
    return JumpClock(START)


@pytest.fixture
def npm(clock: JumpClock) -> FakeNpm:
    fake = FakeNpm(clock)
    fake.change(document("old-news", 1, {"1.0.0": (DAY, manifest())}), START - 100)
    return fake


@pytest.fixture
def box(npm: FakeNpm, clock: JumpClock) -> OneBox:
    return OneBox(npm, clock, People(b"a test key, sixteen or more"))


def pad(rev: int, extra: dict | None = None):  # type: ignore[type-arg, no-untyped-def]
    versions = {"1.0.0": (START - 900 * DAY, manifest()), **(extra or {})}
    return document("left-pad", rev, versions, modified=START + rev)


def line(box: OneBox, package: str = "left-pad", rev: int = 5) -> Entry:
    found = box.ledger.find(package, rev)
    assert found is not None
    return found


def held(box: OneBox, package: str = "left-pad") -> Record:
    found = box.records.load(package)
    assert found is not None
    return found


def test_ready_on_the_first_question(box: OneBox, npm: FakeNpm) -> None:
    npm.change(pad(5), START + 20)
    box.run(START + 60)
    assert (line(box).state, line(box).tries, line(box).got_rev) == (State.RECORDED, 0, 5)
    assert [p for _, p in npm.asked] == ["left-pad"]
    seen = line(box).update.seen_at
    assert npm.asked[0][0] - seen == 20  # the first wait
    assert box.queue.counts().held == 0


def test_npm_hands_out_the_older_copy_first(box: OneBox, npm: FakeNpm) -> None:
    npm.change(pad(4), START + 1)
    npm.change(pad(5), START + 20, ready_after=60)
    box.run(START + 60)
    entry = line(box)
    assert (entry.state, held(box)["rev"]) == (State.RECORDED, 5)
    assert entry.tries == 3  # asked again after 5, 10 and 20 seconds
    assert "older: got 4, waiting for 5" in [event for _, event in entry.log]


def test_a_new_package_that_is_not_on_the_shelf_yet(box: OneBox, npm: FakeNpm) -> None:
    npm.change(pad(5), START + 20, ready_after=388)
    box.run(START + 60)
    assert line(box).state is State.RECORDED
    assert line(box).tries == 3
    assert len(npm.asked) == 4  # 20, 80, 200 and 440 seconds after it was seen


def test_a_brand_new_package_is_left_alone_for_a_while(box: OneBox, npm: FakeNpm) -> None:
    """At revision 1 the document takes minutes, so one patient question beats four early ones."""
    npm.change(pad(1), START + 20, ready_after=388)
    box.run(START + 60)
    assert line(box, rev=1).state is State.RECORDED
    assert line(box, rev=1).tries == 0
    assert [round(t - line(box, rev=1).update.seen_at) for t, _ in npm.asked] == [400]


def test_the_naive_way_would_have_been_wrong(npm: FakeNpm, clock: JumpClock) -> None:
    """Why the project exists: asked right away, npm gives the wrong copy and says 200."""
    npm.change(pad(4), START)
    npm.change(pad(5), START, ready_after=10)
    reply = npm.document("left-pad")
    assert reply.status == 200
    assert b'"_rev":"4-' in reply.body


@pytest.mark.parametrize("outright", [True, False])
def test_taken_down(box: OneBox, npm: FakeNpm, outright: bool) -> None:
    npm.change(pad(4), START + 1)
    if outright:
        npm.vanish("left-pad", 5, START + 100)
    else:
        npm.change(unpublished("left-pad", 5, START + 100), START + 100, deleted=True)
    box.run(START + 200)
    assert line(box).state is State.GONE
    record = held(box)
    assert record["gone_at"] is not None
    assert [x["v"] for x in record["versions"]] == ["1.0.0"]
    assert [c["kind"] for c in record["changes"]] == ["package_removed"]


def test_npm_says_slow_down(box: OneBox, npm: FakeNpm) -> None:
    npm.change(pad(5), START + 20)
    npm.busy_until, npm.retry_after = START + 120, "100"
    box.run(START + 60)
    assert line(box).state is State.RECORDED
    assert len(npm.asked) == 2
    assert npm.asked[1][0] - npm.asked[0][0] == 100


def test_a_body_that_never_makes_sense_is_parked_with_the_reason(box: OneBox, npm: FakeNpm) -> None:
    npm.change(pad(5), START + 20)
    npm.copies["left-pad"] = [(START, b'{"_id": "left-pad", "_rev": "5-')]
    box.run(START + 60)
    assert line(box).state is State.PARKED
    assert line(box).reason.startswith("broken 4 times: JSONDecodeError")
    assert box.queue.next_at() is None  # it does not stay on the queue


def test_a_document_we_cannot_make_a_record_of(
    box: OneBox, npm: FakeNpm, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Then something is wrong with this one package, and the others should not wait for a day."""

    def confused(*_: object) -> Record:
        raise TypeError("versions is a number")

    monkeypatch.setattr("feedlag.worker.build", confused)
    npm.change(pad(5), START + 20)
    box.run(START + 60)
    assert line(box).reason == "broken 4 times: TypeError: versions is a number"


def test_404_forever_is_parked_after_sixteen_questions(box: OneBox, npm: FakeNpm) -> None:
    npm.change(pad(5), START + 20, ready_after=10 * DAY)
    box.run(START + 60)
    assert line(box).state is State.PARKED
    assert len(npm.asked) == 16


def test_a_parked_update_can_be_put_back(box: OneBox, npm: FakeNpm, clock: JumpClock) -> None:
    npm.change(pad(5), START + 20, ready_after=1 * DAY)
    box.run(START + 60)
    assert line(box).state is State.PARKED
    clock.time += 2 * DAY
    box.queue.put([line(box).update], 0)
    assert box.ledger.reopen(line(box).update, clock.now())
    box.run(0)
    assert (line(box).state, held(box)["rev"]) == (State.RECORDED, 5)


def test_the_same_message_twice_changes_nothing(box: OneBox, npm: FakeNpm) -> None:
    npm.change(pad(5), START + 20)
    box.run(START + 60)
    before, asked = held(box), len(npm.asked)
    box.queue.put([line(box).update], 0)
    box.run(0)
    assert held(box) == before
    assert len(npm.asked) == asked


def test_an_older_update_that_comes_late_is_already_covered(box: OneBox, npm: FakeNpm) -> None:
    npm.change(pad(5), START + 20)
    box.run(START + 60)
    late = Update("left-pad", 3, 990, False, START + 70)
    box.queue.put([late], 0)
    box.run(0)
    assert (line(box, rev=3).state, line(box, rev=3).got_rev) == (State.RECORDED, 5)
    assert len(npm.asked) == 1


def test_a_worker_that_dies_is_noticed_and_the_update_still_finishes(
    box: OneBox, npm: FakeNpm, clock: JumpClock
) -> None:
    npm.change(pad(5), START + 1)
    box.poller.run_once()
    clock.time = START + 16
    box.poller.run_once()
    clock.time += 21
    [job] = box.queue.take(1)
    box.ledger.start(job.update, "worker-that-dies", clock.now())  # and then nothing
    box.run(0)
    entry = line(box)
    assert (entry.state, entry.deaths) == (State.RECORDED, 1)
    assert "worker-that-dies never came back" in [event for _, event in entry.log]
    assert entry.settled_at is not None
    assert entry.settled_at - entry.update.seen_at == 21 + 180  # when the queue gave it out again


class PowerCut(BaseException):
    """Not an Exception, so nothing in the program can catch it by accident."""


STEPS = ["raw.keep_record", "records.save", "ledger.settle", "queue.done"]


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("where", STEPS)
def test_a_worker_can_die_at_any_step(
    box: OneBox,
    npm: FakeNpm,
    clock: JumpClock,
    monkeypatch: pytest.MonkeyPatch,
    where: str,
    when: str,
) -> None:
    """Three minutes later somebody else gets the message and finishes what the first one began."""
    npm.change(pad(4), START + 1)
    box.run(START + 60)
    update = npm.change(pad(5, {"1.1.0": (START + 100, manifest("bob"))}), START + 100)
    clock.time = START + 130
    box.queue.put([update], 0)

    part, method = where.split(".")
    target = getattr(box, part)
    real = getattr(target, method)

    def cut(*args: Any, **how: Any) -> None:
        if when == "after":
            real(*args, **how)
        raise PowerCut

    [job] = box.queue.take(1)
    with monkeypatch.context() as patched:
        patched.setattr(target, method, cut)
        with pytest.raises(PowerCut):
            box.worker("worker-that-dies").handle(job)

    clock.time += 181
    box.run(0)
    assert line(box).state is State.RECORDED  # a line that stays open for ever is a loss as well
    named = [c["kind"] for c in held(box)["changes"]]
    assert named == ["woke_up", "new_publisher"]  # each of them once
    assert box.queue.next_at() is None
    stored_before = where in STEPS[2:] or (where, when) == ("records.save", "after")
    assert len(npm.asked) == (2 if stored_before else 3)  # what is stored is not asked for again


def test_an_update_that_kills_every_worker_is_parked(
    box: OneBox, npm: FakeNpm, clock: JumpClock
) -> None:
    update = npm.change(pad(5), START)
    box.queue.put([update], 0)
    for n in range(3):
        [job] = box.queue.take(1)
        box.ledger.start(job.update, f"worker-{n}", clock.now())  # and then nothing
        clock.time += 181
    box.run(0)
    assert (line(box).state, line(box).reason) == (State.PARKED, "3 workers died on it")
    assert npm.asked == []  # nobody tried a fourth time


class DownRecords(MemoryRecords):
    down = True

    def load(self, package: str) -> Record | None:
        if self.down:
            raise ConnectionError("no database")
        return super().load(package)


def test_two_days_without_our_database_need_no_person(npm: FakeNpm, clock: JumpClock) -> None:
    """Nobody dies of it, and it says nothing about this one update. A new worker each time, so
    none of them may think that things went well before it came.
    """
    records = DownRecords()
    box = OneBox(npm, clock, People(b"a test key, sixteen or more"), records=records)
    update = Update("old-news", 1, 1_003, False, START)
    box.queue.put([update], 0)
    while clock.time < START + 2 * DAY:
        clock.time = max(clock.time, box.queue.next_at() or 0)
        [job] = box.queue.take(1)
        with pytest.raises(ConnectionError):
            box.worker().handle(job)
    records.down = False
    box.run(0)
    entry = line(box, "old-news", 1)
    assert (entry.state, entry.deaths, entry.tries) == (State.RECORDED, 0, 0)


class RacingRecords(MemoryRecords):
    """Someone else writes the same package between our read and our write, once."""

    raced = False

    def save(self, record: Record, expected_rev: int | None) -> bool:
        if not self.raced:
            self.raced = True
            other = {**record, "rev": record["rev"] - 1, "owners": ["cat"], "changes": []}
            assert super().save(other, expected_rev)  # type: ignore[arg-type]
        return super().save(record, expected_rev)


def test_losing_a_race_means_comparing_again(npm: FakeNpm, clock: JumpClock) -> None:
    box = OneBox(npm, clock, People(b"a test key, sixteen or more"), records=RacingRecords())
    npm.change(pad(5), START + 20)
    box.run(START + 60)
    record = held(box)
    assert record["rev"] == 5
    # The other write had another owner, so compared with that one the owners changed, exactly once.
    assert [(c["kind"], c["from_rev"]) for c in record["changes"]] == [("owners_changed", 4)]


def test_a_job_for_a_line_the_ledger_does_not_have(box: OneBox, npm: FakeNpm) -> None:
    """The poller died after queueing and before writing the line. The worker writes it."""
    job = Job(Update("old-news", 1, 1_003, False, START), "7")
    assert box.worker().handle(job) is State.RECORDED
    assert line(box, "old-news", 1).state is State.RECORDED


class OvertakenRecords(MemoryRecords):
    """Someone else writes a newer copy between our read and our write, once."""

    raced = False

    def save(self, record: Record, expected_rev: int | None) -> bool:
        if not self.raced:
            self.raced = True
            newer: Record = {**record, "rev": record["rev"] + 1}
            assert super().save(newer, expected_rev)
        return super().save(record, expected_rev)


def test_a_slow_worker_does_not_write_over_a_newer_copy(npm: FakeNpm, clock: JumpClock) -> None:
    box = OneBox(npm, clock, People(b"a test key, sixteen or more"), records=OvertakenRecords())
    npm.change(pad(5), START + 20)
    box.run(START + 60)
    assert held(box)["rev"] == 6
    assert (line(box).state, line(box).got_rev) == (State.RECORDED, 6)


def test_every_record_is_kept_raw_as_well(box: OneBox, npm: FakeNpm) -> None:
    """The stored record only shows the latest state. To run it all again we need each step."""
    npm.change(pad(5), START + 5)
    npm.change(pad(6, {"1.1.0": (START + 60, manifest())}), START + 60)
    box.run(START + 100)
    kept = box.raw.kept_records
    assert sorted(kept) == [("left-pad", 5), ("left-pad", 6)]
    assert [x["v"] for x in kept["left-pad", 6]["versions"]] == ["1.0.0", "1.1.0"]


def test_copies_of_one_message_are_not_dead_workers(
    box: OneBox, npm: FakeNpm, clock: JumpClock
) -> None:
    """The queue may hand out the same message twice, and a crash can queue it again."""
    update = npm.change(pad(5), START)
    box.queue.put([update] * 5, 0)
    jobs = box.queue.take(10)
    for n in range(4):  # four workers have it at the same moment and wait for npm
        box.ledger.start(jobs[n].update, f"worker-{n}", clock.now(), hold=180)
    assert box.worker("worker-4").handle(jobs[4]) is State.RECORDED
    assert line(box).deaths == 0


def test_one_garbled_answer_after_patient_ones_is_not_the_end(box: OneBox, npm: FakeNpm) -> None:
    npm.change(pad(4), START + 1)
    npm.change(pad(5), START + 16, ready_after=300)
    ask, asked = npm.document, []

    def garbled_once(package: str) -> Reply:
        asked.append(package)
        return Reply(200, b"<html>try again</html>") if len(asked) == 5 else ask(package)

    npm.document = garbled_once  # type: ignore[method-assign]
    box.run(START + 60)
    assert line(box).state is State.RECORDED
    assert line(box).times("broken") == 1
    assert line(box).times("older") > 3  # patience and garbage are counted apart


def test_two_days_without_npm_need_no_person(box: OneBox, npm: FakeNpm) -> None:
    npm.busy_until = START + 2 * DAY
    for n in range(20):
        npm.change(pad(5) | {"_id": f"p{n}", "name": f"p{n}"}, START + 60 + n)
    box.run(START + 300)
    assert {e.state for e in box.ledger.everything()} == {State.RECORDED}


class HalfBack(MemoryRecords):
    """Refuses everything for 26 hours, and every other write for ten minutes after that."""

    asked = 0

    def __init__(self, clock: JumpClock) -> None:
        super().__init__()
        self.clock = clock

    def save(self, record: Record, expected_rev: int | None) -> bool:
        self.asked += 1
        away = self.clock.now() - START - 26 * 3_600
        if away < 0 or (away < 600 and self.asked % 2):
            raise ConnectionError("no database")
        return super().save(record, expected_rev)


def test_a_database_that_comes_back_slowly_needs_no_person(npm: FakeNpm, clock: JumpClock) -> None:
    """The first one that gets through must not be held against all the others."""
    box = OneBox(npm, clock, People(b"a test key, sixteen or more"), records=HalfBack(clock))
    updates = [npm.change(pad(5) | {"_id": f"p{n}", "name": f"p{n}"}, START) for n in range(20)]
    box.queue.put(updates, 0)
    worker = box.worker()
    while (at := box.queue.next_at()) is not None:
        clock.time = max(clock.time, at)
        for job in box.queue.take(20):
            with suppress(ConnectionError):
                worker.handle(job)
    assert {e.state for e in box.ledger.everything()} == {State.RECORDED}


class OneTooLarge(MemoryRecords):
    def save(self, record: Record, expected_rev: int | None) -> bool:
        if record["_id"] == "old-news":
            raise ValueError("too large")  # what MongoDB says to more than 16 MB
        return super().save(record, expected_rev)


def test_what_we_can_never_store_is_set_aside_after_a_day(npm: FakeNpm, clock: JumpClock) -> None:
    """Others got through in that time, so it is this one."""
    box = OneBox(npm, clock, People(b"a test key, sixteen or more"), records=OneTooLarge())
    another = Job(npm.change(pad(5), START), "0")
    box.queue.put([Update("old-news", 1, 1_003, False, START)], 0)
    worker = box.worker()
    while (at := box.queue.next_at()) is not None:
        clock.time = max(clock.time, at)
        [job] = box.queue.take(1)
        with pytest.raises(ValueError, match="too large"):
            worker.handle(job)
        if len(npm.asked) == 3:
            assert worker.handle(another) is State.RECORDED
    npm.asked = [x for x in npm.asked if x[1] == "old-news"]
    entry = line(box, "old-news", 1)
    assert (entry.state, entry.deaths) == (State.PARKED, 0)
    assert entry.reason == f"our side failed: ValueError, {len(npm.asked)} times"
    assert len(npm.asked) == 101  # soon only every 15 minutes, not every 30 seconds


def test_an_update_put_back_by_hand_starts_counting_again(
    box: OneBox, npm: FakeNpm, clock: JumpClock
) -> None:
    npm.change(pad(5), START + 20, ready_after=10 * DAY)
    box.run(START + 60)
    box.ledger.reopen(line(box).update, clock.now())
    assert (line(box).times("missing"), line(box).reason) == (0, "")


def test_one_bad_update_does_not_stop_the_others(
    box: OneBox, npm: FakeNpm, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The loop itself, with threads. Everything else here hands the jobs over one by one."""
    stop: list[bool] = []
    updates = [npm.change(pad(5) | {"_id": f"p{n}", "name": f"p{n}"}, START) for n in range(20)]
    box.queue.put(updates, 0)
    save, lock = box.records.save, threading.Lock()

    def picky(record: Record, expected_rev: int | None) -> bool:
        if record["_id"] == "p7":
            raise ValueError("not this one")
        with lock:
            stop.extend([True] * (len(box.records.packages) == 18))  # this one is the nineteenth
            return save(record, expected_rev)

    monkeypatch.setattr(box.records, "save", picky)
    work(box.worker(), stop, at_once=4, idle=0.0)  # were time to pass, p7 would be due again
    assert set(box.records.packages) == {f"p{n}" for n in range(20) if n != 7}
    assert line(box, "p7").log[-1][1] == "our side failed: ValueError"
    assert caplog.messages == ["could not finish p7 5: ValueError('not this one')"]


def test_a_queue_that_hiccups_does_not_cost_a_thread(
    box: OneBox, caplog: pytest.LogCaptureFixture
) -> None:
    """A thread that ends is missed by nobody: the others go on, only slower."""
    stop: list[bool] = []
    alive: set[int] = set()

    class Hiccup(MemoryQueue):
        failed = 0

        def take(self, most: int) -> list[Job]:
            if self.failed < 3:
                self.failed += 1
                raise ConnectionError("the queue did not answer")
            alive.add(threading.get_ident())
            if len(alive) == 4:
                stop.append(True)
            return []

    worker = box.worker()
    worker.queue = Hiccup(box.clock)
    work(worker, stop, at_once=4)
    assert len(alive) == 4
    stories = [bool(r.exc_info) for r in caplog.records]
    assert sorted(stories) == [False, False, True]  # the whole story once, one line after that


def test_after_a_day_without_workers_nothing_is_too_old(
    box: OneBox, npm: FakeNpm, clock: JumpClock
) -> None:
    """The day counts from the first question, not from when the update was seen."""
    npm.change(pad(5), START - DAY - 3_600)
    npm.busy_until = START + 10
    box.queue.put([Update("left-pad", 5, 1_006, False, START - DAY - 3_600)], 0)
    box.run(0)
    assert (line(box).state, line(box).times("busy")) == (State.RECORDED, 1)


def test_put_back_after_a_day_it_gets_a_whole_new_day(
    box: OneBox, npm: FakeNpm, clock: JumpClock
) -> None:
    npm.change(pad(5), START + 20, ready_after=3 * DAY)
    box.run(START + 60)
    assert line(box).state is State.PARKED
    clock.time = START + 3 * DAY - 60
    box.queue.put([line(box).update], 0)
    box.ledger.reopen(line(box).update, clock.now())
    box.run(0)
    assert (line(box).state, line(box).tries) == (State.RECORDED, 2)


def test_a_drill_makes_every_wait_shorter(box: OneBox, npm: FakeNpm, clock: JumpClock) -> None:
    update = npm.change(pad(5), START, ready_after=10 * DAY)
    box.queue.put([update], 0)
    worker = box.worker()
    worker._shorten = lambda seconds: seconds / 10
    [job] = box.queue.take(1)
    worker.handle(job)
    assert (line(box).next_at, box.queue.next_at()) == (START + 6, START + 6)


class NeverMyTurn(MemoryRecords):
    def save(self, record: Record, expected_rev: int | None) -> bool:
        return False


def test_losing_every_race_ends_at_some_point(npm: FakeNpm, clock: JumpClock) -> None:
    records = NeverMyTurn()
    box = OneBox(npm, clock, People(b"a test key, sixteen or more"), records=records)
    box.queue.put([Update("old-news", 1, 1_003, False, START)], 0)
    [job] = box.queue.take(1)
    with pytest.raises(TooManyRaces):
        box.worker().handle(job)
    assert line(box, "old-news", 1).log[-1][1] == "our side failed: TooManyRaces"


@pytest.mark.parametrize(("big", "expected"), [(0, 1), (10**9, 4)])
def test_big_documents_are_opened_one_at_a_time(
    box: OneBox, npm: FakeNpm, monkeypatch: pytest.MonkeyPatch, big: int, expected: int
) -> None:
    """Four threads have one each. Small ones may be open at the same time, big ones may not."""
    update = npm.change(pad(5), START)
    monkeypatch.setattr("feedlag.worker.BIG", big)
    read, lock, at_once = answers.read, threading.Lock(), []
    open_now: list[int] = []

    def slow(*args: Any, **how: Any) -> Any:
        with lock:
            open_now.append(1)
            at_once.append(len(open_now))
        time.sleep(0.2)  # long enough for all four to be here, on a slow machine as well
        with lock:
            open_now.pop()
        return read(*args, **how)

    monkeypatch.setattr("feedlag.worker.answers.read", slow)
    worker = box.worker()
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda _: worker._ask(update), range(4)))
    assert max(at_once) == expected
