"""npm's two addresses on this machine, with a switch for its bad days.

The programs talk to it over HTTP, exactly as they talk to the real one. What it says comes from a
script (tests/fakes/npm.py) or from a tape of real traffic (tools/tape.py).
"""

from __future__ import annotations

import queue
import random
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import orjson

from feedlag.ports import Npm, Page

# How long one document took, from 649 real requests on 2026-12-24: median 0.155 s, longest 2.48 s.
FETCH_SECONDS = (0.09, 0.11, 0.13, 0.15, 0.16, 0.18, 0.21, 0.27, 0.35, 0.47, 0.86, 2.48)


@dataclass(frozen=True)
class Asked:
    came: float
    answered: float
    what: str  # a package name, or "feed"
    status: int


class _Client(BaseHTTPRequestHandler):
    came = 0.0  # when the question arrived


class _Quiet(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        """The other side hung up in the middle. In a drill that is the point, not an error."""


class NpmServer:
    def __init__(self, npm: Npm, *, speed: float = 1.0, address: str = "127.0.0.1") -> None:
        self.npm, self.speed = npm, speed
        self.busy: str | None = None  # while set, every document is refused with this Retry-After
        self.reachable = threading.Event()  # while cleared, questions arrive and nothing comes back
        self.reachable.set()
        self.asked: list[Asked] = []
        # Each page once it is sent, and the place in the feed it was asked for.
        self.pages: queue.SimpleQueue[tuple[int, Page]] = queue.SimpleQueue()
        server, rng = self, random.Random(1)

        class Handler(_Client):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True

            def do_GET(self) -> None:
                self.came = time.time()
                server.reachable.wait()
                url = urlsplit(self.path)
                if url.path.endswith("/_changes"):
                    server._feed(self, parse_qs(url.query))
                else:
                    time.sleep(rng.choice(FETCH_SECONDS) / server.speed)
                    server._document(self, unquote(url.path[1:]))

            def log_message(self, format: str, *args: Any) -> None: ...

        self._http = _Quiet((address, 0), Handler)
        root = f"http://{address}:{self._http.server_port}"
        self.feed, self.documents = f"{root}/registry/_changes", root

    def __enter__(self) -> NpmServer:
        threading.Thread(target=self._http.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *_: object) -> None:
        self.reachable.set()
        self._http.shutdown()
        self._http.server_close()

    def _feed(self, client: _Client, query: dict[str, list[str]]) -> None:
        if "descending" in query:
            self._send(client, 200, {"results": [{"seq": self.npm.head()}]}, "feed")
            return
        since = int(query["since"][0])
        page = self.npm.page(since, int(query["limit"][0]))
        lines = [
            {
                "seq": u.seq,
                "id": u.package,
                "changes": [{"rev": f"{u.rev}-{'0' * 32}"}],
                **({"deleted": True} if u.deleted else {}),
            }
            for u in page.updates
        ]
        self._send(client, 200, {"results": lines, "last_seq": page.last_seq}, "feed")
        self.pages.put((since, page))

    def _document(self, client: _Client, package: str) -> None:
        if self.busy is not None:
            headers = {"Retry-After": self.busy}
            self._send(client, 429, {"error": "too many requests"}, package, headers)
            return
        reply = self.npm.document(package)
        self._send(client, reply.status, reply.body, package)

    def _send(
        self,
        client: _Client,
        status: int,
        body: bytes | dict[str, Any],
        what: str,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.asked.append(Asked(client.came, time.time(), what, status))
        raw = body if isinstance(body, bytes) else orjson.dumps(body)
        client.send_response(status)
        for name, value in {**(headers or {}), "Content-Length": str(len(raw))}.items():
            client.send_header(name, value)
        client.end_headers()
        client.wfile.write(raw)
