"""Record a stretch of real npm traffic, and play it back later at any speed.

A tape holds two kinds of lines: what the feed announced and when, and each different copy of a
package document with the moment npm started handing it out. Documents are cut down to the fields
we read. People's names are replaced by user-1, user-2 and so on before anything is written.

Record 30 minutes: python -m tools.tape record afternoon.jsonl.gz --minutes 30

Or cut an hour out of what `feedlag local` has seen, without asking npm anything:
python -m tools.tape cut ~/.feedlag hour.jsonl.gz --start "2026-12-26 01:00" --minutes 60
"""

from __future__ import annotations

import argparse
import gzip
import json
import sqlite3
import threading
import time
from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import orjson

from feedlag.adapters.disk import DiskLedger
from feedlag.adapters.npm import FeedUnavailable, PublicNpm
from feedlag.core import answers
from feedlag.core.answers import Kind
from feedlag.core.record import BUILD_SYSTEMS, RUNS_ON_INSTALL, Record, seconds
from feedlag.ports import Clock, Page, Reply, Update

OLD_VERSIONS = 15
ASK_AGAIN = {Kind.OLDER: 3.0, Kind.MISSING: 20.0, Kind.BUSY: 60.0, Kind.BROKEN: 20.0}


class Aliases:
    """ann -> user-1, every time. The names of people are never written anywhere."""

    def __init__(self) -> None:
        self._known: dict[str, str] = {}
        self._lock = threading.Lock()

    def __call__(self, person: object) -> dict[str, str]:
        name = person.get("name") if isinstance(person, dict) else person
        if name in BUILD_SYSTEMS:
            return {"name": str(name)}
        with self._lock:
            return {"name": self._known.setdefault(str(name), f"user-{len(self._known) + 1}")}


def cut_down(document: dict[str, Any], alias: Aliases, start: float) -> dict[str, Any]:
    """Only what `record.build` reads, with people replaced.

    Long histories are shortened to everything published during the recording plus the 15 versions
    before it. Counting from a fixed moment matters: "the newest 20" would drop one old version each
    time a new one came out, and that would look like a version being pulled.
    """

    def version(m: dict[str, Any]) -> dict[str, Any]:
        small: dict[str, Any] = {}
        if m.get("_npmUser"):
            small["_npmUser"] = alias(m["_npmUser"])
        scripts = m.get("scripts")
        if isinstance(scripts, dict) and (runs := [k for k in RUNS_ON_INSTALL if scripts.get(k)]):
            small["scripts"] = dict.fromkeys(runs, "…")
        for flag in ("hasInstallScript", "gypfile"):
            if m.get(flag):
                small[flag] = True
        dist = m.get("dist")
        if isinstance(dist, dict) and (dist.get("attestations") or {}).get("provenance"):
            small["dist"] = {"attestations": {"provenance": True}}
        return small

    all_times = document.get("time") or {}
    versions = document.get("versions") or {}
    by_time = sorted(versions, key=lambda v: (seconds(all_times.get(v)), v))
    old = [v for v in by_time if seconds(all_times.get(v)) < start]
    kept = set(by_time) - set(old[:-OLD_VERSIONS])
    times = {k: t for k, t in all_times.items() if k in kept or k in ("created", "modified")}
    if isinstance(all_times.get("unpublished"), dict):
        times["unpublished"] = {"time": all_times["unpublished"].get("time")}
    small: dict[str, Any] = {k: document[k] for k in ("_id", "_rev", "name") if k in document}
    small["time"] = times
    if versions:
        small["versions"] = {v: version(m) for v, m in versions.items() if v in kept}
        small["dist-tags"] = {"latest": (document.get("dist-tags") or {}).get("latest")}
    if document.get("maintainers"):
        small["maintainers"] = [alias(p) for p in document["maintainers"]]
    return small


