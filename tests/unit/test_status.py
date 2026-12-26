"""The page: every number on it, and what it must never say."""

import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from itertools import pairwise

import orjson
import pytest

from feedlag import status
from feedlag.adapters.memory import JumpClock, MemoryQueue
from feedlag.core.people import People
from feedlag.onebox import OneBox
from feedlag.ports import Entry, State, Update
from tests.fakes.npm import DAY, FakeNpm, document, manifest

START = 1_800_000_000.0
PEOPLE = People(b"a test key, sixteen or more")


@pytest.fixture
def box() -> OneBox:
    """One of everything: recorded with a change, set aside, waiting, and just heard."""
    clock = JumpClock(START)
    npm = FakeNpm(clock)
    npm.change(document("before", 1, {"1.0.0": (DAY, manifest())}), START - 60)
    box = OneBox(npm, clock, PEOPLE)
    old = {"1.0.0": (START - 900 * DAY, manifest("zelda"))}
    npm.change(document("quiet", 4, old, owners=("zelda",)), START + 1)
    npm.change(document("broken", 4, old), START + 2)
    npm.copies["broken"] = [(START, b"<html>")]
    new = {**old, "1.1.0": (START + 600, manifest("yorick", script=True))}
    npm.change(document("quiet", 5, new, owners=("yorick",), modified=START + 600), START + 600)
    npm.change(document("slow", 9, old), START + 620, ready_after=10 * DAY)
    npm.change(document("fresh", 1, old), START + 690)
    box.run(START + 700, finish=False)
    return box


def snapshot(box: OneBox) -> dict:  # type: ignore[type-arg]
    made = status.snapshot(box.ledger, box.queue, box.records, box.clock.now())
    return orjson.loads(orjson.dumps(made))  # type: ignore[no-any-return]


