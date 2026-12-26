"""The bookkeeping must find every loss, and must not cry wolf."""

import time
from types import SimpleNamespace
from typing import cast

import pytest

from feedlag import books, programs
from feedlag.adapters.memory import JumpClock
from feedlag.adapters.npm import Pace
from feedlag.config import Services
from feedlag.core.people import People
from feedlag.onebox import OneBox
from feedlag.poller import Poller
from feedlag.ports import State
from tests.fakes.npm import DAY, FakeNpm, document, manifest

START = 1_800_000_000.0


class PowerCut(BaseException):
    """Not an Exception, so nothing in the program can catch it by accident."""


@pytest.fixture
def npm() -> FakeNpm:
    fake = FakeNpm(JumpClock(START))
    publish(fake, "old-news", 1, START - 100)
    return fake


@pytest.fixture
def box(npm: FakeNpm) -> OneBox:
    assert isinstance(npm.clock, JumpClock)
    made = OneBox(npm, npm.clock, People(b"a test key, sixteen or more"))
    made.poller.run_once()
    return made


def publish(npm: FakeNpm, name: str, rev: int, at: float, **more: float) -> None:
    npm.change(document(name, rev, {"1.0.0": (DAY, manifest())}, modified=at), at, **more)


def both(box: OneBox) -> books.Report:
    """Both books over everything, as a drill does it once all is quiet."""
    position = box.ledger.load_position()
    assert position is not None
    report = books.first_book(box.ledger, box.raw)
    return books.second_book(report, box.npm, box.ledger, box.records, position.began, position.seq)


def live(box: OneBox, hours: float = 24) -> books.Report:
    """Both books while everything is running."""
    return books.compare(
        box.npm, box.ledger, box.records, box.raw, now=box.clock.now(), hours=hours
    )


def test_nothing_lost(box: OneBox, npm: FakeNpm) -> None:
    publish(npm, "a", 5, START + 1)
    box.run(START + 60)
    report = both(box)
    assert (report.seen, report.recorded, report.checked_with_npm, report.lost) == (1, 1, 1, 0)
    assert report.balanced


def test_one_that_never_got_a_line(box: OneBox, npm: FakeNpm) -> None:
    publish(npm, "a", 5, START + 1)
    box.run(START + 60)
    del box.ledger.lines["a", 5]
    report = both(box)
    assert (report.without_entry, report.balanced, report.lost) == ([("a", 5)], False, 1)


def test_missing_from_both_books_is_still_one_update(box: OneBox, npm: FakeNpm) -> None:
    publish(npm, "a", 5, START + 1)
    box.run(START + 60)
    del box.ledger.lines["a", 5], box.records.packages["a"]
    report = both(box)
    assert (report.without_entry, report.behind_npm) == ([("a", 5)], [("a", 5, 0)])
    assert report.lost == 1


def test_a_line_that_a_newer_one_replaced_while_we_were_down(
    box: OneBox, npm: FakeNpm, monkeypatch: pytest.MonkeyPatch
) -> None:
    publish(npm, "a", 5, START + 1)
    publish(npm, "b", 5, START + 2)
    box.clock.time = START + 15

    def cut(*_: object) -> None:
        raise PowerCut

    with monkeypatch.context() as patched:
        patched.setattr(box.queue, "put", cut)
        with pytest.raises(PowerCut):
            box.poller.run_once()  # the raw page is kept, and then the machine dies
    publish(npm, "a", 6, START + 16)
    box.clock.time = START + 20
    box.poller = Poller(npm, box.queue, box.ledger, box.raw, box.clock)
    box.run(START + 60)
    report = both(box)
    assert (report.seen, report.recorded, report.replaced, report.lost) == (3, 2, 1, 0)
    assert report.balanced


def test_a_package_that_was_parked_once_is_still_checked(box: OneBox, npm: FakeNpm) -> None:
    publish(npm, "a", 5, START + 1)
    npm.copies["a"] = [(START, b"not json")]
    box.run(START + 30)
    assert both(box).not_finished == 1  # parked, and nothing newer: we know about that one
    npm.copies["a"] = []
    publish(npm, "a", 9, box.clock.now() + 1)
    box.run(box.clock.now() + 60)
    assert both(box).lost == 0
    del box.records.packages["a"]
    assert both(box).behind_npm == [("a", 9, 0)]


def test_an_update_that_is_still_waiting_is_not_lost(box: OneBox, npm: FakeNpm) -> None:
    publish(npm, "a", 5, START + 1)
    box.clock.time = START + 15
    box.poller.run_once()
    report = both(box)
    assert (report.still_open, report.not_finished, report.lost) == (1, 1, 0)