def record(path: Path, minutes: float) -> None:
    npm, alias, lock = PublicNpm(), Aliases(), threading.Lock()
    start, seen = time.time(), set[tuple[str, int]]()
    asked = looks = updates = 0
    place = npm.head()
    timers: list[threading.Timer] = []

    with gzip.open(path, "wt") as tape, ThreadPoolExecutor(6) as pool:

        def write(**line: Any) -> None:
            with lock:
                tape.write(json.dumps(line, separators=(",", ":"), ensure_ascii=False) + "\n")

        def ask(u: Update, last: tuple[int, int | None] | None, tries: int) -> None:
            nonlocal asked
            reply = npm.document(u.package)
            t = round(time.time() - start, 2)
            asked += 1
            got = answers.read(
                reply.status, reply.body, name=u.package, wanted=u.rev, deleted=u.deleted
            )
            what = (reply.status, got.rev)
            if what != last and reply.status in (200, 404):
                document = orjson.loads(reply.body) if reply.status == 200 else None
                write(
                    k="copy",
                    t=t,
                    package=u.package,
                    doc=document and cut_down(document, alias, start),
                )
            if got.kind in ASK_AGAIN and tries < 60:
                timer = threading.Timer(
                    ASK_AGAIN[got.kind], lambda: pool.submit(ask, u, what, tries + 1)
                )
                timers.append(timer)
                timer.start()

        def look(until: float) -> None:
            nonlocal place, looks, updates
            while time.time() < until:
                began = time.time()
                try:
                    page = npm.page(
                        max(0, place - 60), 1_000
                    )  # a little overlap catches late lines
                except FeedUnavailable as error:
                    print("feed:", error)
                    time.sleep(15)
                    continue
                t = round(began - start, 2)
                for u in page.updates:
                    if (u.package, u.rev) in seen:
                        continue
                    seen.add((u.package, u.rev))
                    if looks or u.seq > place:  # the first look only shows what was there before
                        write(
                            k="line", t=t, seq=u.seq, package=u.package, rev=u.rev, gone=u.deleted
                        )
                        pool.submit(ask, u, None, 1)
                        updates += 1
                place, looks = max(place, page.last_seq), looks + 1
                time.sleep(max(0.0, 15 - (time.time() - began)))

        write(k="start", at=round(start, 1), seq=place)
        look(start + minutes * 60)
        while any(t.is_alive() for t in timers):  # let the slow ones finish
            timers[:] = [t for t in timers if t.is_alive()]
            time.sleep(5)
    print(json.dumps({"minutes": minutes, "updates": updates, "questions": asked}))


def full_again(record: Record) -> dict[str, Any]:
    """The part of npm's document that a record was made from. People are still only marks."""

    def stamp(t: int) -> str:
        return datetime.fromtimestamp(t, UTC).isoformat().replace("+00:00", ".000Z")

    versions = {
        x["v"]: {
            **({"_npmUser": {"name": x["by"]}} if x["by"] else {}),
            **({"scripts": {"install": "…"}} if x["script"] else {}),
            **({"dist": {"attestations": {"provenance": True}}} if x["proof"] else {}),
        }
        for x in record["versions"]
    }
    times: dict[str, Any] = {x["v"]: stamp(x["at"]) for x in record["versions"] if x["at"]}
    if record["modified"]:
        times["modified"] = stamp(record["modified"])
    if record["gone_at"] is not None:
        times["unpublished"] = {"time": stamp(record["gone_at"])}
    return {
        "_id": record["_id"],
        "_rev": f"{record['rev']}-0",
        "name": record["_id"],
        "time": times,
        "versions": versions,
        "dist-tags": {"latest": record["latest"]},
        "maintainers": [{"name": mark} for mark in record["owners"]],
    }


