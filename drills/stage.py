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
from dataclasses import dataclass
from pathlib import Path

import boto3

from feedlag import local
from feedlag.config import Services, Settings
from feedlag.ports import State, Update

from .npm_server import NpmServer

HOLD = 180  # seconds a worker may keep an update before the queue gives it to somebody else
SILENCE = 10  # seconds without a sign of life before our own scheduler does
REAL = [sys.executable, "-m", "feedlag.cli"]
OURS = [sys.executable, "-m", "drills.programs"]


@dataclass(frozen=True)
class Setup:
    """What is running while we break it."""

    workers: int = 3
    speed: float = 1.0
    bad: str = ""  # "careless" or "hasty": use a worker that must fail
    aws: bool = False  # the queue and the ledger on a stand-in for AWS, not in files here
    scheduler: Path | None = None  # our own scheduler in place of the queue
    tape: Path | None = None  # recorded npm traffic in place of the made-up kind

    @property
    def patience(self) -> int:
        """Seconds until the update of a silent worker goes to somebody else."""
        return SILENCE if self.scheduler else HOLD

    def __str__(self) -> str:
        workers = f"{self.workers} {self.bad} workers".replace("  ", " ")
        queue = "our scheduler" if self.scheduler else "SQS (stand-in)" if self.aws else "a file"
        ledger = "DynamoDB (stand-in)" if self.aws else "a file"
        npm = "recorded" if self.tape else "made up"
        return f"{workers}, queue: {queue}, ledger: {ledger}, npm: {npm}"


class Stage:
    def __init__(self, npm: NpmServer, home: Path, setup: Setup) -> None:
        self.npm, self.home, self.setup = npm, home, setup
        self.programs: list[local.Program] = []
        self.scheduler: local.Program | None = None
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
        speed = self.setup.speed
        if self.setup.aws:
            env |= self._stand_in_for_aws()
        if self.setup.scheduler:
            env |= self._our_scheduler(self.setup.scheduler)
        env |= {
            "FEEDLAG_NPM_FEED": self.npm.feed,
            "FEEDLAG_NPM_DOCUMENTS": self.npm.documents,
            "FEEDLAG_NPM_PER_SECOND": str(2 * speed),
            "FEEDLAG_SPEED": str(speed),
            "FEEDLAG_HOLD": str(max(1, round(HOLD / speed))),
        }
        # The same wiring the programs have, only the judge need not be polite to a made-up npm.
        self.services = Services(Settings.from_env(env | {"FEEDLAG_NPM_PER_SECOND": "1000"}))
        self.ledger = self.services.ledger
        self.poller = self._run("poller", [*REAL, "poll"], env)
        while (position := self.ledger.load_position()) is None:
            if not self.poller.alive:
                raise RuntimeError(f"the poller ended before it had begun, see {self.poller.log}")
            time.sleep(0.05)
        self.began = position.began
        work = [*OURS, self.setup.bad] if self.setup.bad else [*REAL, "work"]
        names = [f"worker-{n}" for n in range(1, self.setup.workers + 1)]
        self.workers = [self._run(name, work, env) for name in names]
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

    def _our_scheduler(self, binary: Path) -> dict[str, str]:
        port = local.free_port()
        command = [
            str(binary.resolve())
        ]  # "./x" as a Path loses its dot, and is looked for in PATH
        command += [f"--listen=127.0.0.1:{port}", f"--journal={self.home}/journal"]
        command += [f"--silence_ms={round(SILENCE * 1000 / self.setup.speed)}"]
        command += [f"--hold_ms={round(HOLD * 1000 / self.setup.speed)}"]
        self.scheduler = self._run("scheduler", command, {})
        _wait_for(port)
        return {"FEEDLAG_QUEUE_URL": f"scheduler://127.0.0.1:{port}"}

    def _stand_in_for_aws(self) -> dict[str, str]:
        from feedlag.adapters.aws import make_tables

        port = local.free_port()
        self._run("aws", [*OURS, "aws", str(port)], {})
        _wait_for(port)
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
        time.sleep(seconds / self.setup.speed)

    def held(self, alias: str = "") -> list[Update]:
        """What this worker, or anybody, has in its hands according to the ledger."""
        some = self.ledger.oldest(State.OPEN, 1_000)
        return [e.update for e in some if e.held_by and alias in ("", e.held_by)]

    def someone_busy(self, rng: random.Random) -> local.Program:
        """A worker that has an update in its hands right now, as far as the ledger knows."""
        until = time.time() + 600 / self.setup.speed
        while time.time() < until:
            holding = {e.held_by for e in self.ledger.oldest(State.OPEN, 1_000)}
            if busy := [w for w in self.workers if w.alive and w.alias in holding]:
                return rng.choice(busy)
            time.sleep(0.005)
        raise RuntimeError("nobody has had an update in ten minutes, is the traffic over?")

    def wait_until_done(self, at_most: float) -> None:
        """Until every update npm has shown us is done, or nobody is left who could finish it."""
        until, quiet = time.time() + at_most / self.setup.speed, 0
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


def _wait_for(port: int) -> None:
    while True:
        try:
            socket.create_connection(("127.0.0.1", port), 1).close()
            return
        except OSError:
            time.sleep(0.05)
