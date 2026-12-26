"""The plain functions: revisions, version order, people's marks, records, answers, waits."""

import orjson
import pytest
from hypothesis import given
from hypothesis import strategies as st

from feedlag.core import answers, record, revision, semver, waits
from feedlag.core.answers import Answer, Kind
from feedlag.core.people import People
from tests.fakes.npm import DAY, document, manifest, unpublished

PEOPLE = People(b"a test key, sixteen or more")


def test_revision_number_is_the_part_before_the_dash() -> None:
    assert revision.number("195-9f3c0a") == 195


@pytest.mark.parametrize("bad", ["", "195", "-9f", "x-9f", "1.5-9f", "٣-9f"])
def test_revision_rejects_anything_else(bad: str) -> None:
    with pytest.raises(ValueError, match="not a revision"):
        revision.number(bad)


# The example order printed in section 11 of the semver rules, plus releases around it.
IN_ORDER = [
    "0.9.9", "1.0.0-alpha", "1.0.0-alpha.1", "1.0.0-alpha.beta", "1.0.0-beta", "1.0.0-beta.2",
    "1.0.0-beta.11", "1.0.0-rc.1", "1.0.0", "1.0.1", "1.0.10", "1.2.0", "2.0.0-0", "2.0.0",
]  # fmt: skip


@given(st.permutations(IN_ORDER))
def test_version_order(shuffled: list[str]) -> None:
    assert sorted(shuffled, key=lambda v: semver.key(v) or ()) == IN_ORDER


def test_build_labels_do_not_change_the_order() -> None:
    assert semver.key("1.0.0+linux") == semver.key("1.0.0+mac")


@pytest.mark.parametrize("bad", ["", "1", "1.2", "latest", "1.2.3.4", "1.2.x"])
def test_not_a_version(bad: str) -> None:
    assert semver.key(bad) is None
    assert semver.previous(bad, IN_ORDER) is None


@pytest.mark.parametrize(
    ("version", "others", "expected"),
    [
        # A 1.x fix that came out after 2.0.0 is compared with 1.x.
        ("1.4.3", ["1.4.2", "2.0.0", "2.0.1"], "1.4.2"),
        # A release skips its own betas.
        ("2.0.0", ["1.9.0", "2.0.0-beta.1"], "1.9.0"),
        ("2.0.0", ["2.0.0-beta.1", "2.0.0-beta.2"], "2.0.0-beta.2"),
        ("2.0.0-beta.2", ["1.9.0", "2.0.0-beta.1"], "2.0.0-beta.1"),
        ("1.0.0", ["1.0.0", "not-a-version"], None),
        ("0.0.1", ["3.0.0", "2.0.0", "not-a-version"], "2.0.0"),  # lower than all of them
    ],
)
def test_the_version_before(version: str, others: list[str], expected: str | None) -> None:
    assert semver.previous(version, others) == expected


def test_a_mark_is_stable_and_needs_the_key() -> None:
    assert PEOPLE.mark("Ann") == PEOPLE.mark(" ann ")
    assert PEOPLE.mark("ann") != PEOPLE.mark("bob")
    assert PEOPLE.mark("ann") != People(b"another key, also long enough").mark("ann")
    with pytest.raises(ValueError, match="16 bytes"):
        People(b"short")


def test_no_name_or_address_survives_in_a_record() -> None:
    doc = document(
        "left-pad",
        7,
        {"1.0.0": (1 * DAY, manifest("zelda-smith")), "1.0.1": (2 * DAY, manifest("yorick"))},
        owners=("zelda-smith", "yorick"),
    )
    kept = orjson.dumps(record.build(doc, PEOPLE)).decode()
    assert not [s for s in ("zelda", "smith", "yorick", "@example.com") if s in kept]


def test_the_same_document_gives_the_same_record_whatever_its_order() -> None:
    a = {"1.0.0": (DAY, manifest()), "1.1.0": (2 * DAY, manifest("bob", script=True, proof=True))}
    b = dict(reversed(a.items()))
    left = record.build(document("p", 3, a, owners=("ann", "bob")), PEOPLE)
    right = record.build(document("p", 3, b, owners=("bob", "ann")), PEOPLE)
    left["latest"] = right["latest"] = ""  # the helper points "latest" at the last key
    assert orjson.dumps(left) == orjson.dumps(right)
    assert [(x["v"], x["script"], x["proof"]) for x in left["versions"]] == [
        ("1.0.0", False, False),
        ("1.1.0", True, True),
    ]


@pytest.mark.parametrize(
    ("made", "expected"),
    [
        ({"scripts": {"test": "x"}}, False),
        ({"scripts": {"install": "x"}}, True),
        ({"scripts": {"preinstall": ""}}, False),
        ({"hasInstallScript": True}, True),
        ({"gypfile": True}, True),
        ({"scripts": "not a mapping"}, False),
    ],
)
def test_what_counts_as_running_on_install(made: dict, expected: bool) -> None:  # type: ignore[type-arg]
    kept = record.build(document("p", 1, {"1.0.0": (DAY, made)}), PEOPLE)
    assert kept["versions"][0]["script"] is expected


