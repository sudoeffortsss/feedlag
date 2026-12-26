"""Silent when all is well. When one thing is broken on purpose, exactly that alarm rings."""

import re
from pathlib import Path

import pytest

from feedlag import outside
from feedlag.adapters.memory import JumpClock
from feedlag.core.people import People
from feedlag.onebox import OneBox
from feedlag.ports import Update
from tests.fakes.npm import DAY, FakeNpm, document

START, ALARMS = 1_800_000_000.0, Path(__file__).parents[2] / "infra/aws/outside.tf"
LIMITS = dict(re.findall(r"(\w+) += \{ above = (\d+)", ALARMS.read_text()))


@pytest.fixture
def box() -> OneBox:
    """An hour with an update a minute. npm is slow with one of them."""
    npm = FakeNpm(JumpClock(START))
    for n in range(60):
        npm.change(document(f"p{n}", 1 + n % 4, {}), START + 60 * n, ready_after=DAY * (n == 30))
    box = OneBox(npm, npm.clock, People(b"a test key, sixteen or more"))
    box.run(START + 3_600, finish=False)
    return box


def ringing(box: OneBox) -> set[str]:
    numbers = outside.look(box.ledger, box.raw, box.clock.now())
    return {name for name, limit in LIMITS.items() if numbers[name] > float(limit)}


def test_all_is_well(box: OneBox) -> None:
    assert ringing(box) == set()
    box.clock.time += 300  # five minutes in which nobody does a thing are not worth a mail
    assert ringing(box) == set()


def test_our_place_in_the_feed_stands_still(box: OneBox) -> None:
    box.poller.run_once = lambda: False
    box.run(START + 4_260, finish=False)  # eleven minutes, and the workers go on
    assert ringing(box) == {"MinutesFeedNotRead"}
    box.ledger.position = None  # nobody has ever read it
    assert ringing(box) == {"MinutesFeedNotRead"}


def test_an_update_is_due_and_nobody_takes_it(box: OneBox) -> None:
    while box.clock.now() < START + 4_800:
        box.clock.time += 15
        box.poller.run_once()
    assert ringing(box) == {"MinutesOverdue"}


def test_the_workers_try_and_never_finish(box: OneBox) -> None:
    for n in range(1_100):  # a wrong password for the database: each time they put it off again
        box.ledger.announce(Update(f"q{n}", 5, n, False, START + 3_500), START + 4_500)
    assert ringing(box) == {"UpdatesOpen"}


def test_a_line_is_gone_from_the_ledger(box: OneBox) -> None:
    del box.ledger.lines["p51", 4]  # nine minutes old, so it may still be on its way there
    assert ringing(box) == set()
    del box.ledger.lines["p22", 3]
    assert ringing(box) == {"LinesWithoutEntry"}
