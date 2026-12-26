"""Read npm's answer and decide what it means for the update we are working on.

This is the heart of the project. The feed says "left-pad is now at revision 195". The document
endpoint is a separate system that runs a little behind, so asking right away can return revision
194, or 404 for a brand-new package. Storing whatever comes back would quietly record the wrong
thing.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import orjson

from .revision import number


class Kind(StrEnum):
    READY = "ready"  # the announced copy, or a newer one
    OLDER = "older"  # a copy from before the update
    MISSING = "missing"  # 404 and nobody said it was deleted: not on the shelf yet
    GONE = "gone"  # the package was taken down
    BUSY = "busy"  # npm asked us to slow down, or did not answer
    BROKEN = "broken"  # it answered, but the body is not usable


@dataclass(frozen=True)
class Answer:
    kind: Kind
    document: Mapping[str, Any] | None = None
    rev: int | None = None
    retry_after: float | None = None
    detail: str = ""


def read(
    status: int,
    body: bytes,
    *,
    name: str,
    wanted: int,
    deleted: bool,
    retry_after: str | None = None,
) -> Answer:
    """`wanted` is the announced revision number, `deleted` is the feed's own deletion flag."""
    if status == 404:
        if deleted:
            return Answer(Kind.GONE, detail="404 and the feed says deleted")
        return Answer(Kind.MISSING, detail="404 but the feed does not say deleted")
    if status == 429 or status >= 500 or status == 0:
        return Answer(Kind.BUSY, retry_after=_seconds(retry_after), detail=f"status {status}")
    if status != 200:
        return Answer(Kind.BROKEN, detail=f"status {status}")
    try:
        document = orjson.loads(body)
        found = number(document["_rev"])
        same_package = (document.get("name") or document.get("_id")) == name
    except (orjson.JSONDecodeError, KeyError, TypeError, AttributeError, ValueError) as error:
        return Answer(Kind.BROKEN, detail=f"{type(error).__name__}: {error}"[:200])
    if not same_package:
        return Answer(Kind.BROKEN, detail="the document is for another package")
    # The revision comes first. An old copy can also say "unpublished" for a package that is back.
    if found < wanted:
        return Answer(Kind.OLDER, rev=found, detail=f"got {found}, waiting for {wanted}")
    times = document.get("time")
    if not document.get("versions") and isinstance(times, Mapping) and times.get("unpublished"):
        return Answer(Kind.GONE, document, found, detail="unpublished")
    return Answer(Kind.READY, document, found)


def broken(detail: str) -> Answer:
    return Answer(Kind.BROKEN, detail=detail)


def _seconds(value: str | None) -> float | None:
    """Retry-After is usually a number of seconds. The date form is rare; treat it as not given."""
    try:
        return max(0.0, float(value)) if value else None
    except ValueError:
        return None
