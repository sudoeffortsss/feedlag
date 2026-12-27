"""All of it on one machine with one command: a database, the poller and a few workers.

These are the programs that run in the cloud, each in its own process, so any of them can be killed
without the others noticing. Whatever ends is started again. Everything they know is in one folder,
so stopping this and starting it tomorrow goes on from the same place in the feed. If this program
itself is killed, the others notice and stop on their own. Only the database does not. The next
start stops it.
"""

from __future__ import annotations

import fcntl
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pymongo import MongoClient
from pymongo.errors import AutoReconnect, OperationFailure

from .config import DISK

RESTART_AFTER, AT_MOST, SHORT_LIFE = 1.0, 60.0, 10.0
FIRST_CHECK, CHECK_EVERY = 900.0, 3_600.0
STARTER = "FEEDLAG_STARTER"  # the process that keeps this one running
FEED_REQUESTS = 0.25  # of the requests to npm, this many a second are kept for the feed
PORT_PATIENCE = 10.0  # seconds
DATABASE_PATIENCE = 300.0  # as long as it is alive; on a very busy machine a minute is not enough


class Program:
    """One process of ours, with its own log."""

    def __init__(self, name: str, command: Sequence[str], home: Path, env: dict[str, str]) -> None:
        self.name, self.command, self.env = name, list(command), env
        self.log = home / "logs" / f"{name}.log"
        self.log.parent.mkdir(parents=True, exist_ok=True)
        self.lives, self._short_lives = 0, 0
        self._start_at: float | None = None
        self.start()

    @property
    def alias(self) -> str:
        """Every life gets its own name, so the ledger can tell the dead one from the new one."""
        return f"{self.name}.{self.lives}"

    @property
    def alive(self) -> bool:
        return self.process.poll() is None

    def keep_going(self) -> None:
        """Start it again if it has ended. The more often it ends right away, the longer we wait."""
        if self.alive:
            return
        now = time.monotonic()
        if self._start_at is None:
            self._short_lives = self._short_lives + 1 if now - self._born < SHORT_LIFE else 0
            wait = min(AT_MOST, RESTART_AFTER * 2**self._short_lives)
            self._start_at = now + wait
            print(
                f"{self.alias} ended, starting it again in {wait:.0f} s, see {self.log}", flush=True
            )
        elif now >= self._start_at:
            self.start()

    def start(self) -> None:
        self._born, self._start_at = time.monotonic(), None
        self.lives += 1
        env = {**os.environ, **self.env, "FEEDLAG_NAME": self.alias, STARTER: str(os.getpid())}
        with self.log.open("ab") as log:
            # In a group of its own, so that Ctrl-C reaches only us and we stop them in order.
            self.process = subprocess.Popen(
                self.command, env=env, stdout=log, stderr=log, start_new_session=True
            )

    def stop(self, patience: float = 30.0) -> None:
        if self.alive:
            self.process.terminate()  # a second time does no harm
            try:
                self.process.wait(patience)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()


