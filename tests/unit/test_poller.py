"""Reading the feed: the order of the steps, late lines, resets, and two pollers at once."""

from collections.abc import Callable
from typing import Any

import pytest

from feedlag.adapters.memory import (
    JumpClock,
    MemoryLedger,
    MemoryQueue,
    MemoryRaw,
)
from feedlag.poller import FeedWentBackwards, Poller, SomeoneElseIsReading, follow
from feedlag.ports import Position, Update
from tests.fakes.npm import DAY, FakeNpm, document, manifest

START = 1_800_000_000.0


class PowerCut(BaseException):
    """Not an Exception, so nothing in the program can catch it by accident."""


class World:
    """Everything that survives a crash, plus a way to crash in between."""

    def __init__(self) -> None:
        self.clock = JumpClock(START)
        self.npm = FakeNpm(self.clock)
        self.ledger, self.raw = MemoryLedger(), MemoryRaw()
        self.queue = MemoryQueue(self.clock)
        self.publish("first", START - 60)

    def publish(self, name: str, at: float, rev: int = 1, **more: Any) -> Update:
        return self.npm.change(document(name, rev, {"1.0.0": (DAY, manifest())}), at, **more)

    def poller(self) -> Poller:
        return Poller(self.npm, self.queue, self.ledger, self.raw, self.clock)

    def queued(self) -> list[str]:
        self.clock.time += 401  # these packages are new, so they wait longer
        return sorted(job.update.package for job in self.queue.take(1_000))


@pytest.fixture
def world() -> World:
    return World()


def test_the_first_start_begins_at_the_end_of_the_feed(world: World) -> None:
    poller = world.poller()
    poller.run_once()
    assert world.queued() == []  # what came before is not ours
    assert world.ledger.position is not None
    assert world.ledger.position.watching_since == START


def test_new_lines_are_kept_queued_and_written_down(world: World) -> None:
    poller = world.poller()
    poller.run_once()
    world.publish("a", START + 5)
    world.publish("b", START + 6)
    world.clock.time = START + 15
    poller.run_once()
    assert [u.package for page in world.raw.pages() for u in page] == ["a", "b"]
    assert {p for p, _ in world.ledger.lines} == {"a", "b"}
    assert world.queued() == ["a", "b"]


CUTS = ["raw.keep_page", "queue.put", "ledger.announce", "ledger.save_position"]


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("where", CUTS)
def test_the_power_can_go_at_any_step(
    world: World, monkeypatch: pytest.MonkeyPatch, where: str, when: str
) -> None:
    world.poller().run_once()
    for n in range(3):
        world.publish(f"p{n}", START + n)
    world.clock.time = START + 15

    part, method = where.split(".")
    target = getattr(world, part)
    real: Callable[..., Any] = getattr(target, method)

    def cut(*args: Any) -> Any:
        if when == "after":
            real(*args)
        raise PowerCut

    dying = world.poller()
    with monkeypatch.context() as patched:
        patched.setattr(target, method, cut)
        with pytest.raises(PowerCut):
            dying.step()

    world.poller().run_once()
    assert set(world.queued()) == {"p0", "p1", "p2"}  # twice is fine, missing is not
    assert {p for p, _ in world.ledger.lines} == {"p0", "p1", "p2"}


def test_a_line_that_turns_up_behind_our_place(world: World) -> None:
    poller = world.poller()
    poller.run_once()
    world.publish("slow", START + 5, shown_after=20)
    world.publish("quick", START + 6)
    world.clock.time = START + 15
    poller.run_once()
    world.clock.time = START + 30
    poller.run_once()
    assert {p for p, _ in world.ledger.lines} == {"quick"}  # reading forward never sees it
    world.clock.time = START + 300
    poller.run_once()
    assert {p for p, _ in world.ledger.lines} == {"quick", "slow"}


def test_after_a_restart_we_look_back_right_away(world: World) -> None:
    world.poller().run_once()
    world.publish("slow", START + 5, shown_after=20)
    world.publish("quick", START + 6)
    world.clock.time = START + 15
    world.poller().step()
    world.clock.time = START + 30
    world.poller().run_once()
    assert {p for p, _ in world.ledger.lines} == {"quick", "slow"}


def test_a_feed_that_went_backwards_stops_us(world: World) -> None:
    world.poller().run_once()
    world.ledger.position = Position(50_000_000, START, ((START, 50_000_000),))
    # The feed itself gives no hint: it answers 200, no lines, and our own number back.
    assert world.npm.page(50_000_000, 10).last_seq == 50_000_000
    with pytest.raises(FeedWentBackwards):
        world.poller().step()


def test_a_quiet_minute_is_not_a_reset(world: World) -> None:
    poller = world.poller()
    for _ in range(5):
        poller.run_once()
        world.clock.time += 15


def test_a_second_poller_is_noticed(world: World) -> None:
    one = world.poller()
    one.run_once()
    two = world.poller()
    world.publish("a", START + 5)
    world.clock.time = START + 15
    one.step()
    with pytest.raises(SomeoneElseIsReading):
        two.step()


def test_a_long_backlog_is_read_page_after_page(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("feedlag.poller.PAGE", 10)
    poller = world.poller()
    poller.run_once()
    for n in range(35):
        world.publish(f"p{n:02d}", START + 1)
    world.clock.time = START + 15
    assert [poller.run_once() for _ in range(4)] == [True, True, True, False]
    assert len(world.ledger.lines) == 35


def test_the_feed_being_down_is_waited_out(world: World) -> None:
    poller = world.poller()
    poller.run_once()
    world.publish("a", START + 5)
    world.npm.down_until = START + 100
    stop: list[bool] = []
    sleep = world.clock.sleep

    def sleep_and_stop(seconds: float) -> None:
        sleep(seconds)
        if world.clock.now() > START + 130:
            stop.append(True)

    world.clock.sleep = sleep_and_stop  # type: ignore[method-assign]
    follow(poller, stop)
    assert {p for p, _ in world.ledger.lines} == {"a"}
