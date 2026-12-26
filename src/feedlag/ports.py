"""The shapes the pipeline talks to: a queue, a ledger, a record store, a raw store, npm, a clock.

The poller and the worker only know these. Tests hand them in-memory versions, AWS hands them SQS,
DynamoDB and S3, and a different queue can be plugged in without touching either program.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol

from .core.record import Record


@dataclass(frozen=True)
class Update:
    """One line of the feed: this package is now at this revision."""

    package: str
    rev: int
    seq: int
    deleted: bool
    seen_at: float


@dataclass(frozen=True)
class Job:
    """An update handed to a worker, plus the queue's own receipt for it."""

    update: Update
    receipt: str = ""


@dataclass(frozen=True)
class Page:
    updates: list[Update]
    last_seq: int


@dataclass(frozen=True)
class Reply:
    """What npm sent back. Status 0 means the request never got an answer."""

    status: int
    body: bytes = b""
    retry_after: str | None = None


class State(StrEnum):
    OPEN = "open"
    RECORDED = "recorded"  # we hold this revision or a newer one
    GONE = "gone"  # the package was taken down, and we wrote that down
    PARKED = "parked"  # set aside, with the reason


SEEN, PUT_BACK = "seen in the feed", "put back by hand"


@dataclass
class Entry:
    """One line of the ledger: what happened to one update so far."""

    update: Update
    state: State = State.OPEN
    tries: int = 0  # questions npm answered without giving us the document
    deaths: int = 0  # workers that took it and never came back
    held_by: str = ""  # the worker that has it right now
    held_until: float = 0.0  # after this the queue gives it to someone else
    got_rev: int | None = None
    reason: str = ""
    next_at: float = 0.0
    settled_at: float | None = None
    log: list[tuple[float, str]] = field(default_factory=list)

    def times(self, event: str) -> int:
        """How often this happened, counting from the start or from when it was last put back."""
        found = 0
        for _, line in reversed(self.log):
            if line == PUT_BACK:
                break
            found += line.startswith(event)
        return found

    def trying_since(self, now: float) -> float:
        """When the first attempt failed, counting from the start or from when it was put back.

        Not when the update was seen: after a day without workers, everything would look too old.
        """
        first = now
        for t, event in reversed(self.log):
            if event in (SEEN, PUT_BACK):
                break
            first = t
        return first

    # What may happen to a line. The in-memory ledger and the one on disk both go through these. The
    # one on DynamoDB says the same in DynamoDB's own language, and runs the same tests.

    def start(self, who: str, now: float, hold: float) -> None:
        if self.state is not State.OPEN:
            return
        if self.held_by and now >= self.held_until:
            self.deaths += 1
            self.log.append((now, f"{self.held_by} never came back"))
        self.held_by, self.held_until = who, now + hold

    def sign_off(self, event: str, now: float, next_at: float, tries: int) -> None:
        if self.state is State.OPEN:
            self.held_by, self.held_until, self.next_at = "", 0.0, next_at
            self.tries += tries
            self.log.append((now, event))

    def settle(self, state: State, now: float, got_rev: int | None, reason: str) -> bool:
        if self.state is not State.OPEN:
            return False
        self.state, self.got_rev, self.reason, self.settled_at = state, got_rev, reason, now
        self.held_by, self.held_until = "", 0.0
        self.log.append((now, ending(state, got_rev, reason)))
        return True

    def reopen(self, now: float) -> bool:
        if self.state is not State.PARKED:
            return False
        self.state, self.tries, self.deaths, self.settled_at = State.OPEN, 0, 0, None
        self.reason, self.next_at = "", now
        self.log.append((now, PUT_BACK))
        return True


def ending(state: State, got_rev: int | None, reason: str) -> str:
    return f"{state.value}: {reason}" if reason else f"{state.value} at revision {got_rev}"


@dataclass(frozen=True)
class Counts:
    ready: int  # can be picked up now
    held: int  # with a worker, or put back until later


class NotQueued(OSError):
    """The queue refused some of a batch. `left` says which ones. The others are on it."""

    def __init__(self, left: Sequence[Update]) -> None:
        super().__init__(f"the queue refused {len(left)} messages")
        self.left = list(left)


