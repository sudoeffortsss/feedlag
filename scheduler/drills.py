"""Break it on purpose, again and again, and count what is missing afterwards.

    python -m scheduler.drills worker 20      kill -9 a worker that has a job
    python -m scheduler.drills frozen 20      stop a worker for 30 seconds, then let it go on
    python -m scheduler.drills scheduler 20   kill -9 the scheduler and leave half a record behind
    python -m scheduler.drills npm 20         npm tells one worker to wait for 60 seconds

Four workers, an npm that takes half a second to answer, and five new jobs a second all the time. In
the last drill it is one new job a second and at most ten questions, because without a limit all
four workers would ask in the same instant. In real use there always is one.
Two books are compared at the end: what the workers wrote down, and the scheduler's own journal.
"""

from __future__ import annotations

import json
import logging
import random
import statistics
import struct
import sys
import tempfile
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from feedlag.adapters.scheduler import SchedulerQueue
from feedlag.ports import Update

from .processes import Process, Scheduler, worker

FROZEN_FOR, BREAK = 30.0, 60
THROUGH = ("finished", "no longer had")  # the worker got to the end of the job
PUT, DONE = 1, 5  # kinds of change, see src/change.h


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        """A worker that is killed hangs up in the middle of an answer. That is the plan."""


class Npm:
    def __init__(self) -> None:
        self.asked: list[float] = []  # when each question came in
        self.wants_a_break, self.said_so_at = False, 0.0
        npm = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                npm.asked.append(time.time())
                enough, npm.wants_a_break = npm.wants_a_break, False
                if not enough:
                    time.sleep(0.5)
                self.send_response(429 if enough else 200)
                if enough:
                    self.send_header("Retry-After", str(BREAK))
                self.send_header("Content-Length", "0")
                self.end_headers()
                if enough:
                    npm.said_so_at = time.time()

            def log_message(self, format: str, *args: Any) -> None: ...

        self.server = Server(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.address = f"http://127.0.0.1:{self.server.server_port}"


class Stage:
    def __init__(self, home: Path, every: float = 0.2, per_second: float = 0) -> None:
        self.npm, self.log, self.rng, self.every = Npm(), home / "log", random.Random(1), every
        self.log.touch()
        self.scheduler = Scheduler(home, per_second=per_second)
        self.workers: dict[str, Process] = {}
        self.born = 0
        for _ in range(4):
            self.hire()
        self.queue = SchedulerQueue(self.scheduler.address, name="drill", patience=60)
        self.promised: list[str] = []
        self.closing = threading.Event()
        self.feeder = threading.Thread(target=self._feed)
        self.feeder.start()

    def hire(self) -> None:
        self.born += 1
        name = f"worker-{self.born}"
        self.workers[name] = worker(self.scheduler.address, name, self.log, npm=self.npm.address)

    def _feed(self) -> None:
        while not self.closing.wait(self.every):
            package = f"package-{len(self.promised)}"
            self.queue.put([Update(package, 1, 1, False, time.time())], 0)
            self.promised.append(package)  # only now, because only now it is a promise

    def happened(self, since: float = 0.0) -> list[dict[str, Any]]:
        lines = [json.loads(line) for line in self.log.read_text().splitlines()]
        return [line for line in lines if line["at"] >= since]

    def busy_worker(self) -> str:
        while True:
            has = [
                w.name for w in self.queue.look().workers if w.holding and w.name in self.workers
            ]
            if has:
                return self.rng.choice(has)
            time.sleep(0.01)

    def has(self, name: str) -> list[str]:
        return [h.package for w in self.queue.look().workers if w.name == name for h in w.holding]

    def wait_for(self, did: str, packages: list[str], since: float, not_by: str = "") -> float:
        """When the last of these packages got there."""
        while True:
            seen = {
                line["package"]: line["at"]
                for line in self.happened(since)
                if line["did"] == did and line["who"] != not_by
            }
            if all(package in seen for package in packages):
                return max((seen[package] for package in packages), default=time.time())
            time.sleep(0.05)

    def wait_for_any(self, since: float) -> float:
        """When the next job went out."""
        while True:
            if took := [line["at"] for line in self.happened(since) if line["did"] == "took"]:
                return float(min(took))
            time.sleep(0.02)

    def finish(self) -> tuple[int, list[str], list[str]]:
        """Stop the new work and wait for the rest. Then: how many, never done, done twice.

        A job is lost if no worker ever got through it, or if the scheduler never wrote down that it
        is done. A worker that is told "no longer yours" cannot say which it was: the job went to
        somebody else, or the scheduler died between writing "done" and answering.
        """
        self.closing.set()
        self.feeder.join()
        while (left := self.queue.counts()).ready + left.held:
            time.sleep(0.2)
        time.sleep(0.5)  # for the last lines in the log
        worked = {line["package"] for line in self.happened() if line["did"] in THROUGH}
        done = finished_in(self.scheduler.journal)
        lost = [p for p in self.promised if p not in worked or not done[p]]
        return len(self.promised), lost, [p for p, times in done.items() if times > 1]

    def stop(self) -> None:
        self.closing.set()
        for process in [*self.workers.values(), self.scheduler]:
            process.stop()


def finished_in(journal: Path) -> Counter[str]:
    """How often each job was finished, read from the journal without the scheduler's help."""
    data, at = journal.read_bytes(), len("feedlag journal 2\n")
    names, done = dict[int, str](), Counter[str]()
    while at < len(data):
        _, _, length, _ = struct.unpack_from("<8sIIq", data, at)
        at, end = at + 24, at + 24 + length
        while at < end:
            kind, slot, _, _ = struct.unpack_from("<BIqQ", data, at)
            at += 21
            if kind == PUT:
                [size] = struct.unpack_from("<I", data, at + 25)
                names[slot] = data[at + 29 : at + 29 + size].decode()
                at += 29 + size
            elif kind == DONE:
                done[names.pop(slot)] += 1
    return done


# Each drill does its damage once and says what it measured.


def kill_worker(stage: Stage) -> dict[str, float]:
    while True:
        name = stage.busy_worker()
        stage.workers.pop(name).kill()
        at, caught = time.time(), stage.has(name)
        stage.hire()
        if caught:  # it may have finished in the last few milliseconds
            return {"seconds until others had its jobs": stage.wait_for("took", caught, at) - at}


def freeze_worker(stage: Stage) -> dict[str, float]:
    while True:
        name = stage.busy_worker()
        stage.workers[name].freeze()
        at, caught = time.time(), stage.has(name)
        if caught:
            break
        stage.workers[name].thaw()
    others = stage.wait_for("took", caught, at, not_by=name) - at
    time.sleep(max(0.0, at + FROZEN_FOR - time.time()))
    stage.workers[name].thaw()
    late = stage.wait_for("no longer had", caught, at)
    return {
        "seconds until others had its jobs": others,
        "answers that came too late": len(caught),
        "seconds from waking up to hearing that": late - at - FROZEN_FOR,
    }


def kill_scheduler(stage: Stage) -> dict[str, float]:
    time.sleep(stage.rng.uniform(0, 2))
    stage.scheduler.kill()
    at = time.time()
    with stage.scheduler.journal.open("r+b") as journal:  # as if the next write had been cut off
        journal.readline()  # the title
        start = journal.read(24 + 20)
        journal.seek(0, 2)
        journal.write(start[: stage.rng.randrange(1, len(start))])
    stage.scheduler.start()
    said = stage.scheduler.said.split()
    return {
        "seconds until the next job went out": stage.wait_for_any(at) - at,
        "milliseconds to read the journal": float(said[said.index("ms,") - 1]),
        "bytes cut off": float(said[-4]),
    }


def npm_says_wait(stage: Stage) -> dict[str, float]:
    while stage.queue.counts().ready:  # what has piled up during the last break
        time.sleep(0.1)
    stage.npm.said_so_at, stage.npm.wants_a_break = 0.0, True
    while not stage.npm.said_so_at:
        time.sleep(0.01)
    at = stage.npm.said_so_at
    time.sleep(BREAK)
    during = [t - at for t in stage.npm.asked if at < t < at + BREAK]
    next_one = stage.wait_for_any(at + BREAK - 1) - at
    return {
        "questions during the break": len(during),
        "seconds until the last of those": max(during, default=0.0),
        "seconds until the next job went out": next_one,
    }


DRILLS = {
    "worker": kill_worker,
    "frozen": freeze_worker,
    "scheduler": kill_scheduler,
    "npm": npm_says_wait,
}


def main() -> int:
    logging.basicConfig(level=logging.ERROR)
    kind, times = sys.argv[1], int(sys.argv[2])
    home = Path(tempfile.mkdtemp(prefix=f"drill-{kind}-"))
    stage = Stage(home, every=1.0, per_second=10) if kind == "npm" else Stage(home)
    measured = list[dict[str, float]]()
    try:
        time.sleep(3)
        for n in range(times):
            measured.append(DRILLS[kind](stage))
            print(
                n + 1, {what: round(value, 3) for what, value in measured[-1].items()}, flush=True
            )
            time.sleep(1)
        jobs, lost, twice = stage.finish()
    finally:
        stage.stop()
    print(f"{kind}, {times} times: {jobs} jobs, {len(lost)} lost, {len(twice)} counted twice")
    for what in measured[0]:
        values = sorted(one[what] for one in measured)
        middle = statistics.median(values)
        print(f"  {what}: {values[0]:.3f} to {values[-1]:.3f}, median {middle:.3f}")
    print(f"  everything that happened: {home / 'log'}")
    return 1 if lost or twice else 0


if __name__ == "__main__":
    sys.exit(main())
