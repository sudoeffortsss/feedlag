"""The last check before a release is only worth something if it can say no."""

from __future__ import annotations

import gzip
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import orjson
import pytest

from release import replay
from tests.fakes.npm import DAY, document, manifest

AT = 1_800_000_000.0


def tape(path: Path, lines: list[dict[str, Any]]) -> Path:
    with gzip.open(path, "wt") as out:
        for line in [{"k": "start", "at": AT, "seq": 100}, *lines]:
            out.write(json.dumps(line) + "\n")
    return path


def update(t: float, seq: int, name: str, rev: int) -> dict[str, Any]:
    return {"k": "line", "t": t, "seq": seq, "package": name, "rev": rev, "gone": False}


def copy(t: float, name: str, rev: int, versions: int) -> dict[str, Any]:
    made = {f"1.{n}.0": (AT - DAY + n, manifest()) for n in range(versions)}
    return {"k": "copy", "t": t, "package": name, "doc": document(name, rev, made, modified=AT)}


@pytest.fixture
def small(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Two packages. One of them is announced 40 seconds before npm has the document."""
    monkeypatch.setattr(replay, "EXPECTED", tmp_path / "expected")
    (tmp_path / "expected").mkdir()
    return tape(
        tmp_path / "small.jsonl.gz",
        [
            update(10, 101, "on-time", 5),
            copy(10, "on-time", 5, 3),
            update(12, 104, "late", 9),
            copy(12, "late", 8, 1),
            copy(52, "late", 9, 2),
        ],
    )


def test_the_same_code_gives_the_same_bytes(small: Path) -> None:
    assert replay.main(["accept", str(small)]) == 0
    assert replay.main(["check", str(small)]) == 0
    said = {n: orjson.loads(line) for n, line in replay.load(replay.EXPECTED / small.name).items()}
    assert said.pop(replay.BOOKS)["recorded"] == 2
    assert {name: record["rev"] for name, record in said.items()} == {"late": 9, "on-time": 5}


def test_one_different_byte_is_enough(small: Path, capsys: pytest.CaptureFixture[str]) -> None:
    replay.main(["accept", str(small)])
    kept = replay.EXPECTED / small.name
    body = gzip.decompress(kept.read_bytes())
    assert body.count(b'"rev":9') == 1
    kept.write_bytes(gzip.compress(body.replace(b'"rev":9', b'"rev":8')))
    assert replay.main(["check", str(small)]) == 1
    said = capsys.readouterr().out
    assert "1 of 3 lines are different" in said
    assert '-  "rev": 8' in said
    assert '+  "rev": 9' in said


def test_a_record_too_many_or_too_few_is_a_difference() -> None:
    a, b = {"x": b'{"_id":"x"}'}, {"y": b'{"_id":"y"}'}
    assert len(replay.differences(a, b)) == 2
    assert replay.differences(a, a) == []


def test_same_content_in_other_bytes_is_a_difference() -> None:
    [said] = replay.differences({"x": b'{"_id":"x"}'}, {"x": b'{"_id": "x"}'})
    assert "different bytes" in said


def test_nothing_to_compare_with_does_not_pass(small: Path) -> None:
    assert replay.main(["check", str(small)]) == 1


def test_an_update_that_never_ends_stops_the_release(tmp_path: Path) -> None:
    """Nothing is hidden behind matching bytes: the books must balance too."""
    broken = tape(tmp_path / "broken.jsonl.gz", [update(10, 101, "a", 2), copy(10, "a", 2, 1)])
    fine = replay.records_after(broken)
    assert list(fine) == [replay.BOOKS, "a"]

    def forgets(*_: object, **__: object) -> bool:
        return False

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("feedlag.adapters.memory.MemoryLedger.settle", forgets)
        with pytest.raises(replay.NotFinished):
            replay.records_after(broken)


# A version with a mistake in it, handed to the check the way the real pipeline does it.
#
# A replay has a single worker, so it cannot show what happens when two of them get in each other's
# way. The worker's own tests have to cover that.
MISTAKES = [
    (
        "names no change at all",
        "core/changes.py",
        "    return found\n",
        "    return []\n",
    ),
    (
        "does not see scripts that run on install",
        "core/changes.py",
        'if x["script"] and came_before',
        "if False and came_before",
    ),
    (
        "compares with the last one by date, not by version",
        "core/changes.py",
        'came_before = semver.previous(x["v"], so_far)',
        'came_before = max(so_far, key=lambda y: so_far[y]["at"])',
    ),
    (
        "overlooks whoever takes the name of npm's placeholder",
        "core/record.py",
        'versions.sort(key=lambda x: (x["at"], x["v"]))',
        'versions.sort(key=lambda x: (x["v"] != PLACEHOLDER, x["at"], x["v"]))',
    ),
    (
        "forgets what a removed package looked like",
        "core/changes.py",
        'merged["versions"], merged["owners"] = old["versions"], old["owners"]',
        "pass",
    ),
    (
        "takes the old copy",
        "core/answers.py",
        "if found < wanted:",
        "if False:",
    ),
    (
        "asks npm right away, and so more often",
        "core/waits.py",
        "FIRST = 20.0",
        "FIRST = 0.0",
    ),
    (
        "asks for brand new packages too early",
        "core/waits.py",
        "FIRST_FOR_NEW = 400.0",
        "FIRST_FOR_NEW = 20.0",
    ),
    (
        "gives up after three questions",
        "core/waits.py",
        "Kind.MISSING: 16",
        "Kind.MISSING: 3",
    ),
    (
        "asks again although it already has a newer copy",
        "worker.py",
        'if held is not None and held["rev"] >= update.rev:',
        "if False:",
    ),
    (
        "never looks back at the feed",
        "poller.py",
        "            self.reread()\n",
        "            pass\n",
    ),
]


@pytest.mark.parametrize(
    ("where", "right", "wrong"), [m[1:] for m in MISTAKES], ids=[m[0] for m in MISTAKES]
)
def test_a_version_with_a_mistake_is_stopped(
    tmp_path: Path, where: str, right: str, wrong: str
) -> None:
    root = Path(__file__).parents[1]
    shutil.copytree(root / "src", tmp_path / "src", ignore=shutil.ignore_patterns("__pycache__"))
    file = tmp_path / "src" / "feedlag" / where
    code = file.read_text()
    assert code.count(right) == 1, "this line has changed: find another way to break the same thing"
    file.write_text(code.replace(right, wrong))
    done = subprocess.run(
        [sys.executable, "-m", "release.replay", "check", "cases"],
        cwd=root,
        env={**os.environ, "PYTHONPATH": f"{tmp_path / 'src'}:{root}"},
        capture_output=True,
        text=True,
    )
    said = done.stdout + done.stderr
    assert done.returncode == 1, said
    assert "lines are different" in said or "NotFinished" in said, said  # and not a broken copy


def test_the_version_without_a_mistake_is_not() -> None:
    assert replay.main(["check", "cases"]) == 0