def cut(home: Path, path: Path, start: float, minutes: float) -> None:
    """A tape of what a run has seen: each line when it was heard, each answer when it came.

    The run asked about most updates only once, 20 seconds after they were announced. So this tape
    does not know how long npm handed out the older copy before that. A recording does.
    """
    alias, lines, end = Aliases(), list[dict[str, Any]](), start + minutes * 60
    raw = sqlite3.connect(f"file:{home}/raw.db?mode=ro", uri=True)

    def copy(t: float, package: str, document: dict[str, Any] | None) -> None:
        small = document and cut_down(document, alias, start)
        lines.append({"k": "copy", "t": round(t - start, 2), "package": package, "doc": small})

    heard = [e for e in DiskLedger(home).everything() if start <= e.update.seen_at < end]
    for u in sorted((e.update for e in heard), key=lambda u: u.seq):
        t = round(u.seen_at - start, 2)
        lines.append(
            {
                "k": "line",
                "t": t,
                "seq": u.seq,
                "package": u.package,
                "rev": u.rev,
                "gone": u.deleted,
            }
        )
    for u, log in ((e.update, e.log) for e in heard):
        for t, event in log:
            match event.split():
                case ["older:", "got", older, *_]:
                    copy(t, u.package, {"_id": u.package, "_rev": f"{older[:-1]}-0"})
                case ["missing:", *_]:
                    copy(t, u.package, None)
                case [("recorded" | "gone"), "at", "revision", rev]:
                    asked = "SELECT body FROM records WHERE package = ? AND rev = ?"
                    body = raw.execute(asked, (u.package, int(rev))).fetchone()
                    if body is None:
                        continue  # a newer update had covered this one, and npm was not asked
                    record: Record = orjson.loads(gzip.decompress(body[0]))
                    # A 404 has no time in it, so the record got the moment the update was heard.
                    not_found = record["gone_at"] == int(u.seen_at) and not record["versions"]
                    copy(t, u.package, None if not_found else full_again(record))
    first = min(x["seq"] for x in lines if x["k"] == "line") - 1
    with gzip.open(path, "wt") as tape:
        for line in [
            {"k": "start", "at": start, "seq": first, "cut": True},
            *sorted(lines, key=lambda x: x["t"]),
        ]:
            tape.write(json.dumps(line, separators=(",", ":"), ensure_ascii=False) + "\n")
    print(json.dumps({"minutes": minutes, "updates": len(heard), "bytes": path.stat().st_size}))


class TapeNpm:
    """npm as it was during the recording, seen through any clock."""

    def __init__(self, path: Path, clock: Clock, start: float) -> None:
        self.clock, self.start = clock, start
        self.lines: list[tuple[float, Update]] = []
        self.copies: dict[str, tuple[list[float], list[bytes]]] = {}
        with gzip.open(path, "rb") as tape:
            for raw in tape:
                x = orjson.loads(raw)
                if x["k"] == "start":
                    self.first = int(x["seq"])
                elif x["k"] == "line":
                    u = Update(x["package"], x["rev"], x["seq"], x["gone"], 0.0)
                    self.lines.append((x["t"], u))
                else:
                    times, bodies = self.copies.setdefault(x["package"], ([], []))
                    times.append(x["t"])
                    bodies.append(orjson.dumps(x["doc"]) if x["doc"] else b"")
        self.length = max(t for t, _ in self.lines)
        self.questions = 0

    def _now(self) -> float:
        return float(self.clock.now() - self.start)

    def head(self) -> int:
        return max([self.first, *(u.seq for t, u in self.lines if t <= self._now())])

    def page(self, since: int, most: int) -> Page:
        now = self._now()
        last = {u.package: u for t, u in self.lines if t <= now}
        rows = sorted((u for u in last.values() if u.seq > since), key=lambda u: u.seq)[:most]
        at = self.clock.now()
        updates = [Update(u.package, u.rev, u.seq, u.deleted, round(at, 3)) for u in rows]
        return Page(updates, updates[-1].seq if updates else since)

    def document(self, package: str) -> Reply:
        self.questions += 1
        times, bodies = self.copies.get(package, ([], []))
        if not times:
            return Reply(404)
        # Before the first copy was seen we only know that this is what npm was handing out.
        body = bodies[max(0, bisect_right(times, self._now()) - 1)]
        return Reply(200, body) if body else Reply(404)


def main() -> None:
    cli = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    commands = cli.add_subparsers(dest="command", required=True)
    rec = commands.add_parser("record")
    rec.add_argument("path", type=Path)
    rec.add_argument("--minutes", type=float, default=30)
    out = commands.add_parser("cut")
    out.add_argument("home", type=Path)
    out.add_argument("path", type=Path)
    out.add_argument("--start", type=datetime.fromisoformat, required=True, help="local time")
    out.add_argument("--minutes", type=float, default=60)
    given = cli.parse_args()
    given.path.parent.mkdir(parents=True, exist_ok=True)
    if given.command == "cut":
        cut(given.home.expanduser(), given.path, given.start.timestamp(), given.minutes)
    else:
        record(given.path, given.minutes)


if __name__ == "__main__":
    main()
