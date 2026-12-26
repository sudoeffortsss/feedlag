"""All of it on one machine with one command: a database, the poller and a few workers.

These are the programs that run in the cloud, each in its own process, so any of them can be killed
without the others noticing. Whatever ends is started again. Everything they know is in one folder,
so stopping this and starting it tomorrow goes on from the same place in the feed.
"""

from __future__ import annotations

import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pymongo import MongoClient
from pymongo.errors import OperationFailure

from .config import DISK

RESTART_AFTER = 1.0
FEED_REQUESTS = 0.25  # of the requests to npm, this many a second are kept for the feed


class Program:
    """One process of ours, with its own log."""

    def __init__(self, name: str, command: Sequence[str], home: Path, env: dict[str, str]) -> None:
        self.name, self.command, self.env = name, list(command), env
        self.log = home / "logs" / f"{name}.log"
        self.log.parent.mkdir(parents=True, exist_ok=True)
        self.lives = 0
        self.start()

    @property
    def alias(self) -> str:
        """Every life gets its own name, so the ledger can tell the dead one from the new one."""
        return f"{self.name}.{self.lives}"

    @property
    def alive(self) -> bool:
        return self.process.poll() is None

    def start(self) -> None:
        self.lives += 1
        env = {**os.environ, **self.env, "FEEDLAG_NAME": self.alias}
        with self.log.open("ab") as log:
            # In a group of its own, so that Ctrl-C reaches only us and we stop them in order.
            self.process = subprocess.Popen(
                self.command, env=env, stdout=log, stderr=log, start_new_session=True
            )

    def stop(self, patience: float = 30.0) -> None:
        if self.alive:
            self.process.terminate()
            try:
                self.process.wait(patience)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()


def run(home: Path, stop: Sequence[bool], *, workers: int, per_second: float) -> int:
    home.mkdir(parents=True, exist_ok=True)
    print(f"everything is in {home}, Ctrl-C stops it", flush=True)
    programs: list[Program] = []
    try:
        mongo = start_database(home, programs)
        env = environment(home, mongo)
        ours = [sys.executable, "-m", "feedlag.cli"]
        slow = {"FEEDLAG_NPM_PER_SECOND": str(FEED_REQUESTS)}
        programs.append(Program("poller", [*ours, "poll"], home, env | slow))
        share = {"FEEDLAG_NPM_PER_SECOND": str((per_second - FEED_REQUESTS) / workers)}
        for n in range(1, workers + 1):
            programs.append(Program(f"worker-{n}", [*ours, "work"], home, env | share))
        (home / "env").write_text("".join(f"export {k}='{v}'\n" for k, v in env.items()))
        while not stop:
            for program in programs:
                if not program.alive:
                    print(f"{program.alias} ended, starting it again", flush=True)
                    time.sleep(RESTART_AFTER)
                    program.start()
            time.sleep(0.5)
    finally:
        for program in reversed(programs):  # the database last
            program.stop()
    print("stopped", flush=True)
    return 0


def environment(home: Path, mongo: str) -> dict[str, str]:
    key = home / "people.key"
    if not key.exists():
        # People's names are stored as marks made with this key. A new key would make every
        # publisher look like somebody new, so it stays with the data.
        key.touch(mode=0o600)
        key.write_text(secrets.token_hex(32))
    return {
        "FEEDLAG_QUEUE_URL": f"{DISK}{home}",
        "FEEDLAG_TABLE": f"{DISK}{home}",
        "FEEDLAG_BUCKET": f"{DISK}{home}",
        "FEEDLAG_MONGO_URI": mongo,
        "FEEDLAG_PEOPLE_KEY": key.read_text(),
    }


def start_database(home: Path, programs: list[Program]) -> str:
    mongod = os.environ.get("MONGOD") or shutil.which("mongod")
    if mongod is None:
        raise SystemExit("mongod is not installed; on a Mac: brew install mongodb-community")
    data, port = home / "records", free_port()
    data.mkdir(exist_ok=True)
    command = [mongod, "--dbpath", str(data), "--port", str(port), "--bind_ip", "127.0.0.1"]
    # One member is enough here, but a write that waits for a majority needs a replica set.
    command += ["--quiet", "--replSet", "rs0", "--wiredTigerCacheSizeGB", "0.25"]
    programs.append(Program("database", command, home, {}))
    uri = f"mongodb://127.0.0.1:{port}/?directConnection=true"
    client: MongoClient[dict[str, Any]] = MongoClient(uri, serverSelectionTimeoutMS=30_000)
    member = {"_id": "rs0", "members": [{"_id": 0, "host": f"127.0.0.1:{port}"}]}
    try:
        client.admin.command("replSetInitiate", member)
    except OperationFailure:  # it was set up before, on another port
        old = client.admin.command("replSetGetConfig")["config"]
        again = old | {"version": old["version"] + 1, "members": member["members"]}
        client.admin.command("replSetReconfig", again, force=True)
    while not client.admin.command("hello").get("isWritablePrimary"):
        time.sleep(0.05)
    client.close()
    return uri


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
