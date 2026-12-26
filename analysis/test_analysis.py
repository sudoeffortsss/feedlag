"""The night was counted before, in Python and from the raw records. The SQL has to say the same."""

import sqlite3
from pathlib import Path

import pytest

from feedlag.adapters.disk import DiskLedger, DiskRaw
from feedlag.core.people import People
from feedlag.core.record import PLACEHOLDER, Record, build
from feedlag.ports import Position, State, Update
from tests.fakes.npm import document, manifest

from .extract import extract

HERE = Path(__file__).parent


def ask(name: str, tables: Path = HERE / "night.sqlite") -> list[tuple[object, ...]]:
    with sqlite3.connect(f"file:{tables}?mode=ro", uri=True) as db:
        return db.execute((HERE / f"{name}.sql").read_text()).fetchall()


@pytest.mark.parametrize(
    ("name", "column", "total"),
    [("1_per_hour", 1, 20_418), ("2_who_publishes", 1, 18_370), ("6_one_after_the_other", 0, 30)],
)
def test_the_sum_is_the_one_we_had(name: str, column: int, total: int) -> None:
    assert sum(int(str(row[column])) for row in ask(name)) == total


def test_the_single_cases_are_the_ones_we_had() -> None:
    assert len(ask("3_woke_up")) == 50
    assert ask("4_taken_away") == [(29, 59, 303, 45.4, 350.4, 305)]
    assert len({row[0] for row in ask("5_new_owners")}) == 29
    assert [row[:2] for row in ask("6_one_after_the_other")] == [(25, 330), *[(1, 0)] * 5]


def test_the_two_short_answers_to_the_last_number() -> None:
    assert ask("1_per_hour") == [
        (0, 2_088, 1_773),
        (1, 2_912, 2_452),
        (2, 3_880, 3_132),
        (3, 4_616, 3_407),
        (4, 4_052, 3_159),
        (5, 2_870, 2_530),
    ]
    assert ask("2_who_publishes") == [
        ("build system", 10_516, 57.2, 83.4),
        ("account", 7_854, 42.8, 20.6),
    ]


def test_a_folder_becomes_tables_without_a_name_in_them(tmp_path: Path) -> None:
    key, day = b"a test key, sixteen or more", 86_400
    (tmp_path / "people.key").write_bytes(key)
    ledger, raw, started = DiskLedger(tmp_path), DiskRaw(tmp_path), 1_000 * day
    ledger.save_position(Position(1, started), None)
    old, new = (500.0 * day, manifest("ann")), (started + 5.0, manifest("ann"))
    for rev, versions, owners in (
        (3, {"1.0.0": old, "1.1.0": new}, ("ann", "bob")),
        (4, {"1.0.0": old}, ("bob",)),
    ):
        update = Update("left-pad", rev, rev, False, started + rev)
        ledger.announce(update, 0)
        paper = document("left-pad", rev, versions, owners=owners, modified=started + 60 * rev)
        raw.keep_record(update, build(paper, People(key)))
        ledger.settle(update, State.RECORDED, started + 60 * rev, got_rev=rev)
    extract([tmp_path], tmp_path / "out.sqlite", ended=started + 1_000)
    assert ask("3_woke_up", tmp_path / "out.sqlite") == [(1, 500)]
    assert ask("4_taken_away", tmp_path / "out.sqlite")[0][:3] == (1, 1, 235)
    assert [row[2:] for row in ask("5_new_owners", tmp_path / "out.sqlite")] == [("1,2", "2")]
    assert not [
        n for n in (b"left-pad", b"1.1.0", b"ann") if n in (tmp_path / "out.sqlite").read_bytes()
    ]


START = 1_000 * 86_400


def folder_with(home: Path, key: bytes, heard: list[tuple[str, int, float, Record]]) -> Path:
    """What one run leaves behind: package, revision, when it was heard of, and the copy."""
    home.mkdir()
    (home / "people.key").write_bytes(key)
    ledger, raw = DiskLedger(home), DiskRaw(home)
    ledger.save_position(Position(1, START), None)
    for package, rev, at, record in heard:
        update = Update(package, rev, rev, False, START + at)
        ledger.announce(update, 0)
        raw.keep_record(update, record)
        ledger.settle(update, State.RECORDED, START + at + 20, got_rev=rev)
    return home


def test_a_night_with_a_restart_in_it(tmp_path: Path) -> None:
    """Two folders, and each has a key of its own. What both have heard of counts once."""

    def copy(key: bytes, rev: int, at: float, *versions: str) -> Record:
        by = {"1.0.0": manifest("ann"), "1.1.0": manifest("ann")}
        by["1.2.0"] = manifest("GitHub Actions", proof=True)
        out = {"1.0.0": -500.0 * 86_400, "1.1.0": 5.0, "1.2.0": 6.0}
        made = {v: (START + out[v], by[v]) for v in versions}
        return build(document("left-pad", rev, made, modified=START + at), People(key))

    old, new = b"the key of the first run", b"the key of the second run"
    third = copy(old, 3, 10, "1.0.0", "1.1.0", "1.2.0")
    placeholder = third["versions"][0] | {"v": PLACEHOLDER}  # older runs still kept it
    third["versions"].insert(0, placeholder)
    first = [
        ("left-pad", 3, 3.0, third),
        ("left-pad", 4, 20.0, copy(old, 4, 20, "1.0.0", "1.2.0")),
    ]
    again = [
        ("left-pad", 3, 50.0, copy(new, 3, 10, "1.0.0", "1.1.0", "1.2.0")),
        ("left-pad", 5, 60.0, copy(new, 5, 60, "1.0.0", "1.1.0", "1.2.0")),
        ("left-pad", 6, 990.0, copy(new, 6, 5_000, "1.0.0")),  # fetched when the night was over
    ]
    folders = [folder_with(tmp_path / "1", old, first), folder_with(tmp_path / "2", new, again)]
    extract(folders, tmp_path / "out.sqlite", ended=START + 1_000)
    with sqlite3.connect(tmp_path / "out.sqlite") as db:
        heard = db.execute("SELECT rev, heard_at - ? FROM updates", (START,)).fetchall()
        copies = db.execute("SELECT run, rev, versions, owners FROM snapshots").fetchall()
        rest = "version_id, publisher_id, build_system, proof, removed_at"
        versions = db.execute(f"SELECT {rest} FROM versions").fetchall()
    assert heard == [(3, 3), (4, 20), (5, 60), (6, 990)]
    assert copies == [(1, 3, 3, "1"), (1, 4, 2, "1"), (2, 3, 3, "2"), (2, 5, 3, "2")]
    assert versions == [(1, 1, 0, 0, None), (2, 1, 0, 0, None), (3, None, 1, 1, None)]


def test_what_is_ten_minutes_apart_is_one_event(tmp_path: Path) -> None:
    key, heard = b"a test key, sixteen or more", list[tuple[str, int, float, Record]]()
    for package, at in (("one", 100), ("two", 701), ("three", 1_301)):
        for rev, owners, then in ((1, ("ann", "bob"), at - 50), (2, ("bob",), at)):
            paper = document(package, rev, {}, owners=owners, modified=START + then)
            heard.append((package, rev, then, build(paper, People(key))))
    extract([folder_with(tmp_path / "1", key, heard)], tmp_path / "out.sqlite", START + 2_000)
    rows = ask("6_one_after_the_other", tmp_path / "out.sqlite")
    assert [row[:2] for row in rows] == [(2, 600), (1, 0)]
