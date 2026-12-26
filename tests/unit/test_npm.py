"""How we talk to npm: evenly, and not at all once it asks for a break."""

import json
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from feedlag import metrics
from feedlag.adapters.npm import FeedUnavailable, Pace, PublicNpm
from feedlag.ports import Reply


class Server:
    """Says what `answers` says, and remembers when it was asked."""

    def __init__(self) -> None:
        self.answers: dict[str, tuple[int, dict[str, str], Any]] = {}
        self.asked: list[tuple[float, str]] = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                server.asked.append((time.monotonic(), self.path))
                what = "feed" if self.path.startswith("/feed") else "document"
                status, headers, body = server.answers[what]
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body if isinstance(body, bytes) else json.dumps(body).encode())

            def log_message(self, format: str, *args: Any) -> None: ...

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}"


@pytest.fixture
def server() -> Iterator[Server]:
    made = Server()
    threading.Thread(target=made.http.serve_forever, daemon=True).start()
    yield made
    made.http.shutdown()
    made.http.server_close()


def client(server: Server, per_second: float = 1_000) -> PublicNpm:
    return PublicNpm(f"{server.url}/feed", server.url, per_second=per_second)


def test_turns_are_evenly_spaced_across_threads() -> None:
    pace, turns = Pace(100), list[float]()

    def one(_: int) -> None:
        pace.wait()
        turns.append(time.monotonic())

    started = time.monotonic()
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(one, range(21)))
    assert max(turns) - started >= 0.2  # 20 gaps of a hundredth of a second
    assert pace.turns == 21


@pytest.mark.parametrize("wrong", [0, -0.025])
def test_never_or_less_than_never_is_not_a_pace(wrong: float) -> None:
    with pytest.raises(ValueError, match="is not a pace"):
        Pace(wrong)


def test_those_already_in_line_hear_about_the_break_too(server: Server) -> None:
    """Eight threads are waiting for their turn when the first one is told to stop."""
    server.answers["document"] = (429, {"Retry-After": "60"}, {})
    npm = client(server, per_second=5)
    with ThreadPoolExecutor(8) as pool:
        replies = list(pool.map(npm.document, [f"p{n}" for n in range(8)]))
    assert {r.status for r in replies} == {429}
    assert len(server.asked) == 1
    later = npm.document("later")
    assert (later.status, later.body) == (429, b"")
    assert 50 < int(later.retry_after or 0) <= 60  # some seconds may have gone by on a slow machine
    assert len(server.asked) == 1


def test_the_feed_gets_its_break_and_the_documents_do_not_notice(server: Server) -> None:
    server.answers = {"feed": (429, {}, {}), "document": (200, {}, b"{}")}
    npm = client(server)
    for _ in range(3):
        with pytest.raises(FeedUnavailable, match="status 429"):
            npm.page(5, 10)
    assert npm.document("p").status == 200
    assert [path for _, path in server.asked] == ["/feed?since=5&limit=10", "/p"]


def test_a_line_that_makes_no_sense_does_not_hold_up_the_page(
    server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    good = {"seq": 7, "id": "@scope/p", "changes": [{"rev": "3-a"}], "deleted": True}
    bad = [{"seq": 5, "id": "x"}, {"seq": 6, "id": "y", "changes": []}, None]
    server.answers["feed"] = (200, {}, {"results": [*bad, good], "last_seq": "7"})
    before = metrics.UNREADABLE._value.get()
    page = client(server).page(4, 10)
    assert [(u.package, u.rev, u.seq, u.deleted) for u in page.updates] == [
        ("@scope/p", 3, 7, True)
    ]
    assert page.last_seq == 7
    assert metrics.UNREADABLE._value.get() - before == 3
    assert len(caplog.records) == 3


def test_half_a_page_is_no_page(server: Server) -> None:
    server.answers["feed"] = (200, {}, b'{"results": [{"seq": 7, "id": "p", "chan')
    with pytest.raises(FeedUnavailable, match="cut short"):
        client(server).page(4, 10)


def test_a_name_with_a_slash_is_one_name(server: Server) -> None:
    server.answers["document"] = (200, {}, b"{}")
    client(server).document("@scope/p")
    assert server.asked[0][1] == "/@scope%2Fp"


def test_nobody_answers() -> None:
    npm = PublicNpm("http://127.0.0.1:1/feed", "http://127.0.0.1:1")
    assert npm.document("p") == Reply(0)
    with pytest.raises(FeedUnavailable):
        npm.head()
