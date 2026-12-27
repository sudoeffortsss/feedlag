"""`feedlag local` as real processes. npm is an address where nobody answers: this is about who
starts, who stops, and what is left behind."""

import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from feedlag.local import free_port

from .conftest import MONGOD

PATIENCE = 120.0  # seconds; nothing here takes three, but a machine can have other things to do


def wait_until(true: Callable[[], object], seen: Callable[[], object] = str) -> None:
    until = time.time() + PATIENCE
    while not true():
        assert time.time() < until, f"it did not happen in time {seen()}"
        time.sleep(0.05)


def as_if_typed_by_a_person() -> None:
    """What a shell starts in the background ignores Ctrl-C, and so does everything below it."""
    for sent in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sent, signal.SIG_DFL)


def processes(home: Path) -> dict[int, str]:
    """Those that belong to this folder: the database by its command line, ours by their starter."""
    ask = ["ps", "-axwwo", "pid=,ppid=,command="]
    listed = subprocess.run(ask, capture_output=True, text=True, check=True)
    rows = [line.split(None, 2) for line in listed.stdout.splitlines()]
    top = {int(pid) for pid, _, command in rows if f"local --home {home}" in command}
    return {
        int(pid): command
        for pid, ppid, command in rows
        if int(pid) in top or int(ppid) in top or f"--dbpath {home}" in command
    }


@pytest.fixture
def start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[], subprocess.Popen[bytes]]:
    if not Path(MONGOD).exists():
        pytest.skip("no mongod on this machine")
    monkeypatch.setenv("MONGOD", MONGOD)
    monkeypatch.setenv("COLUMNS", "80")  # on Linux, ps cuts off what is wider, unless told not to
    for name in ("FEEDLAG_NPM_FEED", "FEEDLAG_NPM_DOCUMENTS"):
        monkeypatch.setenv(name, "http://127.0.0.1:1")

    def go() -> subprocess.Popen[bytes]:
        (tmp_path / "env").unlink(missing_ok=True)
        command = [sys.executable, "-m", "feedlag.cli", "local", "--home", str(tmp_path)]
        command += ["--port", str(free_port())]
        with (tmp_path / "said").open("a") as said:
            started = subprocess.Popen(
                command, stdout=said, stderr=said, preexec_fn=as_if_typed_by_a_person
            )
        wait_until((tmp_path / "env").exists)
        wait_until(lambda: len(processes(tmp_path)) == 6, seen=lambda: processes(tmp_path))
        return started

    return go


@pytest.mark.parametrize("sent", [signal.SIGTERM, signal.SIGHUP], ids=["told", "window closed"])
def test_nothing_is_left_behind(
    start: Callable[[], subprocess.Popen[bytes]], tmp_path: Path, sent: signal.Signals
) -> None:
    ours = start()
    assert (tmp_path / "env").stat().st_mode & 0o777 == 0o600  # it has the key for people's marks
    again = [sys.executable, "-m", "feedlag.cli", "local", "--home", str(tmp_path)]
    refused = subprocess.run(again, capture_output=True, text=True)
    assert refused.returncode == 1
    assert "in use by another feedlag local" in refused.stderr
    ours.send_signal(sent)
    assert ours.wait(PATIENCE) == 0, (tmp_path / "said").read_text()
    assert processes(tmp_path) == {}


def test_what_ends_is_started_again(
    start: Callable[[], subprocess.Popen[bytes]], tmp_path: Path
) -> None:
    ours = start()
    before = processes(tmp_path)
    [poller] = [pid for pid, command in before.items() if command.endswith("feedlag.cli poll")]
    os.kill(poller, signal.SIGKILL)
    wait_until(lambda: len(processes(tmp_path).keys() - before.keys()) == 1)
    ours.send_signal(signal.SIGINT)
    assert ours.wait(PATIENCE) == 0, (tmp_path / "said").read_text()


def test_the_starter_itself_is_killed(
    start: Callable[[], subprocess.Popen[bytes]], tmp_path: Path
) -> None:
    ours = start()
    before = {p for p, command in processes(tmp_path).items() if "feedlag.cli" in command}
    ours.kill()
    ours.wait()

    def gone() -> bool:
        listed = subprocess.run(["ps", "-axo", "pid="], capture_output=True, text=True).stdout
        return not before & {int(pid) for pid in listed.split()}

    wait_until(gone)
    again = start()  # the old database is still there and has to go first
    assert len([c for c in processes(tmp_path).values() if "--dbpath" in c]) == 1
    again.terminate()
    assert again.wait(PATIENCE) == 0, (tmp_path / "said").read_text()
    assert processes(tmp_path) == {}
