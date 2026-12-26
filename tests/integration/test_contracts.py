"""The in-memory versions and the real ones must behave the same, so both run the same tests.

Without this, a green unit test would only say that the code agrees with our own idea of SQS.
"""

from __future__ import annotations

import gzip
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import orjson
import pytest

from feedlag.adapters import aws as real
from feedlag.adapters.disk import DiskLedger, DiskQueue, DiskRaw
from feedlag.adapters.memory import (
    JumpClock,
    MemoryLedger,
    MemoryQueue,
    MemoryRaw,
    MemoryRecords,
)
from feedlag.adapters.mongo import MongoRecords
from feedlag.core.record import Change, Record, Version, taken_down
from feedlag.ports import Ledger, NotQueued, Position, Queue, Raw, Records, State, Update

NOW = 1_800_000_000.0


def up(package: str = "left-pad", rev: int = 5, seen_at: float = NOW) -> Update:
    return Update(package, rev, 1_000 + rev, False, seen_at)


# The ledger


@pytest.fixture(params=["memory", "disk", "dynamodb"])
def ledger(request: pytest.FixtureRequest, tmp_path: Path) -> Ledger:
    if request.param == "memory":
        return MemoryLedger()
    if request.param == "disk":
        return DiskLedger(tmp_path)
    aws, name = request.getfixturevalue("aws"), request.getfixturevalue("name")
    real.make_tables(aws("sqs"), aws("dynamodb"), aws("s3"), name)
    return real.DynamoLedger(aws("dynamodb"), name)


def test_a_line_is_opened_once(ledger: Ledger) -> None:
    assert ledger.announce(up(), NOW + 20)
    assert not ledger.announce(up(), NOW + 99)
    entry = ledger.find("left-pad", 5)
    assert entry is not None
    assert (entry.update, entry.state, entry.next_at) == (up(), State.OPEN, NOW + 20)
    assert ledger.find("left-pad", 6) is None


def test_known(ledger: Ledger) -> None:
    many = [up(f"p{n}", n) for n in range(1, 251)]
    for u in many[::2]:
        ledger.announce(u, NOW)
    assert ledger.known(many + many[:5]) == {(u.package, u.rev) for u in many[::2]}
    assert ledger.known([]) == set()


def test_where_things_stand(ledger: Ledger) -> None:
    for n in (1, 2, 3):
        ledger.announce(up("p", n), NOW)
    ledger.start(up("p", 2), "w", NOW)
    ledger.settle(up("p", 2), State.RECORDED, NOW, got_rev=2)
    ledger.settle(up("p", 3), State.PARKED, NOW, got_rev=None, reason="missing")
    asked = [("p", 3), ("p", 1), ("p", 2), ("p", 4), ("q", 1), ("p", 1)]
    assert ledger.states(asked) == {
        ("p", 1): State.OPEN,
        ("p", 2): State.RECORDED,
        ("p", 3): State.PARKED,
    }


def test_one_try_after_another(ledger: Ledger) -> None:
    ledger.announce(up(), NOW + 20)
    assert ledger.start(up(), "w1", NOW + 20).held_by == "w1"
    ledger.note(up(), "older: got 4, waiting for 5", NOW + 21, NOW + 26)
    entry = ledger.start(up(), "w2", NOW + 26)
    assert (entry.tries, entry.deaths, entry.held_by) == (1, 0, "w2")
    assert ledger.settle(up(), State.RECORDED, NOW + 27, got_rev=5)
    done = ledger.find("left-pad", 5)
    assert done is not None
    assert (done.state, done.got_rev, done.settled_at) == (State.RECORDED, 5, NOW + 27)
    assert (done.tries, done.held_by) == (1, "")
    assert [event for _, event in done.log] == [
        "seen in the feed",
        "older: got 4, waiting for 5",
        "recorded at revision 5",
    ]


def test_a_worker_that_never_signs_off_counts_as_a_death(ledger: Ledger) -> None:
    ledger.announce(up(), NOW)
    ledger.start(up(), "w1", NOW)
    entry = ledger.start(up(), "w2", NOW + 180)
    assert (entry.deaths, entry.held_by) == (1, "w2")
    ledger.release(up(), "our side failed: ConnectionError", NOW + 181, NOW + 211)
    entry = ledger.start(up(), "w3", NOW + 211)
    assert (entry.deaths, entry.tries) == (1, 0)  # signing off is not dying


