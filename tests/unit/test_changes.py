"""Each kind of change, as a pair of records, and the cases that must stay quiet."""

from typing import Any

from feedlag.core import changes
from feedlag.core.people import People
from feedlag.core.record import Change, Record, build, taken_down
from tests.fakes.npm import DAY, document, manifest, unpublished

PEOPLE = People(b"a test key, sixteen or more")
T0 = 1_000 * DAY
type Versions = dict[str, tuple[float, dict[str, Any]]]


def rec(rev: int, versions: Versions, owners: tuple[str, ...] = ("ann",)) -> Record:
    return build(document("p", rev, versions, owners=owners), PEOPLE)


def found(old: Record | None, new: Record, since: float = T0) -> list[Change]:
    return changes.compare(old, new, watching_since=int(since), now=0)


def kinds(old: Record | None, new: Record, since: float = T0) -> list[str]:
    named = [c["kind"] for c in found(old, new, since)]
    assert set(named) <= set(changes.KINDS)  # the page counts only those it knows
    return named


BASE: Versions = {"1.0.0": (T0 - 10 * DAY, manifest()), "1.1.0": (T0 - 5 * DAY, manifest())}


def test_nothing_changed() -> None:
    assert found(rec(3, BASE), rec(4, BASE)) == []


def test_a_package_seen_for_the_first_time_is_only_a_starting_point() -> None:
    assert found(None, rec(3, BASE)) == []


def test_first_time_seen_but_a_version_came_out_while_we_were_watching() -> None:
    new = BASE | {"1.2.0": (T0 + 60, manifest("bob", script=True))}
    got = found(None, rec(4, new))
    assert [(c["kind"], c.get("version"), c["from_rev"]) for c in got] == [
        ("install_script_added", "1.2.0", 0),
        ("new_publisher", "1.2.0", 0),
    ]


def test_a_version_from_the_second_we_started_is_not_news() -> None:
    new = BASE | {"1.2.0": (T0, manifest("bob"))}
    assert found(None, rec(4, new)) == []
    assert kinds(None, rec(4, BASE | {"1.2.0": (T0 + 1, manifest("bob"))})) == ["new_publisher"]


def test_npms_own_placeholder_is_not_a_version() -> None:
    """A new package waits for approval, and then its first version comes out, with a script."""
    waiting: Versions = {"0.0.0-stage": (T0 + 1, manifest("ann"))}
    first = waiting | {"1.0.0": (T0 + 60, manifest("bob", script=True))}
    assert (rec(1, waiting)["versions"], rec(1, waiting)["latest"]) == ([], "")
    assert kinds(None, rec(2, first)) == []
    assert kinds(rec(1, waiting), rec(2, first)) == []
    later = first | {"1.0.1": (T0 + 90, manifest("cat", script=True))}
    assert kinds(rec(2, first), rec(3, later)) == ["new_publisher"]
    without = {v: made for v, made in later.items() if v != "0.0.0-stage"}
    assert kinds(rec(3, later), rec(4, without)) == []  # and nothing has disappeared


def test_a_version_that_only_calls_itself_a_placeholder() -> None:
    """Somebody gets into an old package and gives a bad version the name we leave out."""
    bad = BASE | {"0.0.0-stage": (T0 + 1, manifest("mallory", script=True))}
    got = found(rec(3, BASE), rec(4, bad))
    assert [(c["kind"], c["version"]) for c in got] == [
        ("install_script_added", "0.0.0-stage"),
        ("new_publisher", "0.0.0-stage"),
    ]
    first_of_all = rec(1, {"0.0.0-stage": (T0 + 1, manifest("mallory", script=True))})
    assert [x["v"] for x in first_of_all["versions"]] == ["0.0.0-stage"]  # npm's own does nothing


def test_quiet_for_a_year_and_then_a_release() -> None:
    late = (T0 - 5 * DAY) + 365 * DAY
    assert kinds(rec(3, BASE), rec(4, BASE | {"1.1.1": (late, manifest())})) == ["woke_up"]
    assert kinds(rec(3, BASE), rec(4, BASE | {"1.1.1": (late - 1, manifest())})) == []


def test_install_script_is_compared_with_the_version_below_not_the_one_before_in_time() -> None:
    old = BASE | {"2.0.0": (T0 - 1 * DAY, manifest(script=True))}
    # 1.1.1 has no script and neither did 1.1.0. Going by time it would be compared with 2.0.0.
    assert kinds(rec(5, old), rec(6, old | {"1.1.1": (T0 + 1, manifest())})) == []
    # 2.0.1 has one, and so did 2.0.0.
    assert kinds(rec(5, old), rec(6, old | {"2.0.1": (T0 + 1, manifest(script=True))})) == []
    [only] = found(rec(5, old), rec(6, old | {"1.1.1": (T0 + 1, manifest(script=True))}))
    assert (only["kind"], only["version"], only["since"]) == (
        "install_script_added",
        "1.1.1",
        "1.1.0",
    )


