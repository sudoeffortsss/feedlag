"""The queue, the ledger and the raw store in one folder, for running without AWS.

Each is an SQLite file. Nothing is only in memory: once a call returns, its result is on disk, so
the machine can be switched off at any moment and started again later. Several programs can use the
same folder at once.
"""

from __future__ import annotations

import gzip
import sqlite3
import threading
import time
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import asdict
from pathlib import Path
from typing import Any

import orjson

from ..core.record import Record
from ..ports import SEEN, Counts, Entry, Job, Position, State, Update


class _File:
    """One SQLite file. The threads of a program share a connection and take turns."""

    def __init__(self, path: Path, tables: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._turn = threading.RLock()
        self._db = sqlite3.connect(path, timeout=60, isolation_level=None, check_same_thread=False)
        self._write_ahead()
        self._db.execute("PRAGMA synchronous = FULL")
        self._db.execute("PRAGMA fullfsync = ON")  # a Mac's disk keeps writes to itself otherwise
        self._db.executescript(tables)

    def _write_ahead(self) -> None:
        """Readers and a writer at the same time. The file remembers it once it has been said.

        Programs that open a new file in the same moment get in each other's way here, and for this
        one step SQLite does not wait on its own.
        """
        for _ in range(200):
            with suppress(sqlite3.OperationalError):
                self._db.execute("PRAGMA journal_mode = WAL")
                return
            time.sleep(0.05)
        raise TimeoutError("another program has had this file to itself for ten seconds")

    @contextmanager
    def change(self) -> Iterator[sqlite3.Connection]:
        """All of it happens or none of it, and no other program writes in between."""
        with self._turn:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def read(self, question: str, *values: Any) -> list[Any]:
        with self._turn:
            return self._db.execute(question, values).fetchall()


class DiskQueue:
    """Behaves like SQS: a message that was taken comes back unless someone deletes it."""

    def __init__(self, folder: Path, *, hold: float = 180.0) -> None:
        self.hold = hold
        self._file = _File(
            folder / "queue.db",
            """
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY, visible_at REAL, times_out INTEGER, body BLOB
            );
            CREATE INDEX IF NOT EXISTS next_ones ON messages (visible_at);
            """,
        )

    def put(self, updates: Sequence[Update], wait: float) -> None:
        at = time.time() + wait
        with self._file.change() as db:
            db.executemany(
                "INSERT INTO messages (visible_at, times_out, body) VALUES (?, 0, ?)",
                [(at, orjson.dumps(asdict(u))) for u in updates],
            )

    def take(self, most: int) -> list[Job]:
        now = time.time()
        if not self._file.read("SELECT 1 FROM messages WHERE visible_at <= ? LIMIT 1", now):
            return []
        with self._file.change() as db:
            rows = db.execute(
                """
                UPDATE messages SET visible_at = ?, times_out = times_out + 1
                WHERE id IN (
                    SELECT id FROM messages WHERE visible_at <= ? ORDER BY visible_at LIMIT ?
                )
                RETURNING id, times_out, body
                """,
                (now + self.hold, now, most),
            ).fetchall()
        return [Job(Update(**orjson.loads(body)), f"{n}:{times}") for n, times, body in rows]

    # A receipt is only good until the message is handed to somebody else.

    def done(self, job: Job) -> None:
        with self._file.change() as db:
            db.execute("DELETE FROM messages WHERE id = ? AND times_out = ?", _receipt(job))

    def later(self, job: Job, wait: float) -> None:
        with self._file.change() as db:
            db.execute(
                "UPDATE messages SET visible_at = ? WHERE id = ? AND times_out = ?",
                (time.time() + wait, *_receipt(job)),
            )

    def counts(self) -> Counts:
        [(ready, everything)] = self._file.read(
            "SELECT count(*) FILTER (WHERE visible_at <= ?), count(*) FROM messages", time.time()
        )
        return Counts(ready=ready, held=everything - ready)


def _receipt(job: Job) -> tuple[int, int]:
    n, times = job.receipt.split(":")
    return int(n), int(times)


class DiskLedger:
    def __init__(self, folder: Path) -> None:
        self._file = _File(
            folder / "ledger.db",
            """
            CREATE TABLE IF NOT EXISTS lines (
                package TEXT, rev INTEGER, state TEXT, seen_at REAL, body BLOB,
                PRIMARY KEY (package, rev)
            ) WITHOUT ROWID;
            CREATE INDEX IF NOT EXISTS unfinished ON lines (state, seen_at)
                WHERE state IN ('open', 'parked');
            CREATE TABLE IF NOT EXISTS place (one INTEGER PRIMARY KEY, seq INTEGER, body BLOB);
            CREATE TABLE IF NOT EXISTS reports (
                kind TEXT, at REAL, body BLOB, PRIMARY KEY (kind, at)
            ) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS totals (
                what TEXT, day INTEGER, n INTEGER, PRIMARY KEY (what, day)
            ) WITHOUT ROWID;
            """,
        )

    def known(self, updates: Sequence[Update]) -> set[tuple[str, int]]:
        return set(self.states([(u.package, u.rev) for u in updates]))

    def states(self, keys: Sequence[tuple[str, int]]) -> dict[tuple[str, int], State]:
        asked = orjson.dumps(keys).decode()
        rows = self._file.read(
            """
            SELECT package, rev, state FROM json_each(?) AS asked
            JOIN lines ON package = asked.value ->> 0 AND rev = asked.value ->> 1
            """,
            asked,
        )
        return {(package, rev): State(state) for package, rev, state in rows}

    def announce(self, update: Update, next_at: float) -> bool:
        line = Entry(update, next_at=next_at, log=[(update.seen_at, SEEN)])
        with self._file.change() as db:
            if _find(db, update) is not None:
                return False
            _store(db, line)
        return True

    def find(self, package: str, rev: int) -> Entry | None:
        rows = self._file.read("SELECT body FROM lines WHERE package = ? AND rev = ?", package, rev)
        return _entry(rows[0][0]) if rows else None

    def history(self, package: str) -> list[Entry]:
        rows = self._file.read("SELECT body FROM lines WHERE package = ? ORDER BY rev", package)
        return [_entry(body) for (body,) in rows]

    def start(self, update: Update, who: str, now: float, hold: float = 0.0) -> Entry:
        with self._file.change() as db:
            line = _find(db, update) or Entry(update)
            line.start(who, now, hold)
            _store(db, line)
        return line

    def note(self, update: Update, event: str, now: float, next_at: float) -> None:
        with self._line(update) as line:
            line.sign_off(event, now, next_at, tries=1)

    def release(self, update: Update, event: str, now: float, next_at: float) -> None:
        with self._line(update) as line:
            line.sign_off(event, now, next_at, tries=0)

    def settle(
        self, update: Update, state: State, now: float, *, got_rev: int | None, reason: str = ""
    ) -> bool:
        with self._line(update) as line:
            return line.settle(state, now, got_rev, reason)

    def reopen(self, update: Update, now: float) -> bool:
        with self._line(update) as line:
            return line.reopen(now)

    # Both of these name the state in the question itself: only then is the small index used.

    def count(self, state: State) -> int:
        assert state in (State.OPEN, State.PARKED)
        [(n,)] = self._file.read(f"SELECT count(*) FROM lines WHERE state = '{state.value}'")
        return int(n)

    def oldest(self, state: State, most: int) -> list[Entry]:
        assert state in (State.OPEN, State.PARKED)
        rows = self._file.read(
            f"SELECT body FROM lines WHERE state = '{state.value}' ORDER BY seen_at LIMIT ?", most
        )
        return [_entry(body) for (body,) in rows]

    def everything(self) -> Iterator[Entry]:
        for (body,) in self._file.read("SELECT body FROM lines"):
            yield _entry(body)

    def load_position(self) -> Position | None:
        rows = self._file.read("SELECT body FROM place")
        if not rows:
            return None
        x = orjson.loads(rows[0][0])
        return Position(**{**x, "trail": tuple((t, seq) for t, seq in x["trail"])})

    def save_position(self, position: Position, previous: Position | None) -> bool:
        body = orjson.dumps(asdict(position))
        with self._file.change() as db:
            there = db.execute("SELECT seq FROM place").fetchone()
            if (there[0] if there else None) != (previous.seq if previous else None):
                return False
            db.execute("REPLACE INTO place VALUES (1, ?, ?)", (position.seq, body))
        return True

    def add_up(self, what: str, day: int, n: int) -> None:
        with self._file.change() as db:
            db.execute(
                "INSERT INTO totals VALUES (?, ?, ?) ON CONFLICT DO UPDATE SET n = n + excluded.n",
                (what, day, n),
            )

    def added_up(self, what: str, since_day: int) -> dict[int, int]:
        asked = "SELECT day, n FROM totals WHERE what = ? AND day >= ?"
        return dict(self._file.read(asked, what, since_day))

    def keep_report(self, kind: str, at: float, body: dict[str, Any]) -> None:
        with self._file.change() as db:
            db.execute("REPLACE INTO reports VALUES (?, ?, ?)", (kind, at, orjson.dumps(body)))

    def reports(self, kind: str, most: int) -> list[dict[str, Any]]:
        rows = self._file.read(
            "SELECT at, body FROM reports WHERE kind = ? ORDER BY at DESC LIMIT ?", kind, most
        )
        return [{"at": at, **orjson.loads(body)} for at, body in rows]

    @contextmanager
    def _line(self, update: Update) -> Iterator[Entry]:
        with self._file.change() as db:
            line = _find(db, update)
            if line is None:
                raise KeyError(f"{update.package} {update.rev} has no line")
            yield line
            _store(db, line)


def _find(db: sqlite3.Connection, update: Update) -> Entry | None:
    asked = "SELECT body FROM lines WHERE package = ? AND rev = ?"
    row = db.execute(asked, (update.package, update.rev)).fetchone()
    return _entry(row[0]) if row else None


def _store(db: sqlite3.Connection, line: Entry) -> None:
    u = line.update
    values = (u.package, u.rev, line.state.value, u.seen_at, orjson.dumps(asdict(line)))
    db.execute("REPLACE INTO lines VALUES (?, ?, ?, ?, ?)", values)


def _entry(body: bytes) -> Entry:
    x = orjson.loads(body)
    log = [(t, event) for t, event in x["log"]]
    return Entry(**{**x, "update": Update(**x["update"]), "state": State(x["state"]), "log": log})


class DiskRaw:
    def __init__(self, folder: Path) -> None:
        self._file = _File(
            folder / "raw.db",
            """
            CREATE TABLE IF NOT EXISTS pages (id INTEGER PRIMARY KEY, seen_at REAL, body BLOB);
            CREATE INDEX IF NOT EXISTS page_time ON pages (seen_at);
            CREATE TABLE IF NOT EXISTS records (
                package TEXT, rev INTEGER, body BLOB, PRIMARY KEY (package, rev)
            );
            """,
        )

    def keep_page(self, updates: Sequence[Update]) -> None:
        body = gzip.compress(orjson.dumps([asdict(u) for u in updates]), mtime=0)
        with self._file.change() as db:
            db.execute(
                "INSERT INTO pages (seen_at, body) VALUES (?, ?)", (updates[0].seen_at, body)
            )

    def keep_record(self, update: Update, record: Record) -> None:
        body = gzip.compress(orjson.dumps(record), mtime=0)
        with self._file.change() as db:
            db.execute(
                "REPLACE INTO records VALUES (?, ?, ?)", (record["_id"], record["rev"], body)
            )

    def pages(self, since: float = 0.0) -> Iterable[list[Update]]:
        rows = self._file.read("SELECT id FROM pages WHERE seen_at >= ? ORDER BY id", since)
        for (n,) in rows:
            [(body,)] = self._file.read("SELECT body FROM pages WHERE id = ?", n)
            yield [Update(**x) for x in orjson.loads(gzip.decompress(body))]

    def kept(self, package: str | None = None) -> Iterable[Record]:
        of = "" if package is None else "WHERE package = ?"
        some = () if package is None else (package,)
        for key in self._file.read(f"SELECT package, rev FROM records {of} ORDER BY rowid", *some):
            # Not by the number of the row: that changes when a worker keeps the same record again.
            one = "SELECT body FROM records WHERE package = ? AND rev = ?"
            [(body,)] = self._file.read(one, *key)
            yield orjson.loads(gzip.decompress(body))
