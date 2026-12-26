"""The recorder: what goes on a tape, and that nobody's name does."""

import gzip
import random
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import orjson
import pytest

from feedlag.adapters.disk import DiskLedger, DiskRaw
from feedlag.adapters.memory import JumpClock
from feedlag.onebox import OneBox
from feedlag.ports import Page, Reply, Update
from feedlag.worker import Worker
from tests.fakes.npm import DAY, FakeNpm, document, manifest
from tools import first_answer, right_away, tape

from .test_whole_run import PEOPLE, START, busy_afternoon


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> JumpClock:
    clock = JumpClock(START)
    # Only the recorder's own clock. Other threads of the test run must not move it.
    monkeypatch.setattr(tape, "time", SimpleNamespace(time=clock.now, sleep=clock.sleep))
    return clock


def recorded(npm: FakeNpm, path: Path, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    monkeypatch.setattr(tape, "PublicNpm", lambda: npm)
    monkeypatch.setattr(tape, "ASK_AGAIN", {})  # its timers run on real time
    tape.record(path, minutes=2)
    with gzip.open(path, "rb") as lines:
        return [orjson.loads(line) for line in lines]


def test_only_what_happened_during_the_recording(
    clock: JumpClock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    npm = FakeNpm(clock)
    for n in range(5):  # npm shows these as well, and they are older than the recording
        npm.change(document(f"before-{n}", 3, {"1.0.0": (DAY, manifest())}), START - 60)
    npm.change(document("during", 3, {"1.0.0": (DAY, manifest())}), START + 40)
    npm.change(document("late", 3, {"1.0.0": (DAY, manifest())}), START + 41, shown_after=30)
    npm.change(document("quick", 3, {"1.0.0": (DAY, manifest())}), START + 42)
    lines = [x for x in recorded(npm, tmp_path / "t.gz", monkeypatch) if x["k"] == "line"]
    assert [(x["package"], x["t"]) for x in lines] == [("during", 45), ("quick", 45), ("late", 75)]


def test_no_name_or_address_on_the_tape(
    clock: JumpClock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    npm = FakeNpm(clock)
    npm.change(document("first", 1, {}), START - 60)
    made = {"1.0.0": (DAY, manifest("zelda")), "1.1.0": (DAY + 1, manifest("yorick"))}
    npm.change(document("p", 3, made, owners=("zelda", "yorick")), START + 20)
    path = tmp_path / "t.gz"
    [copy] = [x for x in recorded(npm, path, monkeypatch) if x["k"] == "copy"]
    assert not [s for s in (b"zelda", b"yorick", b"@") if s in gzip.decompress(path.read_bytes())]
    assert copy["doc"]["versions"]["1.0.0"]["_npmUser"] == copy["doc"]["maintainers"][0]


def test_playing_a_tape_gives_back_what_was_recorded(tmp_path: Path) -> None:
    path, doc = tmp_path / "t.gz", {"_id": "p", "_rev": "5-a", "name": "p"}
    lines = [
        {"k": "start", "at": START, "seq": 100},
        {"k": "line", "t": 10, "seq": 103, "package": "p", "rev": 5, "gone": False},
        {"k": "copy", "t": 11, "package": "p", "doc": {**doc, "_rev": "4-a"}},
        {"k": "copy", "t": 15, "package": "p", "doc": doc},
        {"k": "copy", "t": 40, "package": "p", "doc": None},
    ]
    path.write_bytes(gzip.compress(b"\n".join(orjson.dumps(x) for x in lines)))
    clock = JumpClock(START)
    npm = tape.TapeNpm(path, clock, START)

    def at(t: float) -> tuple[Page, Reply]:
        clock.time = START + t
        return npm.page(100, 10), npm.document("p")

    assert at(5) == (Page([], 100), Reply(200, orjson.dumps({**doc, "_rev": "4-a"})))
    assert at(12)[0].updates == [Update("p", 5, 103, False, START + 12)]
    assert orjson.loads(at(20)[1].body) == doc
    assert at(41)[1] == Reply(404)


def test_what_handling_it_right_away_would_get_wrong(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def doc(name: str, rev: int) -> dict[str, Any]:
        return document(name, rev, {"1.0.0": (DAY, manifest())})

    lines: list[dict[str, Any]] = [{"k": "start", "at": START, "seq": 100}]
    lines.append({"k": "line", "t": 5, "seq": 99, "package": "before", "rev": 5, "gone": 0})
    for n, (name, rev) in enumerate([("ready", 5), ("behind", 5), ("new", 3)]):
        lines.append({"k": "line", "t": 5, "seq": 103 + n, "package": name, "rev": rev, "gone": 0})
    lines += [
        {"k": "copy", "t": 6, "package": "ready", "doc": doc("ready", 5)},
        {"k": "copy", "t": 6, "package": "behind", "doc": doc("behind", 4)},
        {"k": "copy", "t": 12, "package": "behind", "doc": doc("behind", 5)},
        {"k": "copy", "t": 6, "package": "new", "doc": None},
        {"k": "copy", "t": 90, "package": "new", "doc": doc("new", 3)},
    ]
    path = tmp_path / "t.gz"
    path.write_bytes(gzip.compress(b"\n".join(orjson.dumps(x) for x in lines)))
    assert right_away.main(path) == 0
    assert capsys.readouterr().out.splitlines() == [
        "handled right away: 2 of 3 wrong",
        "     1 stored the copy from before the update",
        "     1 npm said 404, so nothing was stored",
        "through the pipeline: 0 of 3 wrong, 4 questions to npm",
    ]


@pytest.mark.parametrize("seed", range(3))
def test_an_hour_cut_out_of_a_run_ends_in_the_same_records(tmp_path: Path, seed: int) -> None:
    """Run some traffic, make a tape of what that run saw, and run the tape."""
    clock = JumpClock(START)
    npm = busy_afternoon(clock, seed)
    ledger, raw = DiskLedger(tmp_path), DiskRaw(tmp_path)
    for store in (ledger, raw):  # thousands of writes, and no power cut to be afraid of
        store._file._db.execute("PRAGMA synchronous = OFF")
    first = OneBox(npm, clock, PEOPLE, ledger=ledger, raw=raw)  # type: ignore[arg-type]
    first.run(START + 3_600)

    path = tmp_path / "hour.jsonl.gz"
    tape.cut(tmp_path, path, START, 60)
    marks = [PEOPLE.mark(name).encode() for name in ("ann", "bob", "cat", "dan")]
    assert not [m for m in marks if m in gzip.decompress(path.read_bytes())]

    with pytest.raises(SystemExit, match="never asked right away"):
        right_away.main(path)

    clock = JumpClock(START)
    again = OneBox(tape.TapeNpm(path, clock, START), clock, PEOPLE)
    again.run(START + 3_600)

    def seen(box: OneBox) -> dict[str, Any]:
        """Everything but who it was: the tape has other names for them."""
        return {
            name: (
                r["rev"],
                r["gone_at"] is None,
                r["latest"],
                len(r["owners"]),
                [(v["v"], v["at"], v["script"], v["proof"]) for v in r["versions"]],
                [(c["kind"], c.get("version"), c["from_rev"], c["to_rev"]) for c in r["changes"]],
            )
            for name, r in box.records.packages.items()
        }

    assert len(seen(first)) > 30
    assert seen(again) == seen(first)
    ended = {(e.update.package, e.update.rev): e.state for e in ledger.everything()}
    assert {(e.update.package, e.update.rev): e.state for e in again.ledger.everything()} == ended


def test_a_worker_that_stores_nothing_gets_everything_wrong(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The count has to look at what is stored, not at what the worker says about it."""
    monkeypatch.setattr(Worker, "_save", lambda self, fresh: fresh["rev"])
    made = document("p", 5, {"1.0.0": (DAY, manifest())})
    lines = [
        {"k": "start", "at": START, "seq": 100},
        {"k": "line", "t": 5, "seq": 103, "package": "p", "rev": 5, "gone": False},
        {"k": "copy", "t": 6, "package": "p", "doc": made},
    ]
    path = tmp_path / "t.gz"
    path.write_bytes(gzip.compress(b"\n".join(orjson.dumps(x) for x in lines)))
    right_away.main(path)
    assert "through the pipeline: 1 of 1 wrong" in capsys.readouterr().out


def test_the_first_answer_to_one_update_of_every_page(
    clock: JumpClock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    raw, npm = DiskRaw(tmp_path), FakeNpm(clock)
    raw.keep_page([Update("before", 1, 1, False, START - 5)])
    for n, ready_after in enumerate([0, 0, 30, 0]):
        npm.change(document(f"p{n}", 4, {"1.0.0": (DAY, manifest())}), START - 90)
        npm.change(
            document(f"p{n}", 5, {"1.0.0": (DAY, manifest())}), START, ready_after=ready_after
        )
    pages = iter([[0, 0, 0], [2, 2], [1]])

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        if (page := next(pages, None)) is not None:
            raw.keep_page([Update(f"p{n}", 5, 7, False, clock.now()) for n in page])

    monkeypatch.setattr(first_answer, "time", SimpleNamespace(time=clock.now, sleep=sleep))
    out = tmp_path / "answers.jsonl"
    first_answer.watch(tmp_path, out, 0.001, npm, random.Random(1))
    lines = [orjson.loads(line) for line in out.read_bytes().splitlines()]
    assert [(x["package"], x["page"], x["answer"], x["got"]) for x in lines] == [
        ("p0", 3, "ready", 5),
        ("p2", 2, "older", 4),
        ("p1", 1, "ready", 5),
    ]
    assert first_answer.main(["count", str(out)]) == 0
    said = capsys.readouterr().out
    assert "1 of them, 33%, did not get what had been announced" in said
    assert said.endswith("by its number of lines: 33%\n")  # two lines of six
