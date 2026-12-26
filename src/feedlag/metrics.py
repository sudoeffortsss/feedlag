"""The numbers each program reports about itself, in the format Prometheus reads.

Counts say how much work went through. They are not proof that nothing was lost: a lost update
raises no error and moves no counter. That proof comes from the ledger, see `books.py`.
"""

from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

PAGES = Counter("feedlag_pages", "Feed pages read")
FEED_ERRORS = Counter("feedlag_feed_errors", "Pages that could not be finished and are read again")
UNREADABLE = Counter("feedlag_feed_lines_unreadable", "Feed lines that made no sense to us")
LAST_PAGE = Gauge("feedlag_last_page_time_seconds", "When the last feed page was read")
ANNOUNCED = Counter("feedlag_updates_announced", "Updates taken from the feed")
LATE = Counter("feedlag_updates_late", "Updates that showed up behind our place in the feed")

REQUESTS = Counter("feedlag_npm_requests", "Requests sent to npm", ["what"])
ANSWERS = Counter("feedlag_npm_answers", "What npm answered, by meaning", ["kind"])
NPM_SECONDS = Histogram(
    "feedlag_npm_seconds", "Time to fetch one document", buckets=(0.05, 0.1, 0.25, 0.5, 1, 2, 5, 15)
)
SETTLED = Counter("feedlag_updates_settled", "Updates brought to an end, by which end", ["state"])
SETTLE_SECONDS = Histogram(
    "feedlag_settle_seconds",
    "From seeing an update to being done with it",
    buckets=(20, 22, 25, 30, 45, 60, 120, 300, 600, 1800),
)
CHANGES = Counter("feedlag_changes_found", "Changes found, by kind", ["kind"])
RACES = Counter("feedlag_races", "Writes that lost to another worker and were redone")
CRASHES = Counter("feedlag_crashes", "Updates a worker could not finish")

OPEN = Gauge("feedlag_updates_open", "Updates not brought to an end yet")
OLDEST_OPEN = Gauge("feedlag_oldest_open_seconds", "Age of the oldest update still open")
OVERDUE = Gauge("feedlag_overdue_seconds", "How long ago the most overdue update was due")
PARKED = Gauge("feedlag_updates_parked", "Updates set aside, waiting for a person")
LOST = Gauge("feedlag_lost", "Updates the last check could not account for")
CHECKED_AT = Gauge("feedlag_last_check_time_seconds", "When the last check was made")
READ_AT = Gauge("feedlag_feed_read_time_seconds", "When our place in the feed last moved")
QUEUE = Gauge("feedlag_queue_messages", "Messages on the queue", ["where"])
