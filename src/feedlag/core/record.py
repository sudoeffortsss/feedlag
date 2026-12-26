"""The small record we keep for each package, built from npm's full document.

The full documents are big: 1.6 MB on average in a sample of 120 packages, 78.6 MB for the largest
one measured. We keep what the comparison needs: for each version, when it was published, a mark
for who published it, whether it runs a script on install, and whether it carries a build proof.
Names and addresses of people never get past this file.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any, NotRequired, TypedDict

from .people import People
from .revision import number

RUNS_ON_INSTALL = ("preinstall", "install", "postinstall")


class Version(TypedDict):
    v: str
    at: int  # seconds since 1970; 0 if npm does not say
    by: str  # mark of the account that published it; "" if npm does not say
    script: bool  # runs something on the user's machine during install
    proof: bool  # carries a provenance statement


class Change(TypedDict):
    kind: str
    version: NotRequired[str]
    since: NotRequired[str]  # the version it is compared with
    detail: NotRequired[dict[str, Any]]
    from_rev: int  # 0 when we had never seen the package before
    to_rev: int
    at: int


class Record(TypedDict):
    _id: str
    rev: int
    modified: int
    latest: str
    owners: list[str]
    versions: list[Version]
    gone_at: int | None  # set when the whole package was taken down
    changes: list[Change]
    changed_at: int  # when the last of those changes happened, 0 if there are none


class BadDocument(ValueError):
    """npm answered 200 but the body is not a package document we can read."""


def seconds(stamp: object) -> int:
    """ "2026-12-25T20:33:16.823Z" -> 1798230796. Anything unreadable becomes 0."""
    if not isinstance(stamp, str):
        return 0
    try:
        return int(datetime.fromisoformat(stamp).timestamp())
    except ValueError:
        return 0


def _runs_script(manifest: Mapping[str, Any]) -> bool:
    scripts = manifest.get("scripts")
    named = isinstance(scripts, Mapping) and any(scripts.get(name) for name in RUNS_ON_INSTALL)
    return bool(named or manifest.get("hasInstallScript") or manifest.get("gypfile"))


def _name(person: object) -> str:
    """Old documents hold people as {"name": …}, some as a plain string."""
    if isinstance(person, Mapping):
        person = person.get("name")
    return person if isinstance(person, str) else ""


def _version(v: str, manifest: Mapping[str, Any], at: int, people: People) -> Version:
    publisher = _name(manifest.get("_npmUser"))
    dist = manifest.get("dist")
    proofs = dist.get("attestations") if isinstance(dist, Mapping) else None
    return {
        "v": v,
        "at": at,
        "by": people.mark(publisher) if publisher else "",
        "script": _runs_script(manifest),
        "proof": bool(isinstance(proofs, Mapping) and proofs.get("provenance")),
    }


def build(document: Mapping[str, Any], people: People) -> Record:
    """The record for one full npm document. The same document always gives the same record."""
    name, rev = document.get("name") or document.get("_id"), document.get("_rev")
    if not isinstance(name, str) or not isinstance(rev, str):
        raise BadDocument("no name or no revision")
    times = document.get("time")
    times = times if isinstance(times, Mapping) else {}
    manifests = document.get("versions")
    manifests = manifests if isinstance(manifests, Mapping) else {}
    taken_down = times.get("unpublished")
    tags = document.get("dist-tags")
    owners = document.get("maintainers")
    versions = [
        _version(v, m, seconds(times.get(v)), people)
        for v, m in manifests.items()
        if isinstance(m, Mapping)
    ]
    return {
        "_id": name,
        "rev": number(rev),
        "modified": seconds(times.get("modified")),
        "latest": str(tags.get("latest") or "") if isinstance(tags, Mapping) else "",
        "owners": sorted({people.mark(n) for p in owners if (n := _name(p))})
        if isinstance(owners, list)
        else [],
        "versions": sorted(versions, key=lambda x: (x["at"], x["v"])),
        "gone_at": (seconds(taken_down.get("time")) if isinstance(taken_down, Mapping) else 0)
        if taken_down and not manifests
        else None,
        "changes": [],
        "changed_at": 0,
    }


def taken_down(name: str, rev: int, at: int) -> Record:
    """The record for a package npm answers 404 for after the feed said it was deleted."""
    return {
        "_id": name,
        "rev": rev,
        "modified": at,
        "latest": "",
        "owners": [],
        "versions": [],
        "gone_at": at,
        "changes": [],
        "changed_at": 0,
    }
