"""How long to wait before asking npm about one package again.

The numbers come from watching 400 real updates on 2026-12-24. An older copy was always replaced
within 19 seconds of the moment we saw the announcement. A 404 took between 47 and 388 seconds to
turn into a document, and all 31 of them were packages at revision 1 or 2, so brand new. Waiting
longer for those means almost every update needs one question. If the first answer is still not
the right one, the waits below take over. On the real feed, from 00:20 to 04:14 on 2026-12-26, they
were needed for 15 of 14,411 updates, and one older copy was still there after 34 seconds.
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
# How often the same answer is accepted before the update is set aside. "Busy" is not on the list:
# it says something about npm, not about this package.
_MOST = {Kind.OLDER: 16, Kind.MISSING: 16, Kind.BROKEN: 4}
_AFTER_OUR_FAULT = (30.0, 60.0, 120.0, 300.0, 900.0)
LONGEST = 900.0
GIVE_UP_AFTER = 86_400.0  # a whole day of trying, whatever the reason, while others get through
OUTAGE = 3_600.0  # nobody got through for this long: npm or our database was away


def before_first(rev: int) -> float:
    return FIRST_FOR_NEW if rev <= 2 else FIRST


def before_next(answer: Answer, times: int) -> float | None:
    """Seconds until the next question, or None to stop asking and set the update aside.

    `times` says how often npm gave this same kind of answer about this update, this one included.
    Each kind is counted on its own: one garbled page after an hour of patient 404s is a first.
    """
    steps = _AFTER.get(answer.kind)
    if steps is None:
        raise ValueError(f"nothing to wait for after {answer.kind}")
    if times >= _MOST.get(answer.kind, times + 1):
        return None
    planned = steps[min(times, len(steps)) - 1]
    return min(LONGEST, max(planned, answer.retry_after or 0.0))


def after_our_fault(times: int) -> float:
    """Our database was away, or our own code failed. The same idea, but npm is not to blame."""
    return _AFTER_OUR_FAULT[min(times, len(_AFTER_OUR_FAULT)) - 1]
