"""Reading the feed: the order of the steps, late lines, resets, and two pollers at once."""

from collections.abc import Callable, Sequence
from typing import Any

import pytest

from feedlag.adapters.memory import (
    JumpClock,
    MemoryLedger,
    MemoryQueue,
    MemoryRaw,
)
from feedlag.poller import FeedWentBackwards, Poller, SomeoneElseIsReading, follow
from feedlag.ports import NotQueued, Position, Update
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

    world.poller().step()  # only forward: the look back would hide a page that was skipped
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


def test_two_pollers_that_start_at_the_same_moment(world: World) -> None:
    one, two = world.poller(), world.poller()
    one.step()
    with pytest.raises(SomeoneElseIsReading, match="while we were starting"):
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


def turns(world: World, poller: Poller, count: int, each: Callable[[int], None]) -> list[float]:
    """Let it run for `count` turns. Returns how long it slept after each."""
    slept: list[float] = []
    stop: list[bool] = []

    def sleep(seconds: float) -> None:
        world.clock.time += seconds
        slept.append(seconds)
        each(len(slept))
        if len(slept) == count:
            stop.append(True)

    world.clock.sleep = sleep  # type: ignore[method-assign]
    follow(poller, stop)
    return slept


def test_only_what_the_queue_refused_is_queued_again(world: World) -> None:
    class Fussy(MemoryQueue):
        fussy = True

        def put(self, updates: Sequence[Update], wait: float) -> None:
            left = [u for u in updates if self.fussy and u.package == "p3"]
            super().put([u for u in updates if u not in left], wait)
            if left:
                raise NotQueued(left)

    queue = world.queue = Fussy(world.clock)
    poller = world.poller()
    poller.run_once()
    for n in range(10):
        world.publish(f"p{n}", START + 1)
    world.clock.time = START + 15

    def after_four_turns(n: int) -> None:
        queue.fussy = n < 4

    turns(world, poller, 6, after_four_turns)
    assert world.queued() == [f"p{n}" for n in range(10)]  # each of them once
    assert len(world.ledger.lines) == 10


def test_the_clock_being_set_back_an_hour(world: World) -> None:
    poller = world.poller()
    poller.run_once()
    world.publish("slow", START - 3_500, shown_after=20)
    page = world.npm.page

    def page_and_step_back(since: int, most: int) -> Any:
        world.npm.page = page  # type: ignore[method-assign]
        world.clock.time -= 3_600
        return page(since, most)

    world.npm.page = page_and_step_back  # type: ignore[method-assign]
    slept = turns(world, poller, 40, lambda _: None)
    assert max(slept) <= poller.every
    assert {p for p, _ in world.ledger.lines} == {"slow"}


def test_our_own_ledger_being_down_is_waited_out(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    poller = world.poller()
    poller.run_once()
    world.publish("a", START + 5)
    world.clock.time = START + 15
    monkeypatch.setattr(world.ledger, "known", lambda _: 1 / 0)
    turns(world, poller, 3, lambda n: monkeypatch.undo() if n == 2 else None)
    assert {p for p, _ in world.ledger.lines} == {"a"}


def test_a_full_page_with_a_known_line_on_it_still_means_read_on(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("feedlag.poller.PAGE", 10)
    poller = world.poller()
    poller.run_once()
    known = [world.publish(f"p{n:02d}", START + 1) for n in range(35)][5]
    world.ledger.announce(known, START)
    world.clock.time = START + 15
    assert poller.run_once()


@pytest.mark.parametrize("where", CUTS)
def test_the_number_of_updates_heard_survives_a_crash(
    world: World, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    world.poller().run_once()
    for n in range(10):
        world.publish(f"p{n}", START + n)
    world.publish("slow", START + 5, shown_after=60)
    world.publish("last", START + 11)
    world.clock.time = START + 15

    def cut(*_: Any) -> Any:
        raise PowerCut

    part, method = where.split(".")
    with monkeypatch.context() as patched:
        patched.setattr(getattr(world, part), method, cut)
        with pytest.raises(PowerCut):
            world.poller().step()
    poller = world.poller()
    turns(world, poller, 60, lambda _: None)
    assert world.ledger.position is not None
    assert world.ledger.position.seen == len(world.ledger.lines) == 12


def test_a_quiet_feed_still_leaves_a_trail(world: World) -> None:
    """A check only looks at what is older than the trail, so the trail must not stand still."""
    world.poller().run_once()
    world.publish("a", START + 5)
    poller = world.poller()
    turns(world, poller, 100, lambda _: None)
    position = world.ledger.position
    assert position is not None
    assert position.trail[0][0] > START + 700
    assert (position.seen, position.read_at) == (1, position.trail[-1][0])


def test_the_two_things_a_person_has_to_look_at_end_the_program(world: World) -> None:
    """Anything else is waited out. Going on after one of these would do damage."""
    world.poller().run_once()
    world.ledger.position = Position(50_000_000, START, ((START, 50_000_000),))
    with pytest.raises(FeedWentBackwards):
        turns(world, world.poller(), 3, lambda _: None)
    world.ledger.position = Position(world.npm.head(), START, ((START, world.npm.head()),))
    ours = world.poller()

    def another_poller(_: int) -> None:
        world.publish("a", world.clock.now())
        world.clock.time += 1
        world.poller().step()

    with pytest.raises(SomeoneElseIsReading):
        turns(world, ours, 3, another_poller)


def test_looking_back_at_a_stretch_that_is_empty_by_now(world: World) -> None:
    """Every package in it has changed again and moved on. That must not become an endless loop."""
    poller = world.poller()
    poller.run_once()
    world.publish("a", START + 1)
    world.clock.time = START + 15
    poller.step()
    world.npm.lines.clear()
    assert poller.reread() == 0