def test_a_second_copy_of_the_message_is_not_a_death(ledger: Ledger) -> None:
    """Somebody only counts as dead once the time they had is up."""
    ledger.announce(up(), NOW)
    ledger.start(up(), "w1", NOW, hold=100)
    entry = ledger.start(up(), "w2", NOW + 99, hold=100)
    assert (entry.deaths, entry.held_by, entry.held_until) == (0, "w2", NOW + 199)
    entry = ledger.start(up(), "w3", NOW + 199, hold=100)
    assert (entry.deaths, entry.log[-1]) == (1, (NOW + 199, "w2 never came back"))


def test_signing_off_from_a_closed_line_changes_nothing(ledger: Ledger) -> None:
    """Two copies at once: one finishes while the other still hears "older" from npm."""
    ledger.announce(up(), NOW)
    ledger.start(up(), "w1", NOW, hold=100)
    ledger.settle(up(), State.RECORDED, NOW + 1, got_rev=5)
    before = ledger.find("left-pad", 5)
    ledger.note(up(), "older: got 4, waiting for 5", NOW + 2, NOW + 7)
    ledger.release(up(), "our side failed: ConnectionError", NOW + 3, NOW + 33)
    assert ledger.find("left-pad", 5) == before


def test_start_opens_a_line_that_is_missing(ledger: Ledger) -> None:
    entry = ledger.start(up(), "w1", NOW)
    assert (entry.state, entry.held_by, entry.update) == (State.OPEN, "w1", up())
    assert not ledger.announce(up(), NOW)


def test_the_first_ending_stands(ledger: Ledger) -> None:
    ledger.announce(up(), NOW)
    ledger.start(up(), "w1", NOW)
    assert ledger.settle(up(), State.PARKED, NOW + 1, got_rev=None, reason="missing")
    assert not ledger.settle(up(), State.RECORDED, NOW + 2, got_rev=5)
    entry = ledger.start(up(), "w2", NOW + 3)
    assert (entry.state, entry.reason, entry.got_rev) == (State.PARKED, "missing", None)


def test_only_a_parked_line_can_be_reopened(ledger: Ledger) -> None:
    ledger.announce(up(), NOW)
    assert not ledger.reopen(up(), NOW)
    ledger.start(up(), "w1", NOW)
    ledger.note(up(), "missing", NOW, NOW)
    ledger.start(up(), "w1", NOW)
    ledger.settle(up(), State.PARKED, NOW + 1, got_rev=None, reason="missing")
    assert ledger.reopen(up(), NOW + 2)
    entry = ledger.find("left-pad", 5)
    assert entry is not None
    assert (entry.state, entry.tries, entry.settled_at) == (State.OPEN, 0, None)
    assert (entry.reason, entry.times("missing"), entry.next_at) == ("", 0, NOW + 2)
    assert [e.update for e in ledger.oldest(State.OPEN, 5)] == [up()]
    assert ledger.oldest(State.PARKED, 5) == []


def test_the_oldest_ones_on_each_shelf(ledger: Ledger) -> None:
    for n in (3, 1, 2, 4, 5):
        ledger.announce(up(f"p{n}", 1, NOW + n), NOW)
    ledger.start(up("p1", 1, NOW + 1), "w", NOW)
    ledger.settle(up("p1", 1, NOW + 1), State.RECORDED, NOW, got_rev=1)
    ledger.start(up("p3", 1, NOW + 3), "w", NOW)
    ledger.settle(up("p3", 1, NOW + 3), State.PARKED, NOW, got_rev=None, reason="missing")
    assert [e.update.package for e in ledger.oldest(State.OPEN, 2)] == ["p2", "p4"]
    assert [e.update.package for e in ledger.oldest(State.PARKED, 2)] == ["p3"]
    assert (ledger.count(State.OPEN), ledger.count(State.PARKED)) == (3, 1)


def test_reports_come_back_newest_first(ledger: Ledger) -> None:
    for n in range(3):
        ledger.keep_report("drill", NOW + n, {"lost": 0, "n": n})
    ledger.keep_report("books", NOW, {"lost": 0})
    assert ledger.reports("drill", 2) == [
        {"at": NOW + 2, "lost": 0, "n": 2},
        {"at": NOW + 1, "lost": 0, "n": 1},
    ]
    assert ledger.reports("nothing", 2) == []


