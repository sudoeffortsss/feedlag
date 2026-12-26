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


@dataclass
class Entry:
    """One line of the ledger: what happened to one update so far."""

    update: Update
    state: State = State.OPEN
    tries: int = 0  # questions npm answered without giving us the document
    deaths: int = 0  # workers that took it and never came back
    held_by: str = ""  # the worker that has it right now
    got_rev: int | None = None
    reason: str = ""
    next_at: float = 0.0
    settled_at: float | None = None
    log: list[tuple[float, str]] = field(default_factory=list)


@dataclass(frozen=True)
class Counts:
    ready: int  # can be picked up now
    held: int  # with a worker, or put back until later


class Queue(Protocol):
    def put(self, updates: Sequence[Update], wait: float) -> None: ...
    def take(self, most: int) -> list[Job]: ...
    def done(self, job: Job) -> None: ...
    def later(self, job: Job, wait: float) -> None: ...
    def counts(self) -> Counts: ...


class Ledger(Protocol):
    def known(self, updates: Sequence[Update]) -> set[tuple[str, int]]:
        """Which of these already have a line, as (package, rev)."""
        ...

    def announce(self, update: Update, next_at: float) -> bool:
        """Open a line for this update. False if there already is one."""
        ...

    def find(self, package: str, rev: int) -> Entry | None: ...
    def history(self, package: str) -> list[Entry]:
        """Every line for one package, oldest revision first."""
        ...

    def start(self, update: Update, who: str, now: float) -> Entry:
        """Write down who is working on it. If the last one never signed off, that is a death.

        Opens a line if there is none. A line that is already closed is returned unchanged.
        """
        ...

    def note(self, update: Update, event: str, now: float, next_at: float) -> None:
        """npm did not have it yet. Counts one try and signs the worker off."""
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
    def oldest(self, state: State, most: int) -> list[Entry]:
        """Lines that are open, or parked, longest-waiting first."""
        ...

    def everything(self) -> Iterator[Entry]: ...
    def load_position(self) -> Position | None: ...
    def save_position(self, position: Position, previous: Position | None) -> bool:
        """False if someone else moved it since `previous` was read."""
        ...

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
    def pages(self) -> Iterable[list[Update]]: ...


class Npm(Protocol):
    def head(self) -> int: ...
    def page(self, since: int, most: int) -> Page: ...
    def document(self, package: str) -> Reply: ...


class Clock(Protocol):
    def now(self) -> float: ...
    def sleep(self, seconds: float) -> None: ...
