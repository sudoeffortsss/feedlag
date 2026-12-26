"""The night was counted before, in Python and from the raw records. The SQL has to say the same."""

import sqlite3
from pathlib import Path

import pytest

from feedlag.adapters.disk import DiskLedger, DiskRaw
from feedlag.core.people import People
from feedlag.core.record import build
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
