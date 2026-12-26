"""Talk to the public npm registry: the change feed on one host, package documents on another."""

from __future__ import annotations

import math
import threading
import time
from urllib.parse import quote

import orjson
import urllib3

from .. import metrics
from ..core.revision import number
from ..ports import Page, Reply, Update

FEED = "https://replicate.npmjs.com/registry/_changes"
DOCUMENTS = "https://registry.npmjs.org"
WHO = "registry-changes-reader/0.1"


QUIET_FOR = 60.0  # after "too many requests", if npm does not say how long


class FeedUnavailable(OSError):
    """The feed answered with an error, or not at all."""


class Pace:
    """Evenly spaced turns, shared by all threads of one program. No bursts."""

    def __init__(self, per_second: float) -> None:
        self._gap, self._next, self._lock = 1 / per_second, 0.0, threading.Lock()

    def wait(self) -> None:
        with self._lock:
            mine = max(time.monotonic(), self._next)
            self._next = mine + self._gap
        time.sleep(max(0.0, mine - time.monotonic()))


class PublicNpm:
    def __init__(
        self,
        feed: str = FEED,
        documents: str = DOCUMENTS,
        *,
        per_second: float = 2.0,
        at_once: int = 16,
    ) -> None:
        self.feed, self.documents = feed, documents
        self._pace, self._quiet_until = Pace(per_second), 0.0
        self.http = urllib3.PoolManager(
            maxsize=at_once,
            headers={"User-Agent": WHO, "Accept": "application/json", "Accept-Encoding": "gzip"},
            timeout=urllib3.Timeout(connect=10, read=60),
            retries=False,  # when to ask again is decided in one place, core/waits.py
        )

    def head(self) -> int:
        """The newest position in the feed."""
        return int(self._feed("descending=true&limit=1")["results"][0]["seq"])

    def page(self, since: int, most: int) -> Page:
        """The lines after `since`, oldest first."""
        body = self._feed(f"since={since}&limit={most}")
        now = time.time()
        updates = [
            Update(
                package=line["id"],
                rev=number(line["changes"][0]["rev"]),
                seq=line["seq"],
                deleted=bool(line.get("deleted")),
                seen_at=round(now, 3),
            )
            for line in body["results"]
        ]
        # last_seq is a number most of the time and a string some of the time.
        return Page(updates, int(body["last_seq"]))

    def document(self, package: str) -> Reply:
        """The full document. The short form has no revision in it, so it is no use here.

        Once npm says "too many requests", nobody in this program asks for a while. They all hear
        "busy" right here.
        """
        left = self._quiet_until - time.monotonic()
        if left > 0:
            return Reply(429, b"", str(math.ceil(left)))
        self._pace.wait()
        metrics.REQUESTS.labels("document").inc()
        try:
            got = self.http.request("GET", f"{self.documents}/{quote(package, safe='@')}")
        except urllib3.exceptions.HTTPError:
            return Reply(0)
        wait = got.headers.get("Retry-After")
        if got.status == 429:
            asked_for = float(wait) if wait and wait.isdigit() else QUIET_FOR
            self._quiet_until = time.monotonic() + asked_for
        return Reply(got.status, got.data, wait)

    def _feed(self, query: str) -> dict:  # type: ignore[type-arg]
        self._pace.wait()
        metrics.REQUESTS.labels("feed").inc()
        try:
            got = self.http.request("GET", f"{self.feed}?{query}")
        except urllib3.exceptions.HTTPError as error:
            raise FeedUnavailable(str(error)) from error
        if got.status != 200:
            raise FeedUnavailable(f"status {got.status}")
        try:
            body: dict = orjson.loads(got.data)  # type: ignore[type-arg]
        except orjson.JSONDecodeError as error:
            raise FeedUnavailable("the page was cut short") from error
        return body
