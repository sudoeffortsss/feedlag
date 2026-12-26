"""A stand-in for npm that misbehaves the way the real one does.

The feed speaks first and the document follows later. New packages answer 404 for a while. Lines
can turn up behind a place that was already read. Only the last line per package is kept.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import orjson

from feedlag.ports import Clock, Page, Reply, Update

DAY = 86_400


def stamp(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def manifest(by: str = "ann", *, script: bool = False, proof: bool = False) -> dict[str, Any]:
    made: dict[str, Any] = {"_npmUser": {"name": by, "email": f"{by}@example.com"}, "dist": {}}
    if script:
        made["scripts"] = {"postinstall": "node setup.js", "test": "true"}
    if proof:
        made["dist"]["attestations"] = {"provenance": {"predicateType": "https://slsa.dev/"}}
    return made


def document(
    name: str,
    rev: int,
    versions: dict[str, tuple[float, dict[str, Any]]],
    *,
    owners: tuple[str, ...] = ("ann",),
    modified: float = 0.0,
) -> dict[str, Any]:
    times = {v: stamp(t) for v, (t, _) in versions.items()}
    return {
        "_id": name,
        "_rev": f"{rev}-{'0' * 32}",
        "name": name,
        "dist-tags": {"latest": list(versions)[-1]} if versions else {},
        "maintainers": [{"name": o, "email": f"{o}@example.com"} for o in owners],
        "versions": {v: m for v, (_, m) in versions.items()},
        "time": {"created": stamp(0), "modified": stamp(modified), **times},
    }


def unpublished(name: str, rev: int, at: float) -> dict[str, Any]:
    return {
        "_id": name,
        "_rev": f"{rev}-{'0' * 32}",
        "name": name,
        "time": {"modified": stamp(at), "unpublished": {"name": "ann", "time": stamp(at)}},
    }


@dataclass
class FakeNpm:
    clock: Clock
    lines: list[tuple[float, Update]] = field(default_factory=list)  # (visible from, line)
    copies: dict[str, list[tuple[float, bytes]]] = field(default_factory=dict)
    busy_until: float = 0.0
    retry_after: str | None = None
    down_until: float = 0.0
    asked: list[tuple[float, str]] = field(default_factory=list)
    seq: int = 1_000

    def change(
        self,
        doc: dict[str, Any],
        at: float,
        *,
        ready_after: float = 0.0,
        shown_after: float = 0.0,
        deleted: bool = False,
    ) -> Update:
        """The feed line appears at `at` (plus `shown_after`), the document `ready_after` later."""
        self.seq += 3
        line = Update(doc["_id"], int(doc["_rev"].split("-")[0]), self.seq, deleted, 0.0)
        self.lines.append((at + shown_after, line))
        self.copies.setdefault(doc["_id"], []).append((at + ready_after, orjson.dumps(doc)))
        return line

    def vanish(self, name: str, rev: int, at: float) -> Update:
        """Deleted outright: the document answers 404 and only the feed knows."""
        self.seq += 3
        line = Update(name, rev, self.seq, True, 0.0)
        self.lines.append((at, line))
        self.copies.setdefault(name, []).append((at, b""))
        return line

    # What the pipeline sees

    def head(self) -> int:
        return max((u.seq for t, u in self.lines if t <= self.clock.now()), default=0)

    def page(self, since: int, most: int) -> Page:
        now = self.clock.now()
        if now < self.down_until:
            raise ConnectionError("the feed is down")
        last = {u.package: u for t, u in self.lines if t <= now}
        rows = sorted((u for u in last.values() if u.seq > since), key=lambda u: u.seq)[:most]
        seen = [Update(u.package, u.rev, u.seq, u.deleted, now) for u in rows]
        # Like the real one: asked beyond the end, it repeats the number it was given.
        return Page(seen, seen[-1].seq if seen else since)

    def document(self, package: str) -> Reply:
        now = self.clock.now()
        self.asked.append((now, package))
        if now < self.busy_until:
            return Reply(429, b"", self.retry_after)
        ready = [body for t, body in self.copies.get(package, []) if t <= now]
        return (
            Reply(200, ready[-1]) if ready and ready[-1] else Reply(404, b'{"error":"not_found"}')
        )
