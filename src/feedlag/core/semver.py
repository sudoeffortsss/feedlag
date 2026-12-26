"""Version order, and finding the version that came before another one.

"Before" means lower in version order, not earlier in time. A fix for the 1.x line is often
published after 2.0, so ordering by time would compare 1.4.3 with 2.0.0 and report changes that
never happened.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

type Key = tuple[int, int, int, int, tuple[tuple[int, int, str], ...]]

_PATTERN = re.compile(r"v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?", re.ASCII)


def key(version: str) -> Key | None:
    """A sortable key for a version, or None if it does not follow the semver rules."""
    match = _PATTERN.fullmatch(version)
    if match is None:
        return None
    major, minor, patch, pre = match.groups()
    # Number parts sort below text parts, and 1.0.0-anything sorts below 1.0.0.
    parts = tuple(
        (0, int(p), "") if p.isdigit() else (1, 0, p) for p in (pre.split(".") if pre else ())
    )
    return int(major), int(minor), int(patch), 0 if pre else 1, parts


def is_release(version: str) -> bool:
    """True for 1.2.3, False for 1.2.3-beta.1 and for anything that is not semver."""
    parsed = key(version)
    return parsed is not None and parsed[3] == 1


def previous(version: str, others: Iterable[str]) -> str | None:
    """The highest version below `version`.

    A release is compared with the release before it, not with its own betas. If there is no lower
    release, any lower version will do.
    """
    mine = key(version)
    if mine is None:
        return None
    lower = [(k, v) for v in others if (k := key(v)) is not None and k < mine]
    if mine[3] == 1:
        lower = [pair for pair in lower if pair[0][3] == 1] or lower
    return max(lower)[1] if lower else None
