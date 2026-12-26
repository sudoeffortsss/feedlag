"""The whole pipeline inside one process, with a clock that jumps instead of waiting.

An afternoon of real traffic replays in seconds this way. The release check and most tests run on
it.
"""

from __future__ import annotations

import copy
import heapq
import itertools
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import replace
from typing import Any

from ..core.record import Record
from ..ports import Counts, Entry, Job, Position, State, Update


class JumpClock:
    """Time moves only when someone sleeps, or when a test moves it."""

    def __init__(self, start: float = 1_800_000_000.0) -> None:
        self.time = start

    def now(self) -> float:
        return self.time

    def sleep(self, seconds: float) -> None:
        self.time += seconds


class MemoryQueue:
    """Behaves like SQS: a message that was taken comes back unless someone deletes it."""

    def __init__(self, clock: JumpClock, hold: float = 180.0) -> None:
        self.clock, self.hold = clock, hold
        self._ids = itertools.count(1)
        self._visible_at: dict[int, float] = {}
        self._updates: dict[int, Update] = {}
        self._line: list[tuple[float, int]] = []  # (visible at, id); may hold outdated pairs

    def put(self, updates: Sequence[Update], wait: float) -> None:
        for update in updates:
            n = next(self._ids)
            self._updates[n] = update
            self._show(n, self.clock.now() + wait)

    def take(self, most: int) -> list[Job]:
        taken: list[Job] = []
        while self._line and len(taken) < most and self._line[0][0] <= self.clock.now():
            at, n = heapq.heappop(self._line)
            if self._visible_at.get(n) == at:
                self._show(n, self.clock.now() + self.hold)
                taken.append(Job(self._updates[n], str(n)))
        return taken

    def done(self, job: Job) -> None:
        self._visible_at.pop(int(job.receipt), None)
        self._updates.pop(int(job.receipt), None)

    def later(self, job: Job, wait: float) -> None:
        if int(job.receipt) in self._updates:
            self._show(int(job.receipt), self.clock.now() + wait)

    def counts(self) -> Counts:
        ready = sum(at <= self.clock.now() for at in self._visible_at.values())
        return Counts(ready=ready, held=len(self._visible_at) - ready)

    def next_at(self) -> float | None:
        """When the next message can be taken. None if the queue is empty."""
        return min(self._visible_at.values(), default=None)

    def _show(self, n: int, at: float) -> None:
        self._visible_at[n] = at
        heapq.heappush(self._line, (at, n))


class MemoryLedger:
    def __init__(self) -> None:
        self.lines: dict[tuple[str, int], Entry] = {}
        self.position: Position | None = None
        self.kept: dict[str, list[dict[str, Any]]] = {}

    def known(self, updates: Sequence[Update]) -> set[tuple[str, int]]:
        return {(u.package, u.rev) for u in updates} & self.lines.keys()

    def announce(self, update: Update, next_at: float) -> bool:
        if (update.package, update.rev) in self.lines:
            return False
        self.lines[update.package, update.rev] = Entry(
            update, next_at=next_at, log=[(update.seen_at, "seen in the feed")]
        )
        return True

    def find(self, package: str, rev: int) -> Entry | None:
        found = self.lines.get((package, rev))
        return copy.deepcopy(found) if found else None

    def history(self, package: str) -> list[Entry]:
        mine = [e for (p, _), e in self.lines.items() if p == package]
        return copy.deepcopy(sorted(mine, key=lambda e: e.update.rev))

    def start(self, update: Update, who: str, now: float) -> Entry:
        line = self.lines.setdefault((update.package, update.rev), Entry(update))
        if line.state is State.OPEN:
            if line.held_by:
                line.deaths += 1
                line.log.append((now, f"{line.held_by} never came back"))
            line.held_by = who
        return copy.deepcopy(line)

    def note(self, update: Update, event: str, now: float, next_at: float) -> None:
        self._sign_off(update, event, now, next_at).tries += 1

    def release(self, update: Update, event: str, now: float, next_at: float) -> None:
        self._sign_off(update, event, now, next_at)

    def _sign_off(self, update: Update, event: str, now: float, next_at: float) -> Entry:
        line = self.lines[update.package, update.rev]
        line.held_by, line.next_at = "", next_at
        line.log.append((now, event))
        return line

    def settle(
        self, update: Update, state: State, now: float, *, got_rev: int | None, reason: str = ""
    ) -> bool:
        line = self.lines[update.package, update.rev]
        if line.state is not State.OPEN:
            return False
        line.state, line.got_rev, line.reason = state, got_rev, reason
        line.settled_at, line.held_by = now, ""
        event = f"{state.value}: {reason}" if reason else f"{state.value} at revision {got_rev}"
        line.log.append((now, event))
        return True

    def reopen(self, update: Update, now: float) -> bool:
        line = self.lines[update.package, update.rev]
        if line.state is not State.PARKED:
            return False
        line.state, line.tries, line.deaths, line.settled_at = State.OPEN, 0, 0, None
        line.log.append((now, "put back by hand"))
        return True

    def oldest(self, state: State, most: int) -> list[Entry]:
        assert state in (State.OPEN, State.PARKED)
        there = [e for e in self.lines.values() if e.state is state]
        return copy.deepcopy(sorted(there, key=lambda e: e.update.seen_at)[:most])

    def everything(self) -> Iterator[Entry]:
        yield from copy.deepcopy(list(self.lines.values()))

    def load_position(self) -> Position | None:
        return self.position

    def save_position(self, position: Position, previous: Position | None) -> bool:
        if (self.position.seq if self.position else None) != (previous.seq if previous else None):
            return False
        self.position = replace(position)
        return True

    def keep_report(self, kind: str, at: float, body: dict[str, Any]) -> None:
        self.kept.setdefault(kind, []).insert(0, {"at": at, **body})

    def reports(self, kind: str, most: int) -> list[dict[str, Any]]:
        return self.kept.get(kind, [])[:most]


class MemoryRecords:
    def __init__(self) -> None:
        self.packages: dict[str, Record] = {}

    def load(self, package: str) -> Record | None:
        return copy.deepcopy(self.packages.get(package))

    def latest_changes(self, most: int) -> list[Record]:
        changed = [r for r in self.packages.values() if r["changed_at"]]
        return copy.deepcopy(sorted(changed, key=lambda r: -r["changed_at"])[:most])

    def revisions(self, packages: Sequence[str]) -> dict[str, int]:
        return {p: self.packages[p]["rev"] for p in packages if p in self.packages}

    def save(self, record: Record, expected_rev: int | None) -> bool:
        held = self.packages.get(record["_id"])
        if (held["rev"] if held else None) != expected_rev:
            return False
        self.packages[record["_id"]] = copy.deepcopy(record)
        return True


class MemoryRaw:
    def __init__(self) -> None:
        self.kept_pages: list[list[Update]] = []
        self.kept_records: dict[tuple[str, int], Record] = {}

    def keep_page(self, updates: Sequence[Update]) -> None:
        self.kept_pages.append(list(updates))

    def keep_record(self, update: Update, record: Record) -> None:
        self.kept_records[update.package, record["rev"]] = copy.deepcopy(record)

    def pages(self) -> Iterable[list[Update]]:
        return iter(self.kept_pages)