def run(home: Path, stop: Sequence[bool], *, workers: int, per_second: float, port: int) -> int:
    home.mkdir(parents=True, exist_ok=True)
    in_use = (home / "in-use").open("w")  # the lock goes when this process does, however it ends
    try:
        fcntl.flock(in_use, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise SystemExit(f"{home} is in use by another feedlag local") from None
    _wait_for(port)
    print(f"everything is in {home}, Ctrl-C stops it", flush=True)
    programs: list[Program] = []
    check: Program | None = None
    try:
        mongo = start_database(home, programs)
        env = environment(home, mongo)
        ours = [sys.executable, "-m", "feedlag.cli"]
        slow = {"FEEDLAG_NPM_PER_SECOND": str(FEED_REQUESTS)}
        programs.append(Program("poller", [*ours, "poll"], home, env | slow))
        share = {"FEEDLAG_NPM_PER_SECOND": str((per_second - FEED_REQUESTS) / workers)}
        for n in range(1, workers + 1):
            programs.append(Program(f"worker-{n}", [*ours, "work"], home, env | share))
        programs.append(
            Program("status", [*ours, "status"], home, env | {"FEEDLAG_STATUS_PORT": str(port)})
        )
        _write_private(home / "env", "".join(f"export {k}='{v}'\n" for k, v in env.items()))
        print(f"the status page is at http://127.0.0.1:{port}", flush=True)
        check_at = time.monotonic() + FIRST_CHECK
        while not stop:
            if time.monotonic() >= check_at:
                check = Program("check", [*ours, "check"], home, env | slow)
                check_at += CHECK_EVERY
            for program in programs:
                program.keep_going()
            time.sleep(0.25)
    finally:
        database, others = programs[:1], [*programs[1:], *([check] if check else [])]
        for program in others:  # all of them at once, each may still have something in its hands
            if program.alive:
                program.process.terminate()
        for program in [*others, *database]:
            program.stop()
    print("stopped", flush=True)
    return 0


def stop_with_the_starter(stop: list[bool]) -> None:
    """If the one who started us is gone, nobody can stop us, and we would ask npm for ever."""
    starter = os.environ.get(STARTER)
    if starter is None:
        return

    def watch() -> None:
        while os.getppid() == int(starter):
            time.sleep(1)
        stop.append(True)

    threading.Thread(target=watch, daemon=True).start()


def environment(home: Path, mongo: str) -> dict[str, str]:
    key = home / "people.key"
    if not key.exists():
        # People's names are stored as marks made with this key. A new key would make every
        # publisher look like somebody new, so it stays with the data.
        _write_private(key, secrets.token_hex(32))
    return {
        "FEEDLAG_QUEUE_URL": f"{DISK}{home}",
        "FEEDLAG_TABLE": f"{DISK}{home}",
        "FEEDLAG_BUCKET": f"{DISK}{home}",
        "FEEDLAG_MONGO_URI": mongo,
        "FEEDLAG_PEOPLE_KEY": key.read_text(),
    }


def _write_private(path: Path, text: str) -> None:
    path.touch(mode=0o600)
    path.chmod(0o600)
    path.write_text(text)


def _wait_for(port: int) -> None:
    """If the last starter was killed, its page has the port until it notices, a second or two."""
    give_up, said = time.monotonic() + PORT_PATIENCE, False
    while True:
        with socket.socket() as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", port))
                return
            except OSError:
                if time.monotonic() > give_up:
                    raise SystemExit(f"port {port} is taken, choose one with --port") from None
        if not said:
            print(f"port {port} is taken, waiting {PORT_PATIENCE:.0f} s for it", flush=True)
            said = True
        time.sleep(0.2)


def start_database(home: Path, programs: list[Program]) -> str:
    mongod = os.environ.get("MONGOD") or shutil.which("mongod")
    if mongod is None:
        raise SystemExit("mongod is not installed; on a Mac: brew install mongodb-community")
    data, port = home / "records", free_port()
    data.mkdir(exist_ok=True)
    _stop_leftover(data)
    command = [mongod, "--dbpath", str(data), "--port", str(port), "--bind_ip", "127.0.0.1"]
    # One member is enough here, but a write that waits for a majority needs a replica set.
    command += ["--quiet", "--replSet", "rs0", "--wiredTigerCacheSizeGB", "0.25"]
    database = Program("database", command, home, {})
    programs.append(database)
    uri = f"mongodb://127.0.0.1:{port}/?directConnection=true"
    client: MongoClient[dict[str, Any]] = MongoClient(uri, serverSelectionTimeoutMS=1_000)
    ready, give_up = False, time.monotonic() + DATABASE_PATIENCE
    while not ready:
        if not database.alive and database.lives < 3:
            # One from before had only just begun when we looked for it. By now it has said so.
            _stop_leftover(data)
            database.start()
        try:
            ready = _takes_writes(client, f"127.0.0.1:{port}")
        except (AutoReconnect, OperationFailure):
            # Not there yet. Or it woke up on another port than last time: then it hangs up on
            # everybody once, a moment after it has begun to listen.
            if (database.lives == 3 and not database.alive) or time.monotonic() > give_up:
                raise SystemExit(f"the database did not start, {database.log} says why") from None
        time.sleep(0.05)
    client.close()
    return uri


def _takes_writes(client: MongoClient[dict[str, Any]], address: str) -> bool:
    """Make it a replica set of one at this address, whatever it was before, and see if it is up."""
    members = [{"_id": 0, "host": address}]
    try:
        client.admin.command("replSetInitiate", {"_id": "rs0", "members": members})
    except OperationFailure:  # it has been one before
        config = client.admin.command("replSetGetConfig")["config"]
        if config["members"][0]["host"] != address:
            again = config | {"version": config["version"] + 1, "members": members}
            client.admin.command("replSetReconfig", again, force=True)
    return bool(client.admin.command("hello").get("isWritablePrimary"))


def _stop_leftover(data: Path) -> None:
    """A database from before can still be there if its starter was killed. Its lock file has the
    process id. Ids are used again, so make sure that it really is our database.
    """
    lock = data / "mongod.lock"
    pid = lock.read_text().strip() if lock.exists() else ""
    if not pid.isdigit():
        return
    asked = ["ps", "-wwo", "command=", "-p", pid]  # -ww: all of it, however narrow the terminal
    if str(data) not in subprocess.run(asked, capture_output=True, text=True).stdout:
        return
    os.kill(int(pid), signal.SIGTERM)
    while subprocess.run(asked, capture_output=True).returncode == 0:
        time.sleep(0.1)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
