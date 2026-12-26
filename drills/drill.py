"""One drill from start to end: start everything, break it, wait until it has recovered, count."""

from __future__ import annotations

import random
import time
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from statistics import median

from feedlag.ports import State

from .breaks import Drill
from .judge import judge
from .npm_server import NpmServer
from .small_disk import small_disk
from .stage import Setup, Stage
from .traffic import FastClock, MadeUp, Recorded

LONGEST_WAIT = 1_800.0  # after the traffic ends; what is not done by then counts as lost


@dataclass(frozen=True)
class Result:
    at: float
    what: str
    caught: int  # updates that were in it when it broke
    back: str
    # The slowest time, in seconds as the pipeline counts them: at speed 10 a real one is ten of
    # these. None: something never recovered.
    recovered_in: float | None
    typical: float | None  # the middle one
    updates: int
    lost: int
    wrong: int  # recorded, but not what npm says
    unkept: int  # done, but no good copy of the record was kept
    parked: int  # set aside, with the reason
    running: str
    speed: float
    note: str

    def __str__(self) -> str:
        seconds = f"{self.back} {self.recovered_in} s"
        if self.recovered_in is None:
            seconds = "some were never done"
        elif self.typical != self.recovered_in:
            seconds += f" at most, {self.typical} s typically"
        parts = [
            time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime(self.at)),
            self.what,
            f"{self.caught} updates caught in it, {seconds}",
            f"lost {self.lost} of {self.updates}, wrong {self.wrong},"
            f" not kept {self.unkept}, set aside {self.parked}",
        ]
        parts += [self.note] if self.note else []
        parts += [self.running]
        parts += [f"played {self.speed:g} times as fast"] if self.speed != 1 else []
        return " | ".join(parts)

    def body(self) -> dict[str, object]:
        return {k: v for k, v in asdict(self).items() if k != "at"}


def run(
    drill: Drill,
    home: Path,
    setup: Setup,
    *,
    times: int = 1,
    seconds: float | None = None,
    seed: int = 1,
) -> Result:
    if drill.small_disk:
        with small_disk(home) as disk:
            return _run(drill, disk, setup, times, seconds, seed)
    return _run(drill, home, setup, times, seconds, seed)


def _run(
    drill: Drill, home: Path, setup: Setup, times: int, seconds: float | None, seed: int
) -> Result:
    seconds = seconds or drill.seconds
    if seconds is None:
        seconds = setup.patience + 20
    rng, clock = random.Random(seed), FastClock(setup.speed)
    script = Recorded(setup.tape, clock) if setup.tape else MadeUp(clock, seed=seed)
    with NpmServer(script, speed=setup.speed) as npm, Stage(npm, home, setup) as stage:
        ends = clock.now() + script.play(60 + times * (seconds + 20) + 60)
        stage.wait(60)  # the first updates come due after 20 seconds
        hits = []
        for _ in range(times):
            hits.append(drill.strike(stage, rng, seconds))
            stage.wait(rng.uniform(2, 10))
        stage.wait(max(0.0, ends - clock.now()))
        stage.wait_until_done(LONGEST_WAIT)
        if setup.bad == "hasty":
            stage.wait(10)  # what a living one still has to write is late, and not missing
        verdict = judge(stage.services, stage.began)
        refused = sum(asked.status == 429 for asked in npm.asked)

    with (home / "lost.txt").open("w") as file:
        for package in {*(p for p, _ in verdict.lost), *verdict.wrong}:
            for e in (e for e in verdict.entries if e.update.package == package):
                story = [f"{t - hits[0].at:+.1f} s {event}" for t, event in e.log]
                print(package, e.update.rev, e.state, e.held_by, story, file=file)

    took = [hit.seconds(verdict.entries) for hit in hits]
    done = [t * setup.speed for t in took if t is not None]
    caught = {(e.update.package, e.update.rev) for h in hits for e in h.caught(verdict.entries)}
    what = drill.what.format(seconds) + (f", {times} times" if times > 1 else "")
    counted = Counter(hit.note for hit in hits if hit.note)
    notes = [f"{n} of {times} times {note}" if times > 1 else note for note, n in counted.items()]
    pushy = sum(hit.pushy for hit in hits)
    notes += [f"{refused} questions refused, {pushy} after npm had said wait"] if refused else []
    why = Counter(e.reason for e in verdict.entries if e.state is State.PARKED)
    notes += [f"{n} set aside because {reason}" for reason, n in why.items()]
    return Result(
        at=hits[0].at,
        what=what,
        caught=len(caught),
        back=drill.back,
        recovered_in=round(max(done), 1) if len(done) == len(took) else None,
        typical=round(median(done), 1) if done else None,
        updates=verdict.updates,
        lost=len(verdict.lost),
        wrong=len(verdict.wrong),
        unkept=len(verdict.unkept),
        parked=verdict.parked,
        running=str(setup),
        speed=setup.speed,
        note="; ".join(notes),
    )
