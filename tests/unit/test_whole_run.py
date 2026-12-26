"""Random traffic through the whole pipeline, and both books at the end."""

import random
from dataclasses import replace
from itertools import pairwise

import orjson
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from feedlag import books
from feedlag.adapters.memory import JumpClock
from feedlag.core.people import People
from feedlag.onebox import OneBox
from feedlag.ports import Position, State
from tests.fakes.npm import DAY, FakeNpm, document, manifest, unpublished

START = 1_800_000_000.0
PEOPLE = People(b"a test key, sixteen or more")


def busy_afternoon(
    clock: JumpClock, seed: int, *, packages: int = 40, events: int = 150, on_time: bool = False
) -> FakeNpm:
    """Packages that publish, change owners and vanish, with npm's documents running late."""
    rng, npm = random.Random(seed), FakeNpm(clock)
    npm.change(document("first", 1, {"1.0.0": (DAY, manifest())}), START - 60)
    moments = sorted((rng.uniform(1, 3600), rng.randrange(packages)) for _ in range(events))
    now: dict[str, tuple[int, dict, tuple[str, ...]]] = {}  # type: ignore[type-arg]
    for t, n in moments:
        name, at = f"pkg-{n}", START + t
        is_new = name not in now
        rev, versions, owners = now.get(name, (0, {}, ("ann",)))
        dice = rng.random()
        if dice < 0.06 and not is_new:
            if rng.random() < 0.5:
                npm.vanish(name, rev + 1, at)
            else:
                npm.change(unpublished(name, rev + 1, at), at, deleted=rng.random() < 0.5)
            now[name] = (rev + 1, {}, owners)
            continue
        if dice < 0.2:
            owners = tuple(rng.sample(["ann", "bob", "cat", "dan"], rng.randint(1, 3)))
        else:
            made = manifest(rng.choice(["ann", "bob", "cat"]), script=rng.random() < 0.2)
            versions = {**versions, f"1.{rev}.0": (at, made)}
        if dice > 0.95 and len(versions) > 1:
            versions = dict(list(versions.items())[1:])  # the first version gets pulled
        delay = rng.uniform(40, 400) if is_new else rng.choice([0, 0, 0, 0, rng.uniform(1, 40)])
        doc = document(name, rev + 1, versions, owners=owners, modified=at)
        shown_after = rng.choice([0] * 9 + [rng.uniform(1, 30)])
        if on_time:
            delay = shown_after = 0
        npm.change(doc, at, ready_after=delay, shown_after=shown_after)
        now[name] = (rev + 1, versions, owners)
    return npm


def run(seed: int) -> tuple[OneBox, FakeNpm]:
    clock = JumpClock(START)
    npm = busy_afternoon(clock, seed)
    box = OneBox(npm, clock, PEOPLE)
    box.run(START + 3600 + 330)
    return box, npm


@pytest.mark.parametrize("seed", range(25))
def test_both_books_balance(seed: int) -> None:
    box, npm = run(seed)
    report = books.first_book(box.ledger, box.raw)
    assert report.still_open == 0
    assert report.balanced, report
    position = box.ledger.position
    assert position is not None
    books.second_book(report, npm, box.ledger, box.records, 1_003, position.seq)
    assert report.lost == 0, report
    assert report.checked_with_npm > 20
    kept = {(package, rev) for package, rev in box.raw.kept_records}
    assert {(p, r["rev"]) for p, r in box.records.packages.items()} <= kept


@pytest.mark.parametrize("seed", range(5))
def test_the_second_book_does_notice_a_loss(seed: int) -> None:
    """A check that cannot fail proves nothing, so break something and look."""
    box, npm = run(seed)
    assert box.ledger.position is not None
    victim = next(e.update for e in box.ledger.everything() if e.state is State.RECORDED)
    last = max(u.rev for _, u in npm.lines if u.package == victim.package)
    del box.records.packages[victim.package]
    report = books.first_book(box.ledger, box.raw)
    assert report.balanced  # our own counting sees nothing wrong
    books.second_book(report, npm, box.ledger, box.records, 1_003, box.ledger.position.seq)
    assert report.behind_npm == [(victim.package, last, 0)]


@pytest.mark.parametrize("seed", range(10))
def test_every_change_joins_up_with_the_one_before(seed: int) -> None:
    """Each change says which revisions it was found between. The pairs must form a chain."""
    box, _ = run(seed)
    for record in box.records.packages.values():
        steps = sorted({(c["from_rev"], c["to_rev"]) for c in record["changes"]})
        assert all(a < b for a, b in steps)
        assert all(first[1] <= second[0] for first, second in pairwise(steps))


@settings(max_examples=60, deadline=None)
@given(seed=st.integers(0, 10_000), order=st.randoms(use_true_random=False))
def test_shuffled_and_three_times_over_ends_the_same(seed: int, order: random.Random) -> None:
    """Every message three times, in any order, in two rounds. The records must come out equal."""
    npm = busy_afternoon(JumpClock(START), seed, packages=12, events=50, on_time=True)
    lines = [(t, replace(u, seen_at=round(t, 3))) for t, u in npm.lines]
    results = []
    for shuffled in (False, True):
        box = OneBox(npm, JumpClock(START), PEOPLE)
        box.ledger.position = Position(1_000, START)
        for moment in (START + 1800, START + 3600):
            box.npm = replace(npm, clock=JumpClock(moment))  # npm stands still during a round
            due = [u for t, u in lines if t <= moment]
            if shuffled:
                due = due * 3
                order.shuffle(due)
            box.queue.put(due, 0)
            box.run(0)
        results.append(orjson.dumps(box.records.packages, option=orjson.OPT_SORT_KEYS))
    assert results[0] == results[1]
