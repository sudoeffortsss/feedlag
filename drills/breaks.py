"""The ways to break it. Each one does real damage, and says which updates were caught in it."""

from __future__ import annotations

import random
import signal
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from feedlag.local import Program
from feedlag.ports import Entry, Update
from feedlag.worker import OUR_SIDE

from .small_disk import fill_up
from .stage import Stage


@dataclass
class Hit:
    at: float
    held: list[Update] = field(default_factory=list)  # in somebody's hands when it happened
    signs: tuple[str, ...] = ()  # an update is also caught if its log says one of these later on
    back: float | None = None  # when it worked again, for damage that no single update can show
    note: str = ""  # something that is not true every time, and worth counting
    pushy: int = 0  # questions to npm after it had told one of us to wait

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
            or any(t >= self.at and event.startswith(self.signs) for t, event in e.log)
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

    By then its time was up and somebody else has finished the update it hands in.
    """
    while True:
        worker = stage.someone_busy(rng)
        at = time.time()
        worker.process.send_signal(signal.SIGSTOP)
        if held := stage.held(worker.alias):
            stage.wait(seconds)
            still = stage.held(worker.alias)
            worker.process.send_signal(signal.SIGCONT)
            given = any(u not in still for u in held)
            return Hit(at, held, note="somebody else took over" if given else "")
        worker.process.send_signal(signal.SIGCONT)


def kill_poller(stage: Stage, rng: random.Random, seconds: float) -> Hit:
    """kill -9 just after npm handed over a page, so that it dies between two of its four steps."""
    pages = stage.npm.pages
    while not pages.empty():
        pages.get()
    while not (page := pages.get()[1]).updates:
        pass
    time.sleep(rng.uniform(0, 0.05))
    at = kill(stage.poller)
    place = stage.ledger.load_position()
    halfway = place is not None and place.seq < page.last_seq
    while not pages.empty():
        pages.get()
    pages.get()  # the next one, read by its successor
    note = "it died halfway through a page" if halfway else ""
    return Hit(at, page.updates, back=time.time(), note=note)


def kill_scheduler(stage: Stage, rng: random.Random, seconds: float) -> Hit:
    """kill -9 on our own scheduler while workers have jobs from it. Needs --scheduler."""
    assert stage.scheduler is not None
    stage.someone_busy(rng)
    at = kill(stage.scheduler)
    held = stage.held()
    stage.services.queue.counts()  # comes back when it answers again
    return Hit(at, held, back=time.time())


def stop_database(stage: Stage, rng: random.Random, seconds: float) -> Hit:
    """kill -9 on MongoDB, and nobody starts it again for a while."""
    stage.down.add("database")
    at = kill(stage.database)
    stage.wait(seconds)
    waiting = stage.held()  # these still hope for an answer; the others gave up and were put back
    stage.database.start()
    stage.down.clear()
    return Hit(at, waiting, signs=(OUR_SIDE,))


def cut_network(stage: Stage, rng: random.Random, seconds: float) -> Hit:
    """The database, npm and the scheduler neither refuse nor answer, as if a cable was pulled."""
    stage.someone_busy(rng)
    far_away = [stage.database, *([stage.scheduler] if stage.scheduler else [])]
    at = time.time()
    stage.npm.reachable.clear()
    for program in far_away:
        program.process.send_signal(signal.SIGSTOP)
    stage.wait(seconds)
    waiting = stage.held()
    for program in far_away:
        program.process.send_signal(signal.SIGCONT)
    stage.npm.reachable.set()
    return Hit(at, waiting, signs=(OUR_SIDE, "busy: status 0"))


def fill_disk(stage: Stage, rng: random.Random, seconds: float) -> Hit:
    """Not a byte left where the queue, the ledger, the records and the logs are."""
    stage.someone_busy(rng)
    before, pages, filler = stage.ledger.load_position(), stage.npm.pages, stage.home / "full"
    while not pages.empty():
        pages.get()
    at = time.time()
    until = at + seconds / stage.setup.speed
    while time.time() < until:
        fill_up(filler)  # again and again, because a program that dies leaves room behind
        time.sleep(0.2)
    waiting, after = stage.held(), stage.ledger.load_position()
    filler.unlink()  # and nobody does anything else

    assert before is not None
    assert after is not None
    passed: list[Update] = []  # what it was given on its way forward, and then left behind
    while not pages.empty():
        since, page = pages.get()
        if since >= before.seq and page.last_seq <= after.seq:
            passed += page.updates
    kept = stage.ledger.known(passed)
    missing = {(u.package, u.rev) for u in passed} - kept
    note = f"the poller went past {len(missing)} updates it had not kept" if missing else ""
    return Hit(at, waiting, signs=(OUR_SIDE,), note=note)


def npm_busy(stage: Stage, rng: random.Random, seconds: float) -> Hit:
    """npm answers every question about a package with 429 and "come back in 60 seconds"."""
    at, before, wait = time.time(), len(stage.npm.asked), 60 / stage.setup.speed
    stage.npm.busy = str(round(wait))
    stage.wait(seconds)
    stage.npm.busy = None
    refused = [a for a in stage.npm.asked[before:] if a.status == 429]
    told = min((a.answered for a in refused), default=at)
    # A tenth of a second for the news to get around. What was asked before that is no push.
    pushy = sum(told + 0.1 < a.came < told + wait for a in refused)
    return Hit(at, signs=("busy: status 429",), pushy=pushy)


def kill_everything(stage: Stage, rng: random.Random, seconds: float) -> Hit:
    """kill -9 on the poller, every worker and the database in the same moment."""
    stage.someone_busy(rng)
    ours = [stage.poller, *stage.workers, stage.database]
    ours += [stage.scheduler] if stage.scheduler else []
    stage.down |= {program.name for program in ours}
    at = kill(*ours)
    held = stage.held()
    stage.wait(seconds)
    for program in reversed(ours):  # what the others need first
        program.start()
    stage.down.clear()
    return Hit(at, held)


@dataclass(frozen=True)
class Drill:
    what: str
    strike: Callable[[Stage, random.Random, float], Hit]
    seconds: float | None = 0.0  # how long it stays broken. None: 20 more than a worker is given
    back: str = "all done after"
    small_disk: bool = False


DRILLS = {
    "kill-worker": Drill("killed a worker", kill_worker),
    "freeze-worker": Drill("froze a worker for {:g} s", freeze_worker, None),
    "kill-poller": Drill("killed the poller", kill_poller, back="reading again after"),
    "stop-database": Drill("killed the database for {:g} s", stop_database, 120),
    "cut-network": Drill("cut the network for {:g} s", cut_network, 120),
    "fill-disk": Drill("filled the disk for {:g} s", fill_disk, 120, small_disk=True),
    "npm-busy": Drill("npm said 429 for {:g} s", npm_busy, 300),
    "kill-scheduler": Drill("killed the scheduler", kill_scheduler, back="answering again after"),
    "kill-everything": Drill("killed everything at once, for {:g} s", kill_everything, 10),
}
