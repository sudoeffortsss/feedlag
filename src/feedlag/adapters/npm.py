"""Talk to the public npm registry: the change feed on one host, package documents on another."""

from __future__ import annotations

import time
from urllib.parse import quote

import orjson
import urllib3

from ..core.revision import number
from ..ports import Page, Reply, Update

FEED = "https://replicate.npmjs.com/registry/_changes"
DOCUMENTS = "https://registry.npmjs.org"
WHO = "registry-changes-reader/0.1"


class FeedUnavailable(OSError):
    """The feed answered with an error, or not at all."""


class PublicNpm:
    def __init__(self, feed: str = FEED, documents: str = DOCUMENTS, *, at_once: int = 16) -> None:
        self.feed, self.documents = feed, documents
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
        """The full document. The short form has no revision in it, so it is no use here."""
        try:
            got = self.http.request("GET", f"{self.documents}/{quote(package, safe='@')}")
        except urllib3.exceptions.HTTPError:
            return Reply(0)
        return Reply(got.status, got.data, got.headers.get("Retry-After"))

    def _feed(self, query: str) -> dict:  # type: ignore[type-arg]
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