@pytest.mark.parametrize("stamp", [None, 5, "", "yesterday", "2026-13-01T00:00:00Z"])
def test_a_time_we_cannot_read_is_zero(stamp: object) -> None:
    assert record.seconds(stamp) == 0
    assert record.seconds("2026-12-25T20:33:16.823Z") == 1_798_230_796


def test_documents_from_the_early_days() -> None:
    """Whatever is missing or has an odd shape is left empty. The rest still counts."""
    odd = {"_id": "p", "_rev": "7-a", "versions": {"0.1.0": {}, "0.2.0": "?"}, "time": "long ago"}
    kept = record.build(odd, PEOPLE)
    assert (kept["_id"], kept["rev"], kept["latest"], kept["owners"]) == ("p", 7, "", [])
    assert (kept["modified"], kept["changed_at"], kept["gone_at"]) == (0, 0, None)
    assert kept["versions"] == [{"v": "0.1.0", "at": 0, "by": "", "script": False, "proof": False}]


def test_published_again_after_being_taken_down() -> None:
    """The document can still say when it was unpublished. With versions in it, it is there."""
    back = document("p", 9, {"2.0.0": (6 * DAY, manifest())})
    back["time"]["unpublished"] = {"time": "2026-12-25T20:33:16.823Z"}
    assert record.build(back, PEOPLE)["gone_at"] is None


def test_a_whole_package_taken_down() -> None:
    kept = record.build(unpublished("p", 9, 5 * DAY), PEOPLE)
    assert (kept["rev"], kept["gone_at"], kept["versions"]) == (9, 5 * DAY, [])


def answer_for(
    status: int, doc: object = None, *, wanted: int = 5, deleted: bool = False
) -> Answer:
    body = doc if isinstance(doc, bytes) else orjson.dumps(doc)
    return answers.read(status, body, name="p", wanted=wanted, deleted=deleted)


@pytest.mark.parametrize(
    ("status", "doc", "deleted", "expected"),
    [
        (200, document("p", 5, {"1.0.0": (DAY, manifest())}), False, Kind.READY),
        (200, document("p", 6, {"1.0.0": (DAY, manifest())}), False, Kind.READY),
        (200, document("p", 4, {"1.0.0": (DAY, manifest())}), False, Kind.OLDER),
        (404, {"error": "not_found"}, False, Kind.MISSING),
        (404, {"error": "not_found"}, True, Kind.GONE),
        (200, unpublished("p", 5, DAY), True, Kind.GONE),
        (200, unpublished("p", 5, DAY), False, Kind.GONE),
        # An old copy that says "unpublished" for a package that has since come back.
        (200, unpublished("p", 4, DAY), False, Kind.OLDER),
        (429, b"", False, Kind.BUSY),
        (503, b"<html>", False, Kind.BUSY),
        (0, b"", False, Kind.BUSY),
        (403, b"", False, Kind.BROKEN),
        (200, b'{"_id": "p", "_rev": "5-', False, Kind.BROKEN),
        (200, b"[]", False, Kind.BROKEN),
        (200, {"name": "p"}, False, Kind.BROKEN),
        (200, document("q", 5, {}), False, Kind.BROKEN),
    ],
)
def test_what_an_answer_means(status: int, doc: object, deleted: bool, expected: Kind) -> None:
    assert answer_for(status, doc, deleted=deleted).kind is expected


@pytest.mark.parametrize(("given_", "expected"), [("120", 120.0), ("-5", 0.0), ("Wed, 21", None)])
def test_retry_after(given_: str, expected: float | None) -> None:
    got = answers.read(429, b"", name="p", wanted=1, deleted=False, retry_after=given_)
    assert got.retry_after == expected


def test_npm_being_busy_never_counts_against_a_package() -> None:
    busy = Answer(Kind.BUSY)
    assert [waits.before_next(busy, n) for n in (1, 2, 5, 90)] == [30, 60, 900, 900]


def test_waits_grow_and_then_stop() -> None:
    older, missing = Answer(Kind.OLDER), Answer(Kind.MISSING)
    assert [waits.before_next(older, n) for n in (1, 2, 3)] == [5, 10, 20]
    assert [waits.before_next(missing, n) for n in (1, 2, 3)] == [60, 120, 240]
    assert waits.before_next(missing, 15) == 900
    assert waits.before_next(missing, 16) is None
    assert [waits.before_next(Answer(Kind.BROKEN), n) for n in (1, 2, 3, 4)] == [10, 60, 300, None]


def test_npm_can_ask_for_a_longer_wait_but_not_forever() -> None:
    assert waits.before_next(Answer(Kind.BUSY, retry_after=100), 1) == 100
    assert waits.before_next(Answer(Kind.BUSY, retry_after=5), 1) == 30
    assert waits.before_next(Answer(Kind.BUSY, retry_after=86_400), 1) == 900


def test_a_finished_answer_has_no_wait() -> None:
    with pytest.raises(ValueError, match="nothing to wait for"):
        waits.before_next(Answer(Kind.READY), 1)
