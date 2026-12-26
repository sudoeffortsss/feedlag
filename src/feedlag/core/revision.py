"""Revision numbers.

npm keeps each package as one document. Every edit raises the number at the front of the
document's revision: "194-a1b2" becomes "195-9f3c". The feed announces a revision, and the
document we fetch carries one too. Comparing the two numbers tells us whether we were handed the
announced copy or an older one.
"""

from __future__ import annotations


def number(rev: str) -> int:
    """The edit count at the front of a revision: "195-9f3c" -> 195."""
    head, dash, _ = rev.partition("-")
    if not dash or not (head.isascii() and head.isdigit()):
        raise ValueError(f"not a revision: {rev!r}")
    return int(head)
