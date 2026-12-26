"""The comparison itself: a real run on this machine, and logs in the shapes clouds give them."""

from __future__ import annotations

import json
import os
import re
import sys
import time
import tomllib
from pathlib import Path
from typing import Any

import pytest

from compare import measure as m

ROOT = Path(__file__).parents[1]
PLACES = tomllib.loads((ROOT / "compare/places.toml").read_text())
CLOUDS = [name for name in PLACES if name != "local"]
WORK = {"tape": "t", "records": "r"}


def line(what: str, at: float, run: str = "a", **more: object) -> dict[str, Any]:
    return {"feedlag": what, "run": run, "at": at, **more}


def test_a_real_run_on_this_machine(tmp_path: Path) -> None:
    """Started, read and stopped with the same kind of commands as in a cloud."""
    words = {"python": sys.executable, "folder": str(tmp_path), "seconds": "0.2"}
    result = m.one_run(m.fill_in(PLACES["local"], words), m.shell, 0.2, time.time)
    assert 0 < result["started_in"] < 30
    assert 0 < result["loaded_in"] < 30
    assert result["updates"] > 0
    assert result["slowest_round"] <= result["per_second"] <= result["fastest_round"]
    # It was told to stay, so only our stop can have ended it.
    assert ends_soon(int((tmp_path / "pid").read_text()))


def ends_soon(pid: int) -> bool:
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.1)
    return False


def test_our_lines_are_found_however_a_cloud_wraps_them() -> None:
    ours = [line("up", 1.0), line("done", 2.0)]
    plain = "\n".join(json.dumps(x) for x in ours)
    google = json.dumps([{"insertId": "x", "jsonPayload": x, "severity": "INFO"} for x in ours])
    azure = "\n".join(
        json.dumps({"TimeStamp": "2026-12-26T05:00:00", "Log": json.dumps(x)}) for x in ours
    )
    noise = '{"TimeStamp": "2026-12-26T05:00:00", "Log": "Connecting to the container..."}\n'
    for log in (plain, google, azure, noise + azure, plain + "\nKilled"):
        assert m.reports(log) == ours
    assert m.reports("") == m.reports("[]") == []


class Cloud:
    """Answers commands from a script. Each command takes one second, and `now` is its clock."""

    def __init__(self, *logs: list[dict[str, Any]]) -> None:
        self.logs, self.time, self.asked = list(logs), 100.0, list[str]()

    def shell(self, command: str) -> str:
        self.time += 1
        self.asked.append(command)
        if command != "log":
            return ""
        return json.dumps(self.logs.pop(0) if len(self.logs) > 1 else self.logs[0])

    def now(self) -> float:
        return self.time


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    if "real_run" not in request.node.name:
        monkeypatch.setattr("compare.measure.time.sleep", lambda _: None)


FOUR = {"ask": "ask", "start": "start", "log": "log", "stop": "stop"}


def test_what_the_tool_itself_needs_is_not_the_clouds_fault() -> None:
    # Asked at 101, after one second for the harmless question. The job says it was up at 105.5.
    after = [line("up", 105.5), line("ready", 106.0), line("done", 166.0, per_second=900.0)]
    cloud = Cloud([], after[:1], after)
    result = m.one_run(FOUR, cloud.shell, 60, cloud.now)
    assert result == {"tool": 1.0, "started_in": 3.5, "loaded_in": 0.5, "per_second": 900.0}
    assert cloud.asked == ["ask", "start", "log", "log", "log", "stop"]


def test_an_older_run_in_the_same_log_is_not_taken_for_this_one() -> None:
    older = [line("up", 40.0, "old"), line("ready", 41.0, "old"), line("done", 99.0, "old")]
    ours = [line("up", 103.0, "new"), line("ready", 104.0, "new")]
    done = line("done", 164.0, "new", per_second=1.0)
    result = m.one_run(
        FOUR,
        Cloud(older, older + ours, [*older, *ours, done]).shell,
        60,
        iter([100.0, 101.0] + [102.0] * 9).__next__,
    )
    assert result["started_in"] == 1.0


def test_it_is_stopped_even_if_nothing_ever_comes_back() -> None:
    """Both clouds charge for a machine that sits there."""
    cloud = Cloud([line("up", 105.0)])
    with pytest.raises(RuntimeError, match="only \\['up'\\]"):
        m.one_run(FOUR, cloud.shell, 60, cloud.now)
    assert cloud.asked[-1] == "stop"


def test_the_price_of_a_million_updates() -> None:
    # One processor and two GiB: 0.000011244 + 2 x 0.000001235 = 0.000013714 dollars a second.
    # At 1,000 updates a second, a million take 1,000 seconds.
    assert m.dollars_per_million(PLACES["google"], 1_000) == pytest.approx(0.013714)
    assert m.dollars_per_million(PLACES["azure"], 1_000) == pytest.approx(0.03)
    assert m.dollars_per_million(PLACES["local"], 1_000) is None


def test_a_place_that_was_never_measured_stays_empty() -> None:
    run = {"place": "google", "started_in": 2.0, "loaded_in": 0.5, "per_second": 1000.0, **WORK}
    shown = m.table(PLACES, [run, {**run, "started_in": 9.0}, {**run, "started_in": 3.0}])
    assert "| google | 3.00 s | 0.50 s | 1,000 | $0.0137 | 3 |" in shown
    assert "| azure | | | | | 0 |" in shown


def test_runs_that_did_different_work_are_not_compared() -> None:
    run = {"place": "google", "started_in": 2.0, "loaded_in": 0.5, "per_second": 1.0, **WORK}
    with pytest.raises(SystemExit, match="did not all do the same work"):
        m.table(PLACES, [run, {**run, "place": "azure", "records": "other"}])


@pytest.mark.parametrize("cloud", CLOUDS)
def test_infra_tells_us_every_word_we_need(cloud: str) -> None:
    told = set(re.findall(r'^output "(\w+)"', (ROOT / f"infra/{cloud}/main.tf").read_text(), re.M))
    commands = " ".join(v for v in PLACES[cloud].values() if isinstance(v, str))
    assert set(re.findall(r"{(\w+)}", commands)) == told
