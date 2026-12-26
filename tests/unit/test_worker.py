"""One update from start to end, and everything that can go wrong on the way."""

import pytest

from feedlag.adapters.memory import JumpClock, MemoryRecords
from feedlag.core.people import People
from feedlag.core.record import Record
from feedlag.onebox import OneBox
from feedlag.ports import Entry, Job, State, Update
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
    assert line(box).reason.startswith("broken after 4 tries: JSONDecodeError")
    assert box.queue.next_at() is None  # it does not stay on the queue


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


def test_our_own_database_being_down_is_not_a_death(npm: FakeNpm, clock: JumpClock) -> None:
    records = DownRecords()
    box = OneBox(npm, clock, People(b"a test key, sixteen or more"), records=records)
    update = Update("old-news", 1, 1_003, False, START)
    box.queue.put([update], 0)
    for _ in range(10):
        [job] = box.queue.take(1)
        with pytest.raises(ConnectionError):
            box.worker().handle(job)
        clock.time += 31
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
            other = {**record, "rev": record["rev"] - 1, "owners": [], "changes": []}
            assert super().save(other, expected_rev)  # type: ignore[arg-type]
        return super().save(record, expected_rev)


def test_losing_a_race_means_comparing_again(npm: FakeNpm, clock: JumpClock) -> None:
    box = OneBox(npm, clock, People(b"a test key, sixteen or more"), records=RacingRecords())
    npm.change(pad(5), START + 20)
    box.run(START + 60)
    record = held(box)
    assert record["rev"] == 5
    # The other write had no owners, so compared with that one the owner list changed, exactly once.
    assert [(c["kind"], c["from_rev"]) for c in record["changes"]] == [("owners_changed", 4)]


def test_a_job_for_a_line_the_ledger_does_not_have(box: OneBox, npm: FakeNpm) -> None:
    """The poller died after queueing and before writing the line. The worker writes it."""
    job = Job(Update("old-news", 1, 1_003, False, START), "7")
    assert box.worker().handle(job) is State.RECORDED
    assert line(box, "old-news", 1).state is State.RECORDED
