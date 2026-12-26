"""The commands a person types, against a folder with a small ledger in it."""

import signal
import socket
import sys
import threading
import time
from collections.abc import Iterator
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import orjson
import pytest
from pymongo.errors import AutoReconnect, OperationFailure, ServerSelectionTimeoutError

from feedlag import cli, local
from feedlag.adapters.disk import DiskLedger, DiskQueue, DiskRaw
from feedlag.config import Services, Settings
from feedlag.core.record import taken_down
from feedlag.ports import State, Update

NOW = 1_800_000_000.0
STUCK = Update("left-pad", 5, 1_005, False, NOW)


@pytest.fixture(autouse=True)
def leave_the_signals_alone() -> Iterator[None]:
    before = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    yield
    for s, handler in before.items():
        signal.signal(s, handler)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name, value in local.environment(tmp_path, "mongodb://127.0.0.1:1").items():
        monkeypatch.setenv(name, value)
    ledger = DiskLedger(tmp_path)
    ledger.announce(STUCK, NOW + 20)
    ledger.start(STUCK, "worker-1", NOW + 20)
    ledger.note(STUCK, "missing: 404 but the feed does not say deleted", NOW + 20, NOW + 80)
    ledger.settle(STUCK, State.PARKED, NOW + 80, got_rev=None, reason="missing 16 times")
    return tmp_path


def test_what_was_set_aside(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["parked"]) == 0
    assert capsys.readouterr().out == "left-pad\t5\tmissing 16 times\n"


