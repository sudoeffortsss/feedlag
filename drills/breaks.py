"""The ways to break it. Each one does real damage, and says which updates were caught in it."""

from __future__ import annotations

import random
import signal
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from feedlag.local import Program
from feedlag.ports import Entry, Update

from .stage import HOLD, Stage


@dataclass
class Hit:
    at: float
    held: list[Update] = field(default_factory=list)  # in somebody's hands when it happened
    sign: str = ""  # an update is also caught if its log says this after `at`
    back: float | None = None  # when it worked again, for damage that no single update can show
    note: str = ""

    def seconds(self, entries: list[Entry]) -> float | None:
        """From the damage until the last update caught in it was done. None: it never was."""
        if self.back is not None:
            return self.back - self.at
        ends = [e.settled_at for e in self.caught(entries)]
        done = [t for t in ends if t is not None]
        return max(done, default=self.at) - self.at if len(done) == len(ends) else None

    def caught(self, entries: list[Entry]) -> list[Entry]:
        held = {(u.package, u.rev) for u in self.held}
        return [
            e
            for e in entries
            if (e.update.package, e.update.rev) in held
            or (self.sign and any(t >= self.at and self.sign in event for t, event in e.log))
        ]


def kill(*programs: Program) -> float:
    """kill -9: no goodbye, no clean-up. Returns when it happened."""
    at = time.time()
    for program in programs:
        program.process.kill()
    for program in programs:
        program.process.wait()
    return at


def kill_worker(stage: Stage, rng: random.Random, seconds: float) -> Hit:
    """kill -9 on a worker with an update in its hands."""
    while True:
        worker = stage.someone_busy(rng)
        alias, at = worker.alias, kill(worker)
        if held := stage.held(alias):  # it may have finished in the last few milliseconds
            return Hit(at, held)


def freeze_worker(stage: Stage, rng: random.Random, seconds: float) -> Hit:
    """The process stops in the middle of a step and later goes on, not knowing it was away.

    Longer than HOLD, so that somebody else has finished the update when the sleeper hands it in.
    """
    while True:
        worker = stage.someone_busy(rng)
        at = time.time()
        worker.process.send_signal(signal.SIGSTOP)
        if held := stage.held(worker.alias):
            stage.wait(seconds)
            still = stage.held(worker.alias)
            worker.process.send_signal(signal.SIGCONT)
            given = sum(u not in still for u in held)
            return Hit(at, held, note=f"{given} of {len(held)} given to somebody else")
        worker.process.send_signal(signal.SIGCONT)


def kill_poller(stage: Stage, rng: random.Random, seconds: float) -> Hit:
    """kill -9 just after npm handed over a page, so that it dies between two of its four steps."""
    pages = stage.npm.pages
    while not pages.empty():
        pages.get()
    while not (page := pages.get()).updates:
        pass
    time.sleep(rng.uniform(0, 0.05))
    at = kill(stage.poller)
    place = stage.ledger.load_position()
    halfway = place is not None and place.seq < page.last_seq
    while not pages.empty():
        pages.get()
    pages.get()  # the next one, read by its successor
    return Hit(at, page.updates, back=time.time(), note="halfway through a page" if halfway else "")


def stop_database(stage: Stage, rng: random.Random, seconds: float) -> Hit:
    """kill -9 on MongoDB, and nobody starts it again for a while."""
    stage.down.add("database")
    at = kill(stage.database)
    stage.wait(seconds)
    waiting = stage.held()  # these still hope for an answer; the others gave up and were put back
    stage.database.start()
    stage.down.clear()
    return Hit(at, waiting, sign="our side failed")


def npm_busy(stage: Stage, rng: random.Random, seconds: float) -> Hit:
    """npm answers every question about a package with 429 and "come back in 60 seconds"."""
    at, before = time.time(), len(stage.npm.asked)
    stage.npm.busy = str(round(60 / stage.speed))
    stage.wait(seconds)
    stage.npm.busy = None
    refused = sum(a.status == 429 for a in stage.npm.asked[before:])
    return Hit(at, sign="busy: status 429", note=f"{refused} questions refused")


def kill_everything(stage: Stage, rng: random.Random, seconds: float) -> Hit:
    """kill -9 on the poller, every worker and the database in the same moment."""
    stage.someone_busy(rng)
    ours = [stage.poller, *stage.workers, stage.database]
    stage.down |= {program.name for program in ours}
    at = kill(*ours)
    held = stage.held()
    stage.wait(seconds)
    for program in reversed(ours):  # the database first
        program.start()
    stage.down.clear()
    return Hit(at, held)


@dataclass(frozen=True)
class Drill:
    what: str
    strike: Callable[[Stage, random.Random, float], Hit]
    seconds: float = 0.0  # how long it stays broken, unless told otherwise
    back: str = "all done after"


DRILLS = {
    "kill-worker": Drill("killed a worker", kill_worker),
    "freeze-worker": Drill("froze a worker for {:g} s", freeze_worker, HOLD + 30),
    "kill-poller": Drill("killed the poller", kill_poller, back="reading again after"),
    "stop-database": Drill("killed the database for {:g} s", stop_database, 120),
    "npm-busy": Drill("npm said 429 for {:g} s", npm_busy, 300),
    "kill-everything": Drill("killed everything at once, for {:g} s", kill_everything, 10),
}
