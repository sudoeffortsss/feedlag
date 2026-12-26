"""A drill is only worth something if it notices a loss. So most of these break the evidence, or
use a worker that is known to lose updates, and expect to hear about it.
"""

from __future__ import annotations

import gzip
import queue
import random
import shutil
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import orjson
import pytest

from feedlag.adapters.memory import JumpClock, MemoryLedger
from feedlag.adapters.npm import PublicNpm
from feedlag.core.people import People
from feedlag.onebox import OneBox
from feedlag.ports import Page, Position, State, Update
from tests.fakes.npm import DAY, FakeNpm, document, manifest, unpublished

from . import breaks
from .breaks import DRILLS
from .drill import run
from .judge import Verdict, judge
from .npm_server import NpmServer
from .stage import Setup
from .traffic import MadeUp, Recorded

START = 1_800_000_000.0
real_programs = pytest.mark.skipif(shutil.which("mongod") is None, reason="needs mongod")


def test_the_server_says_what_the_script_says() -> None:
    """Asked over HTTP, with the client the pipeline uses, npm's answers come through unchanged."""
    npm = FakeNpm(JumpClock(START))
    npm.change(document("@scope/a", 7, {"1.0.0": (DAY, manifest())}), START - 5)
    npm.change(unpublished("b", 3, START), START - 4, deleted=True)
    npm.vanish("c", 9, START - 3)
    npm.change(document("d", 1, {"1.0.0": (DAY, manifest())}), START - 2, ready_after=100)
    with NpmServer(npm, speed=100) as server:
        asker = PublicNpm(server.feed, server.documents, per_second=1_000)
        assert asker.head() == npm.head()
        page, direct = asker.page(1_003, 10), npm.page(1_003, 10)
        assert page.last_seq == direct.last_seq
        assert [(u.package, u.rev, u.seq, u.deleted) for u in page.updates] == [
            (u.package, u.rev, u.seq, u.deleted) for u in direct.updates
        ]
        for package in ("@scope/a", "b", "c", "d"):
            assert asker.document(package) == npm.document(package), package
        server.busy = "60"
        reply = asker.document("b")
        assert (reply.status, reply.retry_after) == (429, "60")
        assert server.asked[-1].came <= server.asked[-1].answered


def test_the_traffic_is_the_same_every_time_and_revisions_only_go_up() -> None:
    def lines() -> list[tuple[float, str, int]]:
        npm = MadeUp(JumpClock(START), seed=3)
        npm.play(600)
        return [(t, u.package, u.rev) for t, u in npm.lines]

    last: dict[str, int] = {}
    for _, package, rev in lines():
        assert rev > last.get(package, 0)
        last[package] = rev
    assert lines() == lines()


def test_a_recording_waits_for_its_cue(tmp_path: Path) -> None:
    clock, tape = JumpClock(START), tmp_path / "tape.jsonl.gz"
    lines = [
        {"k": "start", "at": 0, "seq": 100},
        {"k": "line", "t": 5, "seq": 103, "package": "a", "rev": 4, "gone": False},
        {"k": "copy", "t": 9, "package": "a", "doc": document("a", 4, {})},
        {"k": "line", "t": 70, "seq": 106, "package": "a", "rev": 5, "gone": False},
        {"k": "copy", "t": 80, "package": "a", "doc": document("a", 5, {})},
    ]
    tape.write_bytes(gzip.compress(b"\n".join(map(orjson.dumps, lines))))
    npm = Recorded(tape, clock)
    assert (npm.head(), npm.page(100, 10).updates) == (100, [])
    assert npm.play(60) == 60
    clock.sleep(100)
    # The rest is not played, and its documents do not come out either.
    assert [(u.package, u.rev) for u in npm.page(100, 10).updates] == [("a", 4)]
    assert orjson.loads(npm.document("a").body)["_rev"].startswith("4-")


# The judge


def afternoon() -> SimpleNamespace:
    """Twenty minutes of traffic, handled by the real poller and worker with nothing broken."""
    clock = JumpClock(START)
    npm = MadeUp(clock, seed=5)
    npm.play(1_200)
    box = OneBox(npm, clock, People(b"a test key, sixteen or more"))
    box.run(START + 1_600)
    return SimpleNamespace(
        npm=npm, ledger=box.ledger, raw=box.raw, records=box.records, people=box.people
    )


def verdict(world: SimpleNamespace) -> Verdict:
    services: Any = world
    return judge(services, world.ledger.position.began)