def test_the_story_of_one_package(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["story", "left-pad"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "left-pad revision 5: parked",
        "  2027-01-15 08:00:00Z     +0.0 s  seen in the feed",
        "  2027-01-15 08:00:20Z    +20.0 s  missing: 404 but the feed does not say deleted",
        "  2027-01-15 08:01:20Z    +80.0 s  parked: missing 16 times",
    ]


def test_what_was_kept_of_one_package(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    raw = DiskRaw(home)
    for rev in (10, 9):  # a slow worker may be the last to write
        raw.keep_record(STUCK, taken_down("left-pad", rev, int(NOW)))
    raw.keep_record(STUCK, taken_down("right-pad", 3, int(NOW)))
    assert cli.main(["kept", "left-pad"]) == 0
    said = [orjson.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert said == [taken_down("left-pad", rev, int(NOW)) for rev in (9, 10)]


def test_putting_one_back(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["retry", "left-pad", "5"]) == 0
    entry = DiskLedger(home).find("left-pad", 5)
    assert entry is not None
    assert (entry.state, DiskQueue(home).counts().held) == (State.OPEN, 1)
    assert cli.main(["retry", "left-pad", "5"]) == 1  # it is not parked any more
    assert cli.main(["retry", "nobody", "1"]) == 1
    assert "nobody 1 needs no help" in capsys.readouterr().err
    assert DiskQueue(home).counts().held == 1


def test_an_update_that_the_queue_has_lost(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Its line stays open and no message will ever come for it."""
    ledger, hour_ago = DiskLedger(home), time.time() - 3_600
    for package, due in (("lost", hour_ago + 20), ("waiting", time.time() + 60)):
        ledger.announce(Update(package, 7, 1_007, False, hour_ago), due)
    cli.main(["parked"])
    assert [line.split("\t")[0] for line in capsys.readouterr().out.splitlines()] == [
        "left-pad",
        "lost",
    ]
    assert cli.main(["retry", "waiting", "7"]) == 1
    assert cli.main(["retry", "lost", "7"]) == 0
    assert cli.main(["retry", "lost", "7"]) == 1  # one message for it is enough
    assert DiskQueue(home).counts().held == 1
    entry = ledger.find("lost", 7)
    assert entry is not None
    assert (entry.state, entry.log[-1][1]) == (State.OPEN, "put back by hand")


def test_a_missing_setting_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("QUEUE_URL", "TABLE", "BUCKET", "MONGO_URI", "PEOPLE_KEY"):
        monkeypatch.delenv(f"FEEDLAG_{name}", raising=False)
    monkeypatch.setenv("FEEDLAG_TABLE", "disk:/nowhere")
    with pytest.raises(SystemExit, match="FEEDLAG_QUEUE_URL, FEEDLAG_BUCKET"):
        cli.main(["parked"])


@pytest.mark.parametrize("per_second", ["0.25", "0", "-1"])
def test_too_few_requests_for_the_feed_alone(
    per_second: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit):
        cli.main(["local", "--home", str(tmp_path), "--per-second", per_second])
    assert "must be more than 0.25" in capsys.readouterr().err


def test_a_check_can_be_interrupted(home: Path) -> None:
    """Only the programs that run for ever stop politely. Ctrl-C ends the others on the spot."""
    before = signal.getsignal(signal.SIGINT)
    cli.main(["parked"])
    assert signal.getsignal(signal.SIGINT) is before


def test_a_database_that_does_not_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MONGOD", "/usr/bin/false")

    class Nobody:
        def __init__(self, *_: object, **__: object) -> None:
            self.admin = self

        def command(self, *_: object) -> None:
            raise ServerSelectionTimeoutError

    monkeypatch.setattr(local, "MongoClient", Nobody)
    with pytest.raises(SystemExit, match=r"did not start, .*database\.log says why"):
        cli.main(["local", "--home", str(tmp_path), "--port", str(local.free_port())])


def test_a_database_that_hangs_up_on_us(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """It does that once when it wakes up on another port, whatever we are asking at that moment.

    Before that, the first one ends at once: a database from before still has the folder.
    """
    mongod = tmp_path / "mongod"
    mongod.write_text(
        f"#!/bin/sh\ncd {tmp_path}; mkdir once 2>/dev/null && exit 1; exec sleep 60\n"
    )
    mongod.chmod(0o700)
    monkeypatch.setenv("MONGOD", str(mongod))
    asked: list[str] = []

    class Restless:
        def __init__(self, *_: object, **__: object) -> None:
            self.admin, self.host = self, "127.0.0.1:1"

        def command(self, name: str, config: Any = None, **_: object) -> Any:
            if not (tmp_path / "once").exists() or programs[0].lives == 1:
                raise ServerSelectionTimeoutError
            asked.append(name)
            if asked.count(name) == 1:
                raise AutoReconnect("connection closed")
            match name:
                case "replSetInitiate":
                    raise OperationFailure("already initialized")
                case "replSetReconfig":
                    assert config["version"] == 4
                    self.host = config["members"][0]["host"]
            old = {"version": 3, "members": [{"host": self.host}]}
            return {"config": old, "isWritablePrimary": True}

        def close(self) -> None: ...

    monkeypatch.setattr(local, "MongoClient", Restless)
    programs: list[local.Program] = []
    port = local.start_database(tmp_path, programs).split(":")[2].split("/")[0]
    programs[0].stop()
    assert port in programs[0].command
    assert programs[0].lives == 2
    assert asked.count("replSetReconfig") == 2


def test_a_port_that_is_free_in_a_moment(capsys: pytest.CaptureFixture[str]) -> None:
    """After a kill -9 the old page is still there for a second or two."""
    other = socket.socket()
    other.bind(("127.0.0.1", 0))
    other.listen()
    threading.Timer(0.5, other.close).start()
    port = other.getsockname()[1]
    local._wait_for(port)
    assert capsys.readouterr().out == f"port {port} is taken, waiting 10 s for it\n"


def test_a_taken_port_is_said_before_anything_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(local, "PORT_PATIENCE", 0.3)
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen()
        port = other.getsockname()[1]
        with pytest.raises(SystemExit, match=f"port {port} is taken"):
            cli.main(["local", "--home", str(tmp_path), "--port", str(port)])
    assert not (tmp_path / "records").exists()


def test_what_ends_right_away_is_started_less_and_less_often(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    now = [1_000.0]
    monkeypatch.setattr(local, "time", SimpleNamespace(monotonic=lambda: now[0]))
    program = local.Program("broken", [sys.executable, "-c", "pass"], tmp_path, {})
    started = [now[0]]
    while len(started) < 9:
        program.process.wait()
        lives = program.lives
        program.keep_going()
        now[0] += 0.5
        if program.lives > lives:
            started.append(now[0])
    waits = [round(b - a) for a, b in pairwise(started)]
    assert waits[:4] == [2, 4, 8, 16]
    assert max(waits) <= 61
    assert "broken.1 ended, starting it again in 2 s" in capsys.readouterr().out


def test_the_key_for_peoples_marks_is_made_once(tmp_path: Path) -> None:
    """With a new key every publisher would look like somebody new."""
    first, second = (local.environment(tmp_path, "mongodb://x") for _ in range(2))
    assert first == second
    assert (tmp_path / "people.key").stat().st_mode & 0o777 == 0o600


def test_a_folder_in_place_of_the_cloud_loads_nothing_from_aws(home: Path) -> None:
    services = Services(Settings.from_env())
    assert isinstance(services.queue, DiskQueue)
    assert isinstance(services.ledger, DiskLedger)
    assert services.queue.hold == 180