class Queue(Protocol):
    @property
    def hold(self) -> float:
        """Seconds a job belongs to whoever took it. After that somebody else may get it."""
        ...

    def put(self, updates: Sequence[Update], wait: float) -> None:
        """They can be taken once `wait` has passed. Raises NotQueued if some were refused."""
        ...

    def take(self, most: int) -> list[Job]: ...
    def done(self, job: Job) -> None: ...
    def later(self, job: Job, wait: float) -> None: ...
    def counts(self) -> Counts: ...


class Ledger(Protocol):
    def known(self, updates: Sequence[Update]) -> set[tuple[str, int]]:
        """Which of these already have a line, as (package, rev)."""
        ...

    def states(self, keys: Sequence[tuple[str, int]]) -> dict[tuple[str, int], State]:
        """Where each of these (package, rev) stands. Those without a line are left out."""
        ...

    def announce(self, update: Update, next_at: float) -> bool:
        """Open a line for this update. False if there already is one."""
        ...

    def find(self, package: str, rev: int) -> Entry | None: ...
    def history(self, package: str) -> list[Entry]:
        """Every line for one package, oldest revision first."""
        ...

    def start(self, update: Update, who: str, now: float, hold: float = 0.0) -> Entry:
        """Write down who is working on it, and for how long it is theirs.

        If the one before never signed off and their time is up, that is a death. If their time is
        not up yet, this is a second copy of the same message, and nobody died. Opens a line if
        there is none. A line that is already closed is returned unchanged.
        """
        ...

    def note(self, update: Update, event: str, now: float, next_at: float) -> None:
        """npm did not have it yet. Counts one try and signs the worker off.

        Does nothing if the line is closed: another copy of the message got there first.
        """
        ...

    def release(self, update: Update, event: str, now: float, next_at: float) -> None:
        """Something on our side failed. Signs the worker off without counting a try."""
        ...

    def settle(
        self, update: Update, state: State, now: float, *, got_rev: int | None, reason: str = ""
    ) -> bool:
        """Close the line. False if it was closed before; the first answer stands."""
        ...

    def reopen(self, update: Update, now: float) -> bool: ...
    def count(self, state: State) -> int:
        """How many lines are open, or parked."""
        ...

    def oldest(self, state: State, most: int) -> list[Entry]:
        """Lines that are open, or parked, longest-waiting first."""
        ...

    def everything(self) -> Iterator[Entry]: ...
    def load_position(self) -> Position | None: ...
    def save_position(self, position: Position, previous: Position | None) -> bool:
        """False if someone else moved it since `previous` was read."""
        ...

    def add_up(self, what: str, day: int, n: int) -> None:
        """Add `n` to the day's total. `day` counts from 1970."""
        ...

    def added_up(self, what: str, since_day: int) -> dict[int, int]: ...
    def keep_report(self, kind: str, at: float, body: dict[str, Any]) -> None: ...
    def reports(self, kind: str, most: int) -> list[dict[str, Any]]:
        """Newest first."""
        ...


@dataclass(frozen=True)
class Position:
    """How far into the feed we have read, and where we were a while ago."""

    seq: int
    watching_since: float
    trail: tuple[tuple[float, int], ...] = ()  # (time, seq), oldest first
    began: int = 0  # where in the feed we started
    seen: int = 0  # updates our place has moved past since then, or that turned up behind it
    read_at: float = 0.0


class Records(Protocol):
    def latest_changes(self, most: int) -> list[Record]:
        """The packages whose last named change is most recent."""
        ...

    def load(self, package: str) -> Record | None: ...
    def revisions(self, packages: Sequence[str]) -> dict[str, int]:
        """The revision we hold for each of these. Packages we do not hold are left out."""
        ...

    def save(self, record: Record, expected_rev: int | None) -> bool:
        """Write only if the stored revision is still `expected_rev` (None: nothing stored yet)."""
        ...


class Raw(Protocol):
    def keep_page(self, updates: Sequence[Update]) -> None: ...
    def keep_record(self, update: Update, record: Record) -> None: ...
    def pages(self, since: float = 0.0) -> Iterable[list[Update]]:
        """What was kept at `since` or later, by the hour."""
        ...

    def kept(self, package: str | None = None) -> Iterable[Record]:
        """Every record that was kept, of one package or of all."""
        ...


class Npm(Protocol):
    def head(self) -> int: ...
    def page(self, since: int, most: int) -> Page: ...
    def document(self, package: str) -> Reply: ...


class Clock(Protocol):
    def now(self) -> float: ...
    def sleep(self, seconds: float) -> None: ...