def recorded(world: SimpleNamespace) -> str:
    """A package whose newest update was recorded, and is still on npm."""
    last = {u.package: u.rev for _, u in world.npm.lines}
    for e in world.ledger.lines.values():
        if e.state is State.RECORDED and last[e.update.package] == e.update.rev:
            return str(e.update.package)
    raise AssertionError("nothing was recorded")


def test_an_afternoon_without_trouble_has_nothing_to_report() -> None:
    found = verdict(afternoon())
    assert (found.lost, found.wrong, found.unkept) == ([], [], [])
    assert found.updates > 1_000


def drop_record(world: SimpleNamespace, package: str) -> None:
    del world.records.packages[package]


def drop_line(world: SimpleNamespace, package: str) -> None:
    rev = world.records.packages[package]["rev"]
    del world.ledger.lines[package, rev]


def never_finish(world: SimpleNamespace, package: str) -> None:
    rev = world.records.packages[package]["rev"]
    world.ledger.lines[package, rev].state = State.OPEN


@pytest.mark.parametrize("damage", [drop_record, drop_line, never_finish])
def test_one_lost_update_among_a_thousand_is_noticed(
    damage: Callable[[SimpleNamespace, str], None],
) -> None:
    world = afternoon()
    package = recorded(world)
    damage(world, package)
    found = verdict(world)
    assert [p for p, _ in found.lost] == [package]


def test_the_right_revision_with_the_wrong_content_is_noticed() -> None:
    world = afternoon()
    package = recorded(world)
    world.records.packages[package]["owners"] = ["somebody else"]
    found = verdict(world)
    assert (found.lost, found.wrong) == ([], [package])


@pytest.mark.parametrize("damage", ["gone", "half of it"])
def test_a_record_that_was_not_kept_is_noticed(damage: str) -> None:
    world = afternoon()
    package = recorded(world)
    key = (package, world.records.packages[package]["rev"])
    if damage == "gone":
        del world.raw.kept_records[key]
    else:
        world.raw.kept_records[key]["versions"].pop()
    found = verdict(world)
    assert (found.lost, found.wrong, found.unkept) == ([], [], [key])


def test_a_change_named_twice_is_noticed() -> None:
    world = afternoon()
    package = next(p for p, r in world.records.packages.items() if r["changes"])
    changes = world.records.packages[package]["changes"]
    changes.append(changes[-1])
    assert verdict(world).wrong == [package]


# The full disk has a check of its own: did the poller move on without having kept what it read?


@pytest.mark.parametrize("keeps", [True, False])
def test_a_poller_that_leaves_an_update_behind_is_noticed(
    keeps: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger, pages = MemoryLedger(), queue.SimpleQueue[tuple[int, Page]]()
    ledger.position = Position(1_000, START)
    (tmp_path / "full").touch()

    def meanwhile(_: Path) -> None:
        update = Update("a", 1, 1_003, False, START)
        pages.put((1_000, Page([update], 1_005)))
        if keeps:
            ledger.announce(update, START)
        ledger.position = Position(1_005, START)

    monkeypatch.setattr(breaks, "fill_up", meanwhile)
    stage: Any = SimpleNamespace(
        ledger=ledger,
        npm=SimpleNamespace(pages=pages),
        home=tmp_path,
        setup=Setup(),
        someone_busy=lambda _: None,
        held=list,
    )
    hit = breaks.fill_disk(stage, random.Random(1), 0.1)
    assert hit.note == ("" if keeps else "the poller went past 1 updates it had not kept")


# Whole drills, with real processes and real signals, twenty times as fast


@real_programs
def test_killed_workers_lose_nothing(tmp_path: Path) -> None:
    result = run(DRILLS["kill-worker"], tmp_path, Setup(speed=20), times=2)
    assert (result.lost, result.wrong, result.unkept) == (0, 0, 0)
    assert result.caught >= 2
    assert result.recovered_in is not None
    assert 100 < result.recovered_in < 400  # the queue gives an update back after 180 seconds


@real_programs
def test_a_careless_worker_is_caught(tmp_path: Path) -> None:
    """The same drill, but the message is taken off the queue before the work is done."""
    result = run(DRILLS["kill-worker"], tmp_path, Setup(speed=20, bad="careless"), times=2)
    assert result.lost >= 2
    assert result.recovered_in is None


@real_programs
def test_a_hasty_worker_is_caught(tmp_path: Path) -> None:
    """It loses no update. But it dies before it has kept what it called done."""
    result = run(DRILLS["kill-worker"], tmp_path, Setup(speed=20, bad="hasty"), times=3)
    assert (result.lost, result.wrong) == (0, 0)
    assert result.unkept >= 1