def test_totals_per_day(ledger: Ledger) -> None:
    for day, n in ((100, 5), (101, 7), (101, 1), (99, 4)):
        ledger.add_up("npm", day, n)
    ledger.add_up("other", 101, 1_000)
    assert ledger.added_up("npm", 100) == {100: 5, 101: 8}
    assert ledger.added_up("nothing", 0) == {}


def test_the_history_of_one_package(ledger: Ledger) -> None:
    for u in (up("a", 7), up("a", 5), up("b", 6), up("a", 12)):
        ledger.announce(u, NOW)
    assert [e.update.rev for e in ledger.history("a")] == [5, 7, 12]
    assert ledger.history("nobody") == []


def test_everything_leaves_out_our_place_in_the_feed(ledger: Ledger) -> None:
    ledger.save_position(Position(7, NOW), None)
    ledger.keep_report("books", NOW, {"lost": 0})
    ledger.announce(up(), NOW)
    assert [e.update for e in ledger.everything()] == [up()]


def test_our_place_moves_only_if_nobody_else_moved_it(ledger: Ledger) -> None:
    first = Position(10, NOW, ((NOW, 10),), began=10)
    assert ledger.load_position() is None
    assert ledger.save_position(first, None)
    assert not ledger.save_position(Position(11, NOW), None)
    second = Position(20, NOW, ((NOW, 10), (NOW + 60, 20)), 10, seen=7, read_at=NOW + 61)
    assert ledger.save_position(second, first)
    assert not ledger.save_position(Position(30, NOW), first)
    assert ledger.load_position() == second


def test_an_answer_that_got_lost_is_not_a_second_poller(aws: Any, name: str) -> None:
    """The write went through, the answer did not come back, and the library sent it again."""
    client = aws("dynamodb")
    real.make_tables(aws("sqs"), client, aws("s3"), name)
    ledger, other = real.DynamoLedger(client, name), real.DynamoLedger(client, name)
    first, second = Position(10, NOW, began=10), Position(20, NOW, began=10)
    put = client.put_item

    def twice(**what: Any) -> Any:
        put(**what)
        return put(**what)

    client.put_item = twice
    assert ledger.save_position(first, None)
    assert ledger.save_position(second, first)
    client.put_item = put
    assert not other.save_position(second, first)  # the same place, but somebody else's


def test_what_we_act_on_is_never_an_old_copy(aws: Any, name: str) -> None:
    """DynamoDB may answer with a copy that is a second old, unless it is told not to. The stand-in
    never does that, so no other test here would notice. Only the index cannot be asked for it."""
    client = aws("dynamodb")
    real.make_tables(aws("sqs"), client, aws("s3"), name)
    ledger, asked = real.DynamoLedger(client, name), []

    def remember(params: dict[str, Any], model: Any, **_: Any) -> None:
        asked.append((model.name, params.get("RequestItems", {}).get(name, params)))

    client.meta.events.register("provide-client-params.dynamodb", remember)
    ledger.announce(up(), NOW)
    ledger.start(up(), "w", NOW)
    ledger.states([("left-pad", 5)])
    ledger.history("left-pad")
    ledger.oldest(State.OPEN, 5)
    list(ledger.everything())
    ledger.load_position()
    reads = [
        (what, how) for what, how in asked if what in ("GetItem", "BatchGetItem", "Query", "Scan")
    ]
    assert len(reads) == 7
    assert [what for what, how in reads if not how.get("ConsistentRead")] == ["Query"]
    assert [how["IndexName"] for _, how in reads if "IndexName" in how] == [ledger.INDEX]


def test_dynamodb_may_answer_only_part_of_the_question(aws: Any, name: str) -> None:
    client = aws("dynamodb")
    real.make_tables(aws("sqs"), client, aws("s3"), name)
    ledger, whole, calls = real.DynamoLedger(client, name), client.batch_get_item, []
    many = [up(f"p{n}", 1) for n in range(1, 31)]
    for u in many:
        ledger.announce(u, NOW)

    def seven_at_most(RequestItems: Any) -> Any:
        ask = RequestItems[name]
        calls.append(len(ask["Keys"]))
        got = whole(RequestItems={name: ask | {"Keys": ask["Keys"][:7]}})
        rest = ask["Keys"][7:]
        return got | {"UnprocessedKeys": {name: ask | {"Keys": rest}} if rest else {}}

    client.batch_get_item = seven_at_most
    assert ledger.known(many) == {(u.package, 1) for u in many}
    assert calls == [30, 23, 16, 9, 2]


