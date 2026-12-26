"""One drill from start to end: start everything, break it, wait until it has recovered, count."""

from __future__ import annotations

import random
import time
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from statistics import median

from .breaks import Drill
from .judge import judge
from .npm_server import NpmServer
from .stage import Stage
from .traffic import FastClock, MadeUp

LONGEST_WAIT = 1_800.0  # after the traffic ends; what is not done by then counts as lost


@dataclass(frozen=True)
class Result:
    at: float
    what: str
    caught: int  # updates that were in it when it broke
    back: str
    recovered_in: float | None  # the slowest time, in seconds. None: something never recovered
    typical: float | None  # the middle one
    updates: int
    lost: int
    wrong: int  # recorded, but not what npm says
    parked: int  # set aside, with the reason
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
            f"lost {self.lost} of {self.updates}, wrong {self.wrong}, set aside {self.parked}",
        ]
        parts += [self.note] if self.note else []
        parts += [f"clock x{self.speed:g}"] if self.speed != 1 else []
        return " | ".join(parts)

    def body(self) -> dict[str, object]:
        return {k: v for k, v in asdict(self).items() if k != "at"}


def run(
    drill: Drill,
    home: Path,
    *,
    times: int = 1,
    seconds: float | None = None,
    speed: float = 1.0,
    workers: int = 3,
    seed: int = 1,
    careless: bool = False,
    aws: bool = False,
) -> Result:
    seconds = drill.seconds if seconds is None else seconds
    rng, script = random.Random(seed), MadeUp(FastClock(speed), seed=seed)
    with (
        NpmServer(script, speed=speed) as npm,
        Stage(npm, home, workers=workers, speed=speed, careless=careless, aws=aws) as stage,
    ):
        script.play(60 + times * (seconds + 20) + 60)
        stage.wait(60)  # the first updates come due after 20 seconds
        hits = []
        for _ in range(times):
            hits.append(drill.strike(stage, rng, seconds))
            stage.wait(rng.uniform(2, 10))
        ends = max(t for t, _ in script.lines)
        stage.wait(max(0.0, ends - script.clock.now()))
        stage.wait_until_done(LONGEST_WAIT)
        verdict = judge(stage.services, stage.began)

    with (home / "lost.txt").open("w") as file:
        for package in {*(p for p, _ in verdict.lost), *verdict.wrong}:
            for e in (e for e in verdict.entries if e.update.package == package):
                story = [f"{t - hits[0].at:+.1f} s {event}" for t, event in e.log]
                print(package, e.update.rev, e.state, e.held_by, story, file=file)

    took = [hit.seconds(verdict.entries) for hit in hits]
    done = [t for t in took if t is not None]
    caught = {(e.update.package, e.update.rev) for h in hits for e in h.caught(verdict.entries)}
    what = drill.what.format(seconds) + (f", {times} times" if times > 1 else "")
    notes = Counter(hit.note for hit in hits if hit.note)
    return Result(
        at=hits[0].at,
        what=what + (" (careless worker)" if careless else ""),
        caught=len(caught),
        back=drill.back,
        recovered_in=round(max(done), 1) if len(done) == len(took) else None,
        typical=round(median(done), 1) if done else None,
        updates=verdict.updates,
        lost=len(verdict.lost),
        wrong=len(verdict.wrong),
        parked=verdict.parked,
        speed=speed,
        note="; ".join(f"{n} x {note}" if times > 1 else note for note, n in notes.items()),
    )
