"""How long to wait before asking npm about one package again.

The numbers come from watching 400 real updates on 2026-12-24. An older copy was always replaced
within 19 seconds of the moment we saw the announcement. A 404 took between 47 and 388 seconds to
turn into a document, and all 31 of them were packages at revision 1 or 2, so brand new. Waiting
longer for those means almost every update needs one question. If the first answer is still not
the right one, the waits below take over.
"""

from __future__ import annotations

from .answers import Answer, Kind

FIRST = 20.0  # after the announcement, before the first question
FIRST_FOR_NEW = 400.0  # the same, for a package at revision 1 or 2

_AFTER: dict[Kind, tuple[float, ...]] = {
    Kind.OLDER: (5, 10, 20, 40, 60, 120, 300),
    Kind.MISSING: (60, 120, 240, 480, 900),
    Kind.BUSY: (30, 60, 120, 300, 900),
    Kind.BROKEN: (10, 60, 300),
}
LONGEST = 900.0
MOST_TRIES = 16


def before_first(rev: int) -> float:
    return FIRST_FOR_NEW if rev <= 2 else FIRST


def before_next(answer: Answer, tries: int) -> float | None:
    """Seconds until the next question, or None to stop asking and set the update aside.

    `tries` counts the questions already asked about this update, this one included.
    """
    steps = _AFTER.get(answer.kind)
    if steps is None:
        raise ValueError(f"nothing to wait for after {answer.kind}")
    if tries >= MOST_TRIES or (answer.kind is Kind.BROKEN and tries > len(steps)):
        return None
    planned = steps[min(tries, len(steps)) - 1]
    return min(LONGEST, max(planned, answer.retry_after or 0.0))
