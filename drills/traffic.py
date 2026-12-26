"""What npm does while we break things: made-up traffic, or a recording of the real thing.

The made-up kind has npm's habits in the proportions we measured.

On 2026-12-24 we watched 400 real updates from the moment they were announced. 38 handed out the
older copy first and caught up within 19 seconds. 31 were new packages that answered 404 for 47 to
388 seconds. 4 were packages being taken down. The rest were right the first time. The same day npm
announced about 1.5 updates a second.
"""

from __future__ import annotations

import math
import random
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import orjson

from feedlag.core.revision import number
from feedlag.ports import Clock, Update
from tests.fakes.npm import DAY, FakeNpm, document, manifest, unpublished
from tools.tape import TapeNpm

PER_SECOND = 1.5
PEOPLE = ("ann", "bob", "cat", "dan")

type Versions = dict[str, tuple[float, dict[str, Any]]]


@dataclass
class FastClock:
    """Real time, passing `speed` times as fast from the moment this was made."""

    speed: float = 1.0
    start: float = field(default_factory=time.time)

    def now(self) -> float:
        return self.start + (time.time() - self.start) * self.speed

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds / self.speed)


class MadeUp(FakeNpm):
    """`known` packages that exist already. `play` adds updates to them, and new packages."""

    def __init__(self, clock: Clock, *, seed: int = 1, known: int = 200) -> None:
        super().__init__(clock)
        self.rng, self.new, start = random.Random(seed), 0, clock.now()
        self.shelf: dict[str, tuple[int, Versions, tuple[str, ...]]] = {}
        for n in range(known):
            name = f"@scope/pkg-{n}" if n % 5 == 0 else f"pkg-{n}"
            versions = {"1.0.0": (start - 900 * DAY, manifest("ann"))}
            self.shelf[name] = (self.rng.randint(3, 200), versions, ("ann",))
            doc = document(name, self.shelf[name][0], versions, modified=start - DAY)
            self.change(doc, start - DAY)

    def play(self, seconds: float) -> float:
        """Schedule `seconds` of updates, starting now. Returns how long it lasts."""
        at = start = self.clock.now()
        while (at := at + self.rng.expovariate(PER_SECOND)) < start + seconds:
            self._one_update(at, self.rng.uniform(0, 400))
        return seconds

    def _one_update(self, at: float, dice: float) -> None:
        rng = self.rng
        if dice < 31:
            self.new += 1
            doc = document(f"new-{self.new}", 1, {"0.1.0": (at, manifest(rng.choice(PEOPLE)))})
            self.change(doc, at, ready_after=rng.uniform(47, 388))
            return
        name = rng.choice(list(self.shelf))
        rev, versions, owners = self.shelf[name]
        rev += 1
        if dice < 35:
            del self.shelf[name]
            if rng.random() < 0.25:
                self.vanish(name, rev, at)
            else:
                self.change(unpublished(name, rev, at), at, deleted=True)
            return
        if rng.random() < 0.1:
            owners = tuple(rng.sample(PEOPLE, rng.randint(1, 3)))
        else:
            made = manifest(rng.choice(PEOPLE), script=rng.random() < 0.1)
            versions = {**versions, f"1.{rev}.0": (at, made)}
        self.shelf[name] = (rev, versions, owners)
        self.change(
            document(name, rev, versions, owners=owners, modified=at),
            at,
            ready_after=rng.uniform(1, 19) if dice < 73 else 0.0,
            shown_after=rng.uniform(1, 15) if rng.random() < 0.006 else 0.0,
        )


class Recorded(TapeNpm):
    """A stretch of real traffic. It stands still until `play`."""

    def __init__(self, tape: Path, clock: Clock) -> None:
        super().__init__(tape, clock, start=math.inf)

    def play(self, seconds: float) -> float:
        """Only the first `seconds` of it. After that npm stands still.

        A document that belongs to a later line must not come out either. The comparison at the end
        would take it for something we had missed.
        """
        self.start = self.clock.now()
        self.lines = [(t, u) for t, u in self.lines if t <= seconds]
        last = {u.package: u for _, u in self.lines}
        for package, (times, bodies) in self.copies.items():
            if u := last.get(package):
                fits = [n for n, body in enumerate(bodies) if _covers(body, u)]
                del times[fits[0] + 1 if fits else len(times) :]
                del bodies[len(times) :]
        return min(seconds, self.length)


def _covers(body: bytes, update: Update) -> bool:
    if not body:
        return update.deleted
    return number(orjson.loads(body)["_rev"]) >= update.rev
