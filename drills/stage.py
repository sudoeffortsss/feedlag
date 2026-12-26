"""The whole pipeline on this machine: the real programs, each in its own process, with npm played
by `npm_server.py`.

A keeper starts whatever has died again one second later. In the cloud that is Kubernetes' job.
"""

from __future__ import annotations

import os
import random
import signal
import socket
import sys
import threading
import time
from pathlib import Path

import boto3

from feedlag import local
from feedlag.config import Services, Settings
from feedlag.ports import State, Update

from .npm_server import NpmServer

HOLD = 180  # seconds a worker may keep an update before the queue gives it to somebody else
REAL = [sys.executable, "-m", "feedlag.cli"]
OURS = [sys.executable, "-m", "drills.programs"]


class Stage:
    def __init__(
        self,
        npm: NpmServer,
        home: Path,
        *,
        workers: int = 3,
        speed: float = 1.0,
        careless: bool = False,
        aws: bool = False,
    ) -> None:
        self.npm, self.home, self.speed = npm, home, speed
        self.many, self.careless, self.aws = workers, careless, aws
        self.programs: list[local.Program] = []
        self.down: set[str] = set()  # the keeper leaves these alone
        self._closing = threading.Event()

    def __enter__(self) -> Stage:
        try:
            self._start()
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_: object) -> None:
        self._closing.set()
        if hasattr(self, "_keeper"):
            self._keeper.join()
        for program in reversed(self.programs):  # the database last
            if program.alive:
                program.process.send_signal(signal.SIGCONT)
            program.stop()

    def _start(self) -> None:
        env = local.environment(self.home, local.start_database(self.home, self.programs))
        self.database = self.programs[0]
        if self.aws:
            env |= self._stand_in_for_aws()
        env |= {
            "FEEDLAG_NPM_FEED": self.npm.feed,
            "FEEDLAG_NPM_DOCUMENTS": self.npm.documents,
            "FEEDLAG_NPM_PER_SECOND": str(2 * self.speed),
            "FEEDLAG_SPEED": str(self.speed),
            "FEEDLAG_HOLD": str(max(1, round(HOLD / self.speed))),
        }
        self.services = Services(Settings.from_env(env))  # the same wiring the programs have
        self.ledger = self.services.ledger
        self.poller = self._run("poller", [*REAL, "poll"], env)
        while (position := self.ledger.load_position()) is None:
            time.sleep(0.05)
        self.began = position.began
        work = [*OURS, "careless"] if self.careless else [*REAL, "work"]
        self.workers = [self._run(f"worker-{n}", work, env) for n in range(1, self.many + 1)]
        self._keeper = threading.Thread(target=self._keep_going, daemon=True)
        self._keeper.start()

    def _run(self, name: str, command: list[str], env: dict[str, str]) -> local.Program:
        self.programs.append(local.Program(name, command, self.home, env))
        return self.programs[-1]

    def _keep_going(self) -> None:
        while not self._closing.wait(0.1):
            for program in self.programs:
                if program.name not in self.down and not program.alive:
                    if self._closing.wait(local.RESTART_AFTER):
                        return
                    program.start()

    def _stand_in_for_aws(self) -> dict[str, str]:
        from feedlag.adapters.aws import make_tables

        port = local.free_port()
        self._run("aws", [*OURS, "aws", str(port)], {})
        while True:
            try:
                socket.create_connection(("127.0.0.1", port), 1).close()
                break
            except OSError:
                time.sleep(0.05)
        os.environ |= {  # made-up keys and an address on this machine: real AWS is out of reach
            "AWS_ENDPOINT_URL": f"http://127.0.0.1:{port}",
            "AWS_DEFAULT_REGION": "us-east-1",
            "AWS_ACCESS_KEY_ID": "local",
            "AWS_SECRET_ACCESS_KEY": "local",
        }
        sqs, dynamo, s3 = boto3.client("sqs"), boto3.client("dynamodb"), boto3.client("s3")
        queue_url = make_tables(sqs, dynamo, s3, "drill")
        return {
            "FEEDLAG_QUEUE_URL": queue_url,
            "FEEDLAG_TABLE": "drill",
            "FEEDLAG_BUCKET": "drill",
        }

    # What a drill does, and wants to know

    def wait(self, seconds: float) -> None:
        """Seconds as the pipeline counts them: at speed 10 they pass ten times as fast."""
        time.sleep(seconds / self.speed)

    def held(self, alias: str = "") -> list[Update]:
        """What this worker, or anybody, has in its hands according to the ledger."""
        some = self.ledger.oldest(State.OPEN, 1_000)
        return [e.update for e in some if e.held_by and alias in ("", e.held_by)]

    def someone_busy(self, rng: random.Random) -> local.Program:
        """A worker that has an update in its hands right now, as far as the ledger knows."""
        while True:
            holding = {e.held_by for e in self.ledger.oldest(State.OPEN, 1_000)}
            if busy := [w for w in self.workers if w.alive and w.alias in holding]:
                return rng.choice(busy)
            time.sleep(0.005)

    def wait_until_done(self, at_most: float) -> None:
        """Until every update npm has shown us is done, or nobody is left who could finish it."""
        until, quiet = time.time() + at_most / self.speed, 0
        while time.time() < until:
            lines = self.npm.npm.page(self.began, 1_000_000).updates
            unseen = len(lines) - len(self.ledger.known(lines))
            if not unseen and not self.ledger.oldest(State.OPEN, 1_000):
                return  # asking for one would not do: it may be closed while we read it
            counts = self.services.queue.counts()
            quiet = 0 if unseen or counts.ready or counts.held else quiet + 1
            if quiet == 10:
                return  # updates still open and an empty queue: these will stay open for ever
            time.sleep(0.5)