def test_two_workers_start_at_the_same_moment(ledger: Ledger) -> None:
    """Both may go ahead: the record store decides. But the line must not fall apart."""
    ledger.announce(up(), NOW)
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda n: ledger.start(up(), f"w{n}", NOW), range(8)))
        ends = list(
            pool.map(lambda n: ledger.settle(up(), State.RECORDED, NOW + n, got_rev=5), range(8))
        )
    assert ends.count(True) == 1


# The queue


class Clockwork:
    """Moves both clocks: jumps for the in-memory queue, really waits for SQS."""

    def __init__(self, jump: JumpClock | None) -> None:
        self.jump = jump

    def wait(self, seconds: float) -> None:
        if self.jump:
            self.jump.sleep(seconds)
        else:
            time.sleep(seconds + 0.1)


@pytest.fixture(params=["memory", "disk", "sqs"])
def queue_and_time(request: pytest.FixtureRequest, tmp_path: Path) -> tuple[Queue, Clockwork]:
    if request.param == "memory":
        clock = JumpClock()
        return MemoryQueue(clock, hold=2), Clockwork(clock)
    if request.param == "disk":
        return DiskQueue(tmp_path, hold=2), Clockwork(None)
    aws, name = request.getfixturevalue("aws"), request.getfixturevalue("name")
    url = real.make_tables(aws("sqs"), aws("dynamodb"), aws("s3"), name)
    return real.SqsQueue(aws("sqs"), url, hold=2, listen=0), Clockwork(None)


def test_a_message_waits_before_it_is_handed_out(queue_and_time: tuple[Queue, Clockwork]) -> None:
    queue, clock = queue_and_time
    queue.put([up()], 1)
    assert queue.take(10) == []
    assert (queue.counts().ready, queue.counts().held) == (0, 1)
    clock.wait(1)
    [job] = queue.take(10)
    assert job.update == up()
    queue.done(job)
    clock.wait(2)
    assert queue.take(10) == []


def test_a_message_comes_back_if_nobody_finishes_it(
    queue_and_time: tuple[Queue, Clockwork],
) -> None:
    queue, clock = queue_and_time
    queue.put([up()], 0)
    assert len(queue.take(10)) == 1
    assert queue.take(10) == []
    clock.wait(2)
    assert len(queue.take(10)) == 1


def test_putting_one_back_does_not_hold_up_the_others(
    queue_and_time: tuple[Queue, Clockwork],
) -> None:
    queue, clock = queue_and_time
    queue.put([up("a"), up("b")], 0)
    jobs = {j.update.package: j for j in queue.take(10)}
    queue.later(jobs["a"], 1)
    queue.done(jobs["b"])
    assert queue.take(10) == []
    clock.wait(1)
    assert [j.update.package for j in queue.take(10)] == ["a"]


def test_more_than_ten_at_once(queue_and_time: tuple[Queue, Clockwork]) -> None:
    queue, _ = queue_and_time
    queue.put([up(f"p{n}") for n in range(37)], 0)
    got: set[str] = set()
    while jobs := queue.take(10):
        got |= {j.update.package for j in jobs}
    assert len(got) == 37


def test_sqs_refusing_part_of_a_batch(aws: Any, name: str, monkeypatch: Any) -> None:
    """The call answers 200 even when single messages in it were refused."""
    client = aws("sqs")
    queue = real.SqsQueue(client, client.create_queue(QueueName=name)["QueueUrl"], listen=0)
    send, calls = client.send_message_batch, []

    def picky(QueueUrl: str, Entries: list[Any]) -> Any:
        calls.append(len(Entries))
        if len(calls) > refusals:
            return send(QueueUrl=QueueUrl, Entries=Entries)
        good = send(QueueUrl=QueueUrl, Entries=Entries[1:]) if Entries[1:] else {}
        return {**good, "Failed": [{"Id": Entries[0]["Id"], "Code": "busy", "SenderFault": False}]}

    monkeypatch.setattr(client, "send_message_batch", picky)
    monkeypatch.setattr(real.time, "sleep", lambda _: None)
    refusals = 1
    queue.put([up(f"p{n}") for n in range(10)], 0)
    assert calls == [10, 1]
    assert len(queue.take(10)) == 10
    refusals = 99
    with pytest.raises(NotQueued) as raised:
        queue.put([up("left-out"), up("fine"), up("fine-too")], 0)
    assert raised.value.left == [up("left-out")]


