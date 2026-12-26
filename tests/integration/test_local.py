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

from .conftest import MONGOD


def wait_until(true: Callable[[], object], seconds: float = 30.0) -> None:
    until = time.time() + seconds
    while not true():
        assert time.time() < until, "it did not happen in time"
        time.sleep(0.05)


def processes(home: Path) -> dict[int, str]:
    """Those that belong to this folder: the database by its command line, ours by their starter."""
    listed = subprocess.run(["ps", "-axo", "pid=,ppid=,command="], capture_output=True, text=True)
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
    for name in ("FEEDLAG_NPM_FEED", "FEEDLAG_NPM_DOCUMENTS"):
        monkeypatch.setenv(name, "http://127.0.0.1:1")

    def go() -> subprocess.Popen[bytes]:
        (tmp_path / "env").unlink(missing_ok=True)
        command = [sys.executable, "-m", "feedlag.cli", "local", "--home", str(tmp_path)]
        started = subprocess.Popen(command, stdout=subprocess.DEVNULL)
        wait_until((tmp_path / "env").exists)
        wait_until(lambda: len(processes(tmp_path)) == 5)
        return started

    return go


def test_nothing_is_left_behind(
    start: Callable[[], subprocess.Popen[bytes]], tmp_path: Path
) -> None:
    ours = start()
    ours.send_signal(signal.SIGTERM)
    assert ours.wait(30) == 0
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
    assert ours.wait(30) == 0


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
    assert again.wait(30) == 0
    assert processes(tmp_path) == {}