def test_the_live_check_leaves_out_what_the_look_back_may_still_find(
    box: OneBox, npm: FakeNpm
) -> None:
    for n in range(40):
        publish(npm, f"p{n}", 5, START + 1 + 60 * n)
    publish(npm, "z-slow", 5, START + 2_100, shown_after=20)
    publish(npm, "z-quick", 5, START + 2_101)
    box.run(START + 2_130)
    assert box.ledger.find("z-slow", 5) is None  # npm has it, and we passed that place already
    assert both(box).lost == 1
    report = live(box)
    assert report.lost == 0
    assert 20 < report.checked_with_npm < 40


def test_the_live_check_only_goes_back_as_far_as_it_was_told(box: OneBox, npm: FakeNpm) -> None:
    publish(npm, "early", 5, START + 1)
    for n in range(120):
        publish(npm, f"p{n}", 5, START + 100 + 60 * n)
    box.run(START + 7_300)
    del box.records.packages["early"], box.records.packages["p100"]
    assert {p for p, _, _ in live(box, hours=24).behind_npm} == {"early", "p100"}
    assert {p for p, _, _ in live(box, hours=1).behind_npm} == {"p100"}
    assert live(box, hours=1).seen < 60


def test_a_line_the_poller_never_saw_is_found_by_the_second_book(box: OneBox, npm: FakeNpm) -> None:
    """The first book cannot know about it. Only npm can tell."""
    publish(npm, "a", 5, START + 1)
    publish(npm, "never-seen", 5, START + 2, shown_after=5_000)
    for n in range(100):
        publish(npm, f"p{n}", 5, START + 100 + 60 * n)
    box.run(START + 6_200)
    assert box.ledger.find("never-seen", 5) is None
    assert live(box).behind_npm == [("never-seen", 5, 0)]


def test_what_was_never_heard_is_taken_in_by_the_check(box: OneBox, npm: FakeNpm) -> None:
    publish(npm, "a", 5, START + 1)
    publish(npm, "never-seen", 5, START + 2, shown_after=5_000)
    for n in range(100):
        publish(npm, f"p{n}", 5, START + 100 + 60 * n)
    box.run(START + 6_200)
    del box.records.packages[
        "a"
    ]  # heard, finished, and gone from the database: a person has to look
    services = SimpleNamespace(**vars(box), public_npm=SimpleNamespace(pace=Pace(1)))
    first = programs.check(cast("Services", services), hours=24)
    assert (first.lost, [u.package for u in first.never_heard]) == (2, ["never-seen"])
    box.run(0)
    assert box.records.packages["never-seen"]["rev"] == 5
    assert "never-seen" in {u.package for page in box.raw.pages() for u in page}
    second = programs.check(cast("Services", services), hours=24)
    assert (second.lost, second.never_heard) == (1, [])
    assert box.ledger.reports("books", 1)[0]["behind_npm"] == [("a", 5, 0)]


def test_requests_are_added_up_once(box: OneBox, monkeypatch: pytest.MonkeyPatch) -> None:
    """While the program runs, and what is left at the end. npm has a limit for the total."""
    monkeypatch.setattr(programs, "COUNT_EVERY", 0.01)
    pace, today = Pace(1_000), int(START // DAY)
    services = SimpleNamespace(**vars(box), public_npm=SimpleNamespace(pace=pace))
    with programs.counting(cast("Services", services)):
        for _ in range(30):
            pace.wait()
        while not box.ledger.totals["npm", today]:
            time.sleep(0.01)
        pace.wait()
    assert box.ledger.added_up("npm", 0) == {today: 31}


def test_a_feed_that_has_nothing_to_show_does_not_hold_up_the_check(
    box: OneBox, npm: FakeNpm
) -> None:
    publish(npm, "a", 5, START + 1)
    box.run(START + 60)
    npm.lines.clear()
    assert both(box).checked_with_npm == 0


def test_the_summary_is_small_and_plain(box: OneBox, npm: FakeNpm) -> None:
    for n in range(50):
        publish(npm, f"p{n}", 5, START + 1)
    box.run(START + 60)
    box.records.packages.clear()
    summary = both(box).summary()
    assert (summary["seen"], summary["recorded"], summary["lost"]) == (50, 50, 50)
    assert len(summary["behind_npm"]) == books.EXAMPLES


def test_before_the_first_start_there_is_nothing_to_compare() -> None:
    clock = JumpClock(START)
    empty = OneBox(FakeNpm(clock), clock, People(b"a test key, sixteen or more"))
    assert live(empty).seen == 0
    assert State.OPEN not in {e.state for e in empty.ledger.everything()}