def test_a_receipt_ends_when_somebody_else_gets_the_message(tmp_path: Path) -> None:
    """A worker that froze and wakes up late must not touch what is now someone else's."""
    queue = DiskQueue(tmp_path, hold=0.05)
    queue.put([up()], 0)
    [old] = queue.take(1)
    time.sleep(0.1)
    queue.hold = 60
    [new] = queue.take(1)
    queue.later(old, 0)
    queue.done(old)
    assert (queue.take(1), queue.counts().held) == ([], 1)
    queue.done(new)
    assert queue.counts().held == 0


def test_a_new_folder_opened_by_many_at_the_same_moment(tmp_path: Path) -> None:
    """All programs start at once, and none of the files is there yet."""
    for n in range(10):
        with ThreadPoolExecutor(8) as pool:
            ledgers = list(pool.map(DiskLedger, [tmp_path / str(n)] * 8))
        assert ledgers[0].announce(up(), NOW)
        assert ledgers[7].find("left-pad", 5) is not None


def test_the_folder_can_be_shared_and_opened_again(tmp_path: Path) -> None:
    one, two = DiskQueue(tmp_path), DiskQueue(tmp_path)
    one.put([up(f"p{n}") for n in range(200)], 0)
    with ThreadPoolExecutor(8) as pool:
        got = [
            j for jobs in pool.map(lambda n: (one, two)[n % 2].take(10), range(40)) for j in jobs
        ]
    assert sorted(j.update.package for j in got) == sorted(f"p{n}" for n in range(200))
    for job in got[:150]:
        two.done(job)
    assert DiskQueue(tmp_path).counts().held == 50


# The records


@pytest.fixture(params=["memory", "mongodb"])
def records(request: pytest.FixtureRequest) -> Iterator[Records]:
    if request.param == "memory":
        yield MemoryRecords()
        return
    name = request.getfixturevalue("name")
    store = MongoRecords(request.getfixturevalue("mongo_uri"), name)
    yield store
    store.client.drop_database(name)
    store.client.close()


def rec(rev: int, owners: list[str] | None = None) -> Record:
    return {**taken_down("left-pad", rev, 1), "owners": owners or []}


def test_a_record_is_written_only_over_the_one_we_read(records: Records) -> None:
    assert records.load("left-pad") is None
    assert records.save(rec(5), None)
    assert not records.save(rec(6), None)
    assert records.save(rec(6), 5)
    assert not records.save(rec(7), 5)
    assert records.load("left-pad") == rec(6)
    assert records.revisions(["left-pad", "nobody"]) == {"left-pad": 6}


def test_the_latest_changes(records: Records) -> None:
    if isinstance(records, MongoRecords):
        records.make_indexes()
    for n, at in enumerate([5, 0, 9, 7]):
        records.save({**taken_down(f"p{n}", 1, 1), "changed_at": at}, None)
    assert [r["_id"] for r in records.latest_changes(2)] == ["p2", "p3"]
    assert len(records.latest_changes(10)) == 3


def test_twenty_writers_and_fifty_updates(records: Records) -> None:
    """Everyone keeps adding their mark to the same record. No mark may go missing."""
    records.save(rec(1), None)

    def add(n: int) -> None:
        while True:
            held = records.load("left-pad")
            assert held is not None
            if records.save(rec(held["rev"] + 1, [*held["owners"], str(n)]), held["rev"]):
                return

    with ThreadPoolExecutor(20) as pool:
        list(pool.map(add, range(50)))
    end = records.load("left-pad")
    assert end is not None
    assert end["rev"] == 51
    assert sorted(map(int, end["owners"])) == list(range(50))


# The raw store


@pytest.fixture(params=["memory", "disk", "s3"])
def raw(request: pytest.FixtureRequest, tmp_path: Path) -> Raw:
    if request.param == "memory":
        return MemoryRaw()
    if request.param == "disk":
        return DiskRaw(tmp_path)
    aws, name = request.getfixturevalue("aws"), request.getfixturevalue("name")
    real.make_tables(aws("sqs"), aws("dynamodb"), aws("s3"), name)
    return real.S3Raw(aws("s3"), name)


def test_pages_come_back_as_they_went_in(raw: Raw) -> None:
    pages = [[up("a", 1), up("@scope/b", 2)], [up("c", 3)]]
    for page in pages:
        raw.keep_page(page)
    raw.keep_record(up("@scope/b", 2), rec(2))
    assert list(raw.pages()) == pages


