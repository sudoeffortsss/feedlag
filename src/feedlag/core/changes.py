"""Compare two records of the same package and name what changed.

What it names: a package that was quiet for a year publishes again, a new version starts running a
script on install, somebody who never published here before publishes, a version comes without the
proof of where it was built that the one before had, the list of owners changes, or something
disappears.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from . import semver
from .record import BUILD_SYSTEMS, Change, Record, Version

QUIET_SECONDS = 365 * 86_400
KINDS = (
    "woke_up",
    "install_script_added",
    "new_publisher",
    "proof_missing",
    "owners_changed",
    "version_removed",
    "package_removed",
    "package_returned",
)


def compare(old: Record | None, new: Record, *, watching_since: int, now: int) -> list[Change]:
    """What happened between `old` and `new`.

    With no old record we have nothing to compare with, except the publish times npm keeps. Versions
    published after we started watching are news; everything older is the starting point. Owners and
    removed versions need a real "before", so they are left out for a package we have never seen.
    """
    if old is None:
        before = [x for x in new["versions"] if x["at"] <= watching_since]
    else:
        before = old["versions"]
    known = {x["v"] for x in before}
    found: list[Change] = []

    def add(kind: str, version: str = "", since: str = "", **detail: Any) -> None:
        change: Change = {
            "kind": kind,
            "from_rev": old["rev"] if old else 0,
            "to_rev": new["rev"],
            "at": now,
        }
        if version:
            change["version"] = version
        if since:
            change["since"] = since
        if detail:
            change["detail"] = detail
        found.append(change)

    if old and new["gone_at"] is not None and old["gone_at"] is None:
        add("package_removed", versions=len(before))
    if old and old["gone_at"] is not None and new["gone_at"] is None:
        add("package_returned")

    # Each new version is compared with the ones that existed before it, one at a time.
    so_far = {x["v"]: x for x in before}
    for x in (x for x in new["versions"] if x["v"] not in known):
        _check_version(x, so_far, add)
        so_far[x["v"]] = x

    if old:
        added = sorted(set(new["owners"]) - set(old["owners"]))
        removed = sorted(set(old["owners"]) - set(new["owners"]))
        # An empty list from before is no "before": npm did not say, or the package was already
        # gone when we first saw it. When that one came back, its owners were not new.
        if old["owners"] and (added or removed) and new["gone_at"] is None:
            add("owners_changed", added=added, removed=removed)
        if new["gone_at"] is None:
            for x in _missing(before, new["versions"]):
                # npm drops the details of a removed version, so this is the last place they exist.
                add("version_removed", x["v"], was=x)
    return found


def _check_version(x: Version, so_far: dict[str, Version], add: Any) -> None:
    if not so_far:
        return
    last_publish = max(y["at"] for y in so_far.values())
    if last_publish and x["at"] - last_publish >= QUIET_SECONDS:
        add("woke_up", x["v"], quiet_days=(x["at"] - last_publish) // 86_400)
    came_before = semver.previous(x["v"], so_far)
    if x["script"] and came_before and not so_far[came_before]["script"]:
        add("install_script_added", x["v"], came_before)
    if came_before and so_far[came_before]["proof"] and not x["proof"]:
        add("proof_missing", x["v"], came_before)
    # Going over to a build system is not a new person. All 54 "new publishers" of the first hour on
    # the real feed were that.
    publishers = {y["by"] for y in so_far.values() if y["by"]}
    if x["by"] and publishers and x["by"] not in (*publishers, *BUILD_SYSTEMS):
        add("new_publisher", x["v"], by=x["by"])


def _missing(before: Iterable[Version], after: Iterable[Version]) -> list[Version]:
    still_there = {x["v"] for x in after}
    return [x for x in before if x["v"] not in still_there]


def merge(old: Record | None, new: Record, found: list[Change], keep: int = 500) -> Record:
    """The record to store: the new state plus every change named so far, newest last.

    When a package is taken down, npm's document is empty. We keep the versions we knew, because
    that is the evidence this project exists to keep.
    """
    earlier = list(old["changes"]) if old else []
    if old and earlier and old["gone_at"] is not None and new["gone_at"] is not None:
        # Taken down twice in a row. npm answers 404 to both, and a 404 does not say which of the
        # two it belongs to. They count as one, named by the later line, so that the record does
        # not depend on which of them was handled first.
        earlier[-1] = {**earlier[-1], "to_rev": new["rev"], "at": new["modified"]}
    merged: Record = {**new, "changes": [*earlier, *found][-keep:]}
    merged["changed_at"] = merged["changes"][-1]["at"] if merged["changes"] else 0
    if new["gone_at"] is not None and old:
        merged["versions"], merged["owners"] = old["versions"], old["owners"]
        merged["latest"] = old["latest"]
    return merged
