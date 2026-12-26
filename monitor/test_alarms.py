"""An alarm on a number that no program reports would never ring, and nobody would notice."""

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from prometheus_client import REGISTRY

from feedlag import metrics

HERE = Path(__file__).parent
[GROUP] = yaml.safe_load((HERE / "alarms.yml").read_text())["groups"]
ALARMS: list[dict[str, Any]] = GROUP["rules"]
SECONDS = {"s": 1, "m": 60, "h": 3600}


@pytest.fixture
def reported() -> set[str]:
    """The names Prometheus gets to see, with a value for each label we use."""
    metrics.SETTLED.labels("parked")
    metrics.REQUESTS.labels("feed")
    return {sample.name for family in REGISTRY.collect() for sample in family.samples}


@pytest.mark.parametrize("alarm", ALARMS, ids=lambda a: a["alert"])
def test_every_number_in_an_alarm_is_reported(alarm: dict[str, Any], reported: set[str]) -> None:
    used = set(re.findall(r"feedlag_\w+", alarm["expr"]))
    assert used
    assert used <= reported


@pytest.mark.parametrize("alarm", ALARMS, ids=lambda a: a["alert"])
def test_every_alarm_says_what_is_wrong(alarm: dict[str, Any]) -> None:
    assert set(alarm) <= {"alert", "expr", "for", "labels", "annotations"}
    assert alarm["annotations"]["summary"].endswith(".")


def test_a_release_waits_for_all_of_them_but_one() -> None:
    """Another version cannot take back what we asked npm in the last seven days."""
    labels = {a["alert"]: a["labels"] for a in ALARMS if "labels" in a}
    assert labels == {"TooManyRequests": {"stops_a_release": "no"}}


@pytest.mark.parametrize(
    "name", ["UpdatesOverdue", "FeedNotRead", "NobodyIsLooking", "WorkersFail"]
)
def test_the_ones_a_release_waits_for_ring_within_five_minutes(name: str) -> None:
    """The worst case: the gauges are a minute old, and two collections of 15 seconds go by."""
    [alarm] = [a for a in ALARMS if a["alert"] == name]
    number = re.search(r"> (\d+)$", alarm["expr"])
    limit = int(number[1]) if number and "seconds" in alarm["expr"] else 0
    hold = int(alarm["for"][:-1]) * SECONDS[alarm["for"][-1]]
    assert limit + hold + 60 + 30 <= 300


@pytest.mark.skipif(shutil.which("promtool") is None, reason="promtool comes with Prometheus")
def test_each_alarm_rings_when_it_should_and_not_before() -> None:
    """Prometheus itself plays made-up numbers through the rules."""
    files = ["alarms_ring.yml", "alarms_over_days.yml"]
    ran = subprocess.run(
        ["promtool", "test", "rules", *files], cwd=HERE, capture_output=True, text=True
    )
    assert ran.returncode == 0, ran.stdout + ran.stderr
    tested = {n for f in files for n in re.findall(r"alertname: (\w+)", (HERE / f).read_text())}
    assert tested == {a["alert"] for a in ALARMS}
