"""Puts what `feedlag local` has recorded into three small tables. Packages, versions and people are
only numbers in them.

python -m analysis.extract <until, in seconds since 1970> <folder> [<folder> ...] night.sqlite

If the program went on in another folder after a restart, name both, the older one first. They are
only read, and npm is not asked anything.
"""

import gzip
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

from feedlag.core.people import People
from feedlag.core.record import BUILD_SYSTEMS, PLACEHOLDER

TABLES = """
CREATE TABLE night (began INTEGER, ended INTEGER);
CREATE TABLE updates (package_id INTEGER, rev INTEGER, heard_at INTEGER, recorded_at INTEGER);
CREATE TABLE snapshots (run INTEGER, package_id INTEGER, rev INTEGER, changed_at INTEGER,
  versions INTEGER, owners TEXT, gone INTEGER);
CREATE TABLE versions (package_id INTEGER, version_id INTEGER, published_at INTEGER,
  publisher_id INTEGER, build_system INTEGER, proof INTEGER, removed_at INTEGER);
"""


def extract(folders: list[Path], target: Path, ended: int) -> None:
    ledgers = [_read(folder / "ledger.db") for folder in folders]
    raw = [_read(folder / "raw.db") for folder in folders]
    place = json.loads(ledgers[0].execute("SELECT body FROM place").fetchone()[0])
    began, lines = int(place["watching_since"]), dict[tuple[str, int], tuple[float, float | None]]()
    for ledger in ledgers:
        for (body,) in ledger.execute("SELECT body FROM lines"):
            line = json.loads(body)
            key, now = (line["update"]["package"], line["update"]["rev"]), line["update"]["seen_at"]
            heard, done = lines.get(key, (now, None))
            lines[key] = min(heard, now), done or line["settled_at"]
    updates = sorted((t, *key, done) for key, (t, done) in lines.items() if t < ended + 1)
    packages = {name: n for n, name in enumerate(dict.fromkeys(p for _, p, _, _ in updates), 1)}
    machines = [_marks(folder) for folder in folders]
    people = dict[tuple[int, str], int]()  # every run has a key of its own, so nobody is in two

    target.unlink(missing_ok=True)
    db, count = sqlite3.connect(target), 0
    db.executescript(TABLES)
    db.execute("INSERT INTO night VALUES (?, ?)", (began, ended))
    rows = [(packages[p], rev, int(t), int(done) if done else None) for t, p, rev, done in updates]
    db.executemany("INSERT INTO updates VALUES (?, ?, ?, ?)", rows)
    for package, n in packages.items():
        known = dict[str, list[Any]]()  # version: when, by whom, by a machine, with proof, removed
        for run, rev, record in _copies(raw, package, ended):
            owners = sorted(people.setdefault((run, o), len(people) + 1) for o in record["owners"])
            gone, there = record["gone_at"], {v["v"] for v in record["versions"]}
            size, owned_by = len(there), ",".join(map(str, owners))
            copy = run + 1, n, rev, record["modified"], size, owned_by, gone is not None
            db.execute("INSERT INTO snapshots VALUES (?, ?, ?, ?, ?, ?, ?)", copy)
            for v in record["versions"]:
                machine = v["by"] in machines[run]
                by = (run, v["by"]) if v["by"] and not machine else None
                known.setdefault(v["v"], [v["at"], by, machine, v["proof"], None])[4] = None
            for name in known.keys() - there:
                known[name][4] = known[name][4] or (record["modified"] if gone is None else gone)
        before = max(((v[0], name) for name, v in known.items() if v[0] <= began), default=None)
        for name in sorted(known, key=lambda name: (known[name][0], name)):
            at, by, machine, proof, removed = known[name]
            if at > began or removed or (at, name) == before:
                count, who = count + 1, by and people.setdefault(by, len(people) + 1)
                version = n, count, at, who, machine, proof, removed
                db.execute("INSERT INTO versions VALUES (?, ?, ?, ?, ?, ?, ?)", version)
    db.commit()
    db.close()


def _read(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=60)


def _marks(folder: Path) -> set[str]:
    """Build systems by name and, from older runs, by the mark they had then."""
    people = People((folder / "people.key").read_bytes())
    return {*BUILD_SYSTEMS, *map(people.mark, BUILD_SYSTEMS)}


def _copies(raw: list[sqlite3.Connection], package: str, ended: int) -> Any:
    asked = "SELECT rev, body FROM records WHERE package = ? ORDER BY rev"
    for run, db in enumerate(raw):
        for rev, body in db.execute(asked, (package,)):
            record = json.loads(gzip.decompress(body))
            first = next(iter(record["versions"]), None)
            if first and first["v"] == PLACEHOLDER and not first["script"]:
                del record["versions"][0]  # npm's own, which older runs still kept
            if record["modified"] <= ended:
                yield run, rev, record


if __name__ == "__main__":
    until, *folders, last = sys.argv[1:]
    extract([Path(folder) for folder in folders], Path(last), int(until))
