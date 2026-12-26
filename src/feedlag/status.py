"""What is going on right now, for anybody who opens the page.

Every number comes from the ledger, so it is still right after a restart, and a page that is open
costs npm nothing. The answer is kept for a few seconds: a thousand visitors cost the same as one.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import Counter
from collections.abc import Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from typing import Any
from urllib.parse import parse_qs, urlsplit

import orjson
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from . import metrics
from .core.changes import KINDS
from .ports import PUT_BACK, Clock, Entry, Ledger, Queue, Records, State

log = logging.getLogger("feedlag.status")

NPM_LIMIT = 5_000_000  # requests a month: the line npm draws in its terms
MOST = 2_000  # unfinished lines we look into, the oldest ones; all of them are counted
KEEP = 10.0  # seconds an answer is used again
GRAPH = 24 * 60  # minutes

# The first word of the last note in the ledger, and what to call that in public.
REASONS = {
    "seen": "waiting before the first question",
    "older": "npm still hands out the older copy",
    "missing": "brand new, not on npm's shelf yet",
    "busy": "npm asked for a break, or did not answer",
    "broken": "npm's answer made no sense",
    "our": "something on our side failed",
    PUT_BACK.split()[0]: "put back by a person",
}


def why(entry: Entry) -> str:
    if entry.held_by:
        return "being worked on"
    last = entry.log[-1][1] if entry.log else "seen"
    return REASONS.get(last.split()[0].rstrip(":"), last)


def overdue(entry: Entry, now: float) -> float:
    """Waiting is fine. This is how long ago its moment came without anybody picking it up."""
    return max(0.0, now - (entry.held_until if entry.held_by else entry.next_at))


def look(ledger: Ledger, queue: Queue, now: float) -> dict[str, Any]:
    """Every update that is not finished, and why. Also sets the gauges the alarms are made of."""
    waiting, parked = ledger.oldest(State.OPEN, MOST), ledger.oldest(State.PARKED, 100)
    # The index can be a moment behind the lines themselves.
    many = max(ledger.count(State.OPEN), len(waiting)) if len(waiting) == MOST else len(waiting)
    aside = ledger.count(State.PARKED)
    oldest = max(0.0, now - waiting[0].update.seen_at) if waiting else 0.0
    late = max((overdue(e, now) for e in waiting), default=0.0)
    position, counts = ledger.load_position(), queue.counts()
    metrics.OPEN.set(many)
    metrics.OLDEST_OPEN.set(oldest)
    metrics.OVERDUE.set(late)
    metrics.PARKED.set(aside)
    metrics.QUEUE.labels("ready").set(counts.ready)
    metrics.QUEUE.labels("held").set(counts.held)
    metrics.READ_AT.set(position.read_at if position else 0.0)
    return {
        "watching_since": position.watching_since if position else None,
        "read_at": position.read_at if position else None,
        "seen": position.seen if position else 0,
        "open": many,
        "oldest": round(oldest),
        "overdue": round(late),
        "why": Counter(why(e) for e in waiting).most_common(),
        "slowest": [_line(e) | {"why": why(e), "next_at": e.next_at} for e in waiting[:8]],
        "parked": aside,
        "set_aside": [_line(e) | {"why": e.reason} for e in reversed(parked[-8:])],
    }


def _line(entry: Entry) -> dict[str, Any]:
    u = entry.update
    return {"package": u.package, "rev": u.rev, "seen_at": u.seen_at, "tries": entry.tries}


def write_down(ledger: Ledger, queue: Queue, now: float) -> None:
    """One dot on the graphs. Called once a minute."""
    seen = look(ledger, queue, now)
    ledger.keep_report("minute", now, {k: seen[k] for k in ("seen", "open", "parked", "oldest")})
    if checks := ledger.reports("books", 1):
        metrics.LOST.set(checks[0]["lost"])
        metrics.CHECKED_AT.set(checks[0]["at"])


def snapshot(ledger: Ledger, queue: Queue, records: Records, now: float) -> dict[str, Any]:
    minutes, month = ledger.reports("minute", GRAPH), int(now // 86_400) - 29
    found = {kind: sum(ledger.added_up(f"change-{kind}", month).values()) for kind in KINDS}
    return {
        "at": now,
        **look(ledger, queue, now),
        "minutes": [[m["at"], m["seen"], m["open"], m["oldest"]] for m in reversed(minutes)],
        "npm_requests": sum(ledger.added_up("npm", month).values()),
        "npm_limit": NPM_LIMIT,
        "checks": ledger.reports("books", 24),
        "drills": ledger.reports("drill", 10),
        "found": sorted(((k, n) for k, n in found.items() if n), key=lambda x: -x[1]),
        "changes": [
            {"package": r["_id"], **{k: v for k, v in r["changes"][-1].items() if k != "detail"}}
            for r in records.latest_changes(10)
        ],
    }


def story(ledger: Ledger, records: Records, package: str) -> dict[str, Any]:
    """Every step of every update of one package. People only ever appear as marks, and not here."""
    record = records.load(package)
    return {
        "package": package,
        "record": record
        and {
            "rev": record["rev"],
            "latest": record["latest"],
            "versions": len(record["versions"]),
            "gone_at": record["gone_at"],
        },
        "changes": [
            {k: v for k, v in change.items() if k != "detail"}
            for change in (record["changes"][-20:] if record else [])
        ],
        "updates": [
            {"rev": e.update.rev, "state": e.state, "log": e.log}
            for e in ledger.history(package)[-20:]
        ],
    }


class Page:
    """A small web server: the page, the numbers behind it, one package, and the gauges."""

    def __init__(
        self,
        ledger: Ledger,
        queue: Queue,
        records: Records,
        clock: Clock,
        address: tuple[str, int],
    ) -> None:
        self.ledger, self.queue, self.records, self.clock = ledger, queue, records, clock
        self._turn, self._answer, self._made = threading.Lock(), b"", -KEEP
        self._failed = -KEEP
        self._html = files("feedlag").joinpath("page/index.html").read_bytes()
        page = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            timeout = 30  # a visitor who says nothing gives the thread back

            def do_GET(self) -> None:
                try:
                    status, kind, body = page.answer(self.path)
                except Exception as error:
                    log.warning("could not answer %s: %r", self.path[:200], error)
                    status, kind, body = 503, "text/plain", b"try again in a moment\n"
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None: ...

        self.http = ThreadingHTTPServer(address, Handler)
        self.http.daemon_threads = True

    def answer(self, path: str) -> tuple[int, str, bytes]:
        url = urlsplit(path)
        match url.path:
            case "/":
                return 200, "text/html; charset=utf-8", self._html
            case "/status.json":
                return 200, "application/json", self._snapshot()
            case "/package.json":
                name = parse_qs(url.query).get("name", [""])[0].strip()
                if not 0 < len(name) <= 214:  # npm's own limit
                    return 400, "text/plain", b"which package?\n"
                found = story(self.ledger, self.records, name)
                return 200, "application/json", orjson.dumps(found)
            case "/metrics":
                return 200, CONTENT_TYPE_LATEST, generate_latest()
            case "/healthy":
                return 200, "text/plain", b"yes\n"
        return 404, "text/plain", b"there is nothing here\n"

    def _snapshot(self) -> bytes:
        with self._turn:  # one makes the answer, the others wait for it and share it
            if time.monotonic() - self._failed < KEEP:
                raise ConnectionError("it did not work a moment ago")  # nobody waits for that twice
            if time.monotonic() - self._made >= KEEP:
                now = self.clock.now()
                try:
                    made = snapshot(self.ledger, self.queue, self.records, now)
                except Exception:
                    self._failed = time.monotonic()
                    raise
                self._answer, self._made = orjson.dumps(made), time.monotonic()
            return self._answer


def serve(page: Page, stop: Sequence[bool], every: float = 60.0) -> None:
    """Answer visitors on other threads, and write down one dot a minute on this one."""
    threading.Thread(target=page.http.serve_forever, daemon=True).start()
    while not stop:
        try:
            write_down(page.ledger, page.queue, page.clock.now())
        except Exception:
            log.exception("one dot is missing on the graphs")
        page.clock.sleep(every)
    page.http.shutdown()