def test_the_numbers(box: OneBox) -> None:
    status.write_down(box.ledger, box.queue, box.clock.now())
    box.ledger.add_up("npm", int(START // DAY), 41)
    box.ledger.add_up("npm", int(START // DAY) - 29, 9)
    box.ledger.add_up("npm", int(START // DAY) - 30, 1_000)  # more than 30 days ago
    got = snapshot(box)
    assert (got["seen"], got["open"], got["parked"]) == (5, 2, 1)
    assert got["oldest"] == round(box.clock.now() - START - 630)
    assert got["overdue"] == 0
    assert dict(got["why"]) == {
        "brand new, not on npm's shelf yet": 1,
        "waiting before the first question": 1,
    }
    assert [(p["package"], p["why"].split(":")[0]) for p in got["set_aside"]] == [
        ("broken", "broken 4 times")
    ]
    assert got["npm_requests"] == 50
    assert got["minutes"] == [[box.clock.now(), 5, 2, got["oldest"]]]
    assert [c["package"] for c in got["changes"]] == ["quiet"]
    assert dict(got["found"]) == {
        "woke_up": 1,
        "install_script_added": 1,
        "new_publisher": 1,
        "owners_changed": 1,
    }


def test_more_than_we_look_into_are_still_counted(
    box: OneBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(status, "MOST", 1)
    got = snapshot(box)
    assert (got["open"], sum(n for _, n in got["why"])) == (2, 1)


def test_nobody_is_named(box: OneBox) -> None:
    """Not by name, and not by mark either: a mark is the same on every page it appears."""
    everything = orjson.dumps([snapshot(box), status.story(box.ledger, box.records, "quiet")])
    marks = [PEOPLE.mark(name).encode() for name in ("zelda", "yorick")]
    assert not [s for s in (b"zelda", b"yorick", b"@", *marks) if s in everything]


def test_the_story_of_a_package(box: OneBox) -> None:
    got = status.story(box.ledger, box.records, "quiet")
    assert got["record"] == {"rev": 5, "latest": "1.1.0", "versions": 2, "gone_at": None}
    assert [c["kind"] for c in got["changes"]] == [
        "woke_up",
        "install_script_added",
        "new_publisher",
        "owners_changed",
    ]
    assert [(u["rev"], [event for _, event in u["log"]]) for u in got["updates"]] == [
        (4, ["seen in the feed", "recorded at revision 4"]),
        (5, ["seen in the feed", "recorded at revision 5"]),
    ]
    assert status.story(box.ledger, box.records, "nobody") == {
        "package": "nobody",
        "record": None,
        "changes": [],
        "updates": [],
    }


def test_waiting_is_fine_and_being_forgotten_is_not() -> None:
    entry = Entry(Update("p", 5, 1, False, START), next_at=START + 20)
    assert [status.overdue(entry, START + t) for t in (0, 20, 95)] == [0, 0, 75]
    entry.start("worker-1", START + 95, hold=180)
    assert [status.overdue(entry, START + t) for t in (100, 275, 300)] == [0, 0, 25]
    assert status.why(entry) == "being worked on"


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        ("older: got 4, waiting for 5", "npm still hands out the older copy"),
        ("busy: status 503", "npm asked for a break, or did not answer"),
        ("our side failed: ConnectionError", "something on our side failed"),
        ("worker-1.2 never came back", "worker-1.2 never came back"),
        ("put back by hand", "put back by a person"),
    ],
)
def test_the_reason_in_public_words(event: str, expected: str) -> None:
    assert status.why(Entry(Update("p", 5, 1, False, START), log=[(START, event)])) == expected


class Visitor:
    def __init__(self, page: status.Page) -> None:
        self.root = f"http://127.0.0.1:{page.http.server_port}"

    def __call__(self, path: str) -> tuple[int, bytes]:
        try:
            with urllib.request.urlopen(self.root + path) as got:
                return got.status, got.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()


@pytest.fixture
def page(box: OneBox) -> Iterator[status.Page]:
    made = status.Page(box.ledger, box.queue, box.records, box.clock, ("127.0.0.1", 0))
    threading.Thread(target=made.http.serve_forever, daemon=True).start()
    yield made
    made.http.shutdown()
    made.http.server_close()


def test_what_a_visitor_can_ask_for(page: status.Page) -> None:
    ask = Visitor(page)
    assert b"<title>feedlag" in ask("/")[1]
    assert orjson.loads(ask("/status.json")[1])["seen"] == 5
    assert orjson.loads(ask("/package.json?name=quiet")[1])["record"]["rev"] == 5
    assert b"feedlag_updates_open 2.0" in ask("/metrics")[1]
    assert ask("/healthy") == (200, b"yes\n")
    for path in ("/etc/passwd", "/page/index.html", "/../config.py"):
        assert ask(path)[0] == 404
    for name in ("", "x" * 215):
        assert ask(f"/package.json?name={name}")[0] == 400


def test_a_crowd_costs_the_same_as_one(
    page: status.Page, box: OneBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = []
    oldest = box.ledger.oldest
    monkeypatch.setattr(
        box.ledger, "oldest", lambda state, most: asked.append(state) or oldest(state, most)
    )
    ask = Visitor(page)
    answers = [ask("/status.json") for _ in range(20)]
    assert len(set(answers)) == 1
    assert asked == [State.OPEN, State.PARKED]


def test_the_database_being_away_is_not_the_end_of_the_page(
    page: status.Page, box: OneBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    ask, tried = Visitor(page), []

    def away(most: int) -> None:
        tried.append(most)
        raise ConnectionError("no database")

    with monkeypatch.context() as patched:
        patched.setattr(box.records, "latest_changes", away)
        assert [ask("/status.json")[0] for _ in range(5)] == [503] * 5
        assert ask("/")[0] == 200
    assert len(tried) == 1  # asking a dead database takes half a minute, so not one by one
    monkeypatch.setattr(status, "KEEP", 0)
    assert ask("/status.json")[0] == 200


def test_one_dot_a_minute(box: OneBox, monkeypatch: pytest.MonkeyPatch) -> None:
    page = status.Page(box.ledger, box.queue, box.records, box.clock, ("127.0.0.1", 0))
    stop: list[bool] = []
    sleep = box.clock.sleep

    def sleep_and_stop(seconds: float) -> None:
        sleep(seconds)
        if len(box.ledger.reports("minute", 9)) == 3:
            stop.append(True)

    monkeypatch.setattr(box.clock, "sleep", sleep_and_stop)
    counts, failed = MemoryQueue.counts, []

    def away_once(queue: MemoryQueue) -> object:
        if not failed:
            failed.append(True)
            raise ConnectionError("the queue did not answer")
        return counts(queue)

    monkeypatch.setattr(MemoryQueue, "counts", away_once)
    status.serve(page, stop)
    dots = [m["at"] for m in reversed(box.ledger.reports("minute", 9))]
    assert [b - a for a, b in pairwise(dots)] == [60, 60]