def test_reading_the_same_stretch_again_keeps_both_pages(raw: Raw) -> None:
    """After a crash the page is read again. One package has moved on, so its line is not there."""
    raw.keep_page([up("a", 1), up("b", 2), up("c", 3)])
    raw.keep_page([up("a", 1), up("c", 3)])
    assert {u.package for page in raw.pages() for u in page} == {"a", "b", "c"}


def test_only_the_pages_since_a_moment(raw: Raw) -> None:
    for n in range(5):
        raw.keep_page([up(f"p{n}", 5, NOW + n * 3600)])
    kept = [u.package for page in raw.pages(NOW + 3 * 3600) for u in page]
    assert kept == ["p3", "p4"]


def of(package: str, rev: int) -> Record:
    """With something in every part of it, or nobody would notice that half of one is missing."""
    versions: list[Version] = [
        {"v": f"1.{n}.0", "at": 100 + n, "by": f"mark-{n}", "script": n == 2, "proof": n < 2}
        for n in range(3)
    ]
    change: Change = {"kind": "proof_missing", "from_rev": rev - 1, "to_rev": rev, "at": 102}
    return {
        "_id": package,
        "rev": rev,
        "modified": 102,
        "latest": "1.2.0",
        "owners": ["mark-0", "mark-2"],
        "versions": versions,
        "gone_at": None,
        "changes": [change],
        "changed_at": 102,
    }


def test_every_record_comes_back(raw: Raw) -> None:
    for package, rev in [("a", 9), ("@scope/b", 2), ("a", 10), ("a", 10)]:  # the last one twice
        raw.keep_record(up(package, rev), of(package, rev))
    assert {r["rev"]: r for r in raw.kept("a")} == {9: of("a", 9), 10: of("a", 10)}
    assert list(raw.kept("@scope/b")) == [of("@scope/b", 2)]
    assert {(r["_id"], r["rev"]) for r in raw.kept()} == {("a", 9), ("a", 10), ("@scope/b", 2)}
    assert list(raw.kept("c")) == []


def test_a_record_is_kept_again_while_somebody_reads(raw: Raw) -> None:
    for rev in (1, 2, 3):
        raw.keep_record(up("a", rev), of("a", rev))
    reader = iter(raw.kept("a"))
    first = next(reader)
    raw.keep_record(up("a", 2), of("a", 2))  # the first worker died after it had kept this one
    assert {r["rev"]: r for r in (first, *reader)} == {rev: of("a", rev) for rev in (1, 2, 3)}


def test_every_record_is_an_object_of_its_own(aws: Any, name: str) -> None:
    real.make_tables(aws("sqs"), aws("dynamodb"), aws("s3"), name)
    raw = real.S3Raw(aws("s3"), name)
    for rev in (9, 10):
        raw.keep_record(up("@scope/b", rev), of("@scope/b", rev))
    kept = aws("s3").list_objects_v2(Bucket=name, Prefix="records/")["Contents"]
    keys = [x["Key"] for x in kept]
    assert keys == [f"records/%40scope%2Fb/{n:08d}.json.gz" for n in (9, 10)]  # and in order
    body = aws("s3").get_object(Bucket=name, Key=keys[1])["Body"].read()
    assert orjson.loads(gzip.decompress(body))["rev"] == 10


def test_a_change_that_fails_half_way_leaves_nothing_behind(tmp_path: Path) -> None:
    queue = DiskQueue(tmp_path)

    def half() -> None:
        with queue._file.change() as db:
            db.execute("INSERT INTO messages (visible_at, times_out, body) VALUES (0, 0, '{}')")
            raise KeyError("something else went wrong")

    with pytest.raises(KeyError):
        half()
    assert queue.counts().ready == 0
    queue.put([up()], 0)
    assert queue.counts().ready == 1


def test_a_folder_does_not_forget_when_the_power_goes(tmp_path: Path) -> None:
    """No test can pull the plug, but one can see that SQLite was told to wait for the disk."""
    DiskRaw(tmp_path)
    for store in (DiskQueue(tmp_path), DiskLedger(tmp_path), DiskRaw(tmp_path)):
        said = [
            store._file.read(f"PRAGMA {x}") for x in ("journal_mode", "synchronous", "fullfsync")
        ]
        assert said == [[("wal",)], [(2,)], [(1,)]]