def test_someone_new_publishes() -> None:
    assert kinds(rec(3, BASE), rec(4, BASE | {"1.2.0": (T0 + 1, manifest("bob"))})) == [
        "new_publisher"
    ]
    # Bob again: no longer new.
    old = BASE | {"1.2.0": (T0 + 1, manifest("bob"))}
    assert kinds(rec(4, old), rec(5, old | {"1.3.0": (T0 + 2, manifest("bob"))})) == []


def test_going_over_to_a_build_system_is_not_a_new_person() -> None:
    built = BASE | {"1.2.0": (T0 + 1, manifest("GitHub Actions", proof=True))}
    assert rec(4, built)["versions"][-1]["by"] == "GitHub Actions"  # nobody's name
    assert kinds(rec(3, BASE), rec(4, built)) == []
    # Somebody publishes by hand what the build system used to publish. That is worth a look.
    by_hand = built | {"1.2.1": (T0 + 2, manifest("bob"))}
    got = found(rec(4, built), rec(5, by_hand))
    assert [(c["kind"], c["version"], c.get("since")) for c in got] == [
        ("proof_missing", "1.2.1", "1.2.0"),
        ("new_publisher", "1.2.1", None),
    ]
    again = by_hand | {"1.2.2": (T0 + 3, manifest("bob"))}
    assert kinds(rec(5, by_hand), rec(6, again)) == []


def test_two_versions_at_once_name_the_new_publisher_once() -> None:
    new = BASE | {"1.2.0": (T0 + 1, manifest("bob")), "1.3.0": (T0 + 2, manifest("bob"))}
    assert kinds(rec(3, BASE), rec(9, new)) == ["new_publisher"]


def test_owners_change() -> None:
    [only] = found(rec(3, BASE, ("ann", "bob")), rec(4, BASE, ("ann", "cat")))
    assert only["kind"] == "owners_changed"
    assert only["detail"] == {"added": [PEOPLE.mark("cat")], "removed": [PEOPLE.mark("bob")]}


def test_owners_are_not_new_if_we_never_knew_them() -> None:
    """The package was gone when we first saw it, and then it came back. The real feed did that."""
    never_seen = taken_down("p", 3, T0)
    assert kinds(never_seen, rec(4, BASE, ("ann",))) == ["package_returned"]
    held = changes.merge(rec(2, BASE, ("ann",)), never_seen, [])
    assert kinds(held, rec(4, BASE, ("bob",))) == ["package_returned", "owners_changed"]
    assert kinds(rec(3, BASE, ()), rec(4, BASE, ("ann",))) == []


def test_a_version_disappears_and_its_details_are_kept() -> None:
    bad = BASE | {"1.1.1": (T0 + 1, manifest("bob", script=True))}
    [only] = found(rec(4, bad), rec(6, BASE))
    assert (only["kind"], only["version"]) == ("version_removed", "1.1.1")
    assert (only["from_rev"], only["to_rev"]) == (4, 6)
    was = {"v": "1.1.1", "at": T0 + 1, "by": PEOPLE.mark("bob"), "script": True, "proof": False}
    assert only["detail"] == {"was": was}


def test_the_whole_package_goes_and_comes_back() -> None:
    old = rec(4, BASE)
    gone = build(unpublished("p", 5, T0 + 9), PEOPLE)
    first = found(old, gone)
    assert [c["kind"] for c in first] == ["package_removed"]
    stored = changes.merge(old, gone, first)
    assert [x["v"] for x in stored["versions"]] == ["1.0.0", "1.1.0"]  # the evidence stays
    assert (stored["latest"], stored["owners"]) == ("1.1.0", old["owners"])
    assert stored["gone_at"] == T0 + 9
    back = rec(6, {"1.0.0": BASE["1.0.0"]})
    assert kinds(stored, back) == ["package_returned", "version_removed"]


def test_taken_down_without_a_document_looks_the_same() -> None:
    old, gone = rec(4, BASE), taken_down("p", 5, T0 + 9)
    assert kinds(old, gone) == ["package_removed"]
    assert changes.merge(old, gone, [])["versions"] == old["versions"]


def test_taken_down_twice_counts_as_once() -> None:
    """Two 404s cannot say which deletion they belong to, so either order must end the same."""
    old, first, second = rec(3, BASE), taken_down("p", 4, T0 + 9), taken_down("p", 6, T0 + 30)

    def after(*steps: Record) -> Record:
        held = old
        for new in steps:
            named = changes.compare(held, new, watching_since=T0, now=new["modified"])
            held = changes.merge(held, new, named)
        return held

    in_order = after(first, second)
    assert in_order == after(second)
    [only] = in_order["changes"]
    assert (only["from_rev"], only["to_rev"], in_order["changed_at"]) == (3, 6, T0 + 30)


def test_changes_pile_up_but_not_without_end() -> None:
    old = rec(1, BASE)
    for rev in range(2, 40):
        owners = ("ann", "bob") if rev % 2 == 0 else ("ann",)
        new = rec(rev, BASE, owners)
        old = changes.merge(old, new, found(old, new), keep=10)
    assert len(old["changes"]) == 10
    assert old["changes"][-1]["to_rev"] == 39
