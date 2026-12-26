"""What no schema can know: that the files agree with each other, with the code and with npm."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from feedlag import cli, config
from release import roll

HERE = Path(__file__).parent
FILES = sorted(HERE.glob("*.yaml"))
THINGS = [thing for file in FILES for thing in yaml.safe_load_all(file.read_text()) if thing]
IMAGE = "ghcr.io/someone/feedlag@sha256:" + "0" * 64


def named(kind: str, name: str) -> Any:
    [found] = [x for x in THINGS if (x["kind"], x["metadata"]["name"]) == (kind, name)]
    return found


def pods() -> dict[str, Any]:
    """The pod each program runs in, by the name of the program."""
    found = {}
    for thing in THINGS:
        spec = thing.get("spec", {})
        spec = spec.get("jobTemplate", {}).get("spec", spec)  # a CronJob has one more layer
        if "template" in spec:
            found[thing["metadata"]["name"]] = spec["template"]["spec"]
    return found


def settings(program: str) -> dict[str, str]:
    [container] = pods()[program]["containers"]
    return {x["name"]: x.get("value", "") for x in container.get("env", [])}


@pytest.mark.skipif(shutil.which("kubeconform") is None, reason="kubeconform is not installed")
def test_every_file_is_what_kubernetes_expects() -> None:
    cache = Path(os.environ.get("CACHE", Path.home() / ".cache/feedlag")) / "kubernetes"
    cache.mkdir(parents=True, exist_ok=True)
    check = ["kubeconform", "-strict", "-kubernetes-version", "1.37.4", "-cache", str(cache)]
    done = subprocess.run([*check, *map(str, FILES)], capture_output=True, text=True)
    assert done.returncode == 0, done.stdout + done.stderr


def test_the_commands_exist() -> None:
    for program in ("poller", "worker", "check", "status"):
        [container] = pods()[program]["containers"]
        cli._arguments().parse_args(container["args"])  # argparse exits if it does not know one


def test_a_service_finds_its_program() -> None:
    labels = {
        x["spec"]["template"]["metadata"]["labels"]["program"]
        for x in THINGS
        if x["kind"] == "Deployment"
    }
    for service in (x for x in THINGS if x["kind"] == "Service"):
        program = service["spec"]["selector"]["program"]
        assert program in labels
        ports = {p["name"] for c in pods()[program]["containers"] for p in c["ports"]}
        assert {p["targetPort"] for p in service["spec"]["ports"]} <= ports


def test_two_pollers_never_overlap() -> None:
    spec = named("Deployment", "poller")["spec"]
    assert (spec["replicas"], spec["strategy"]) == (1, {"type": "Recreate"})


def test_the_workers_can_keep_up_and_npm_is_not_asked_too_much() -> None:
    """Updates come in waves: 0.9 a second in one night, 1.5 a second over a whole day."""
    a_day = 126_250  # updates, worked out from the feed on 2026-12-25
    workers = named("Deployment", "worker")["spec"]["replicas"]
    can_ask = workers * float(settings("worker")["FEEDLAG_NPM_PER_SECOND"]) * 86_400
    assert can_ask > 2 * a_day
    feed = 86_400 / 15 + 86_400 / 300  # a page every 15 seconds, and a look back every 5 minutes
    assert (a_day + feed) * 31 < 5_000_000  # one question for each update, as in the first night


def test_a_worker_can_finish_before_its_machine_is_taken_away() -> None:
    grace = pods()["worker"]["terminationGracePeriodSeconds"]
    assert 10 + 10 + 60 < grace < 120  # listen, connect, read; and AWS's two minutes


def test_a_slow_start_is_not_taken_for_a_hang() -> None:
    """As long as the roll script waits for a new worker. A restart makes it take the version back."""
    probed = {n: c for n, p in pods().items() for c in p["containers"] if "livenessProbe" in c}
    assert probed.keys() == {"poller", "worker", "status", "prometheus"}
    for program, container in probed.items():
        start = container["startupProbe"]
        assert start["httpGet"] == container["livenessProbe"]["httpGet"], program
        assert start["periodSeconds"] * start["failureThreshold"] >= roll.START_UP, program


def test_the_settings_are_ones_the_programs_read() -> None:
    """A misspelt name would be ignored without a word, and the default used instead."""
    known = set(re.findall(r'"(FEEDLAG_\w+)"', Path(config.__file__).read_text()))
    for program in ("poller", "worker", "check", "status"):
        assert settings(program).keys() <= known, program


def test_the_roll_script_and_the_file_agree_on_a_normal_pace() -> None:
    spec = named("Deployment", "worker")["spec"]
    assert {k: spec[k] for k in roll.USUAL} == roll.USUAL
    assert spec["strategy"]["rollingUpdate"] == {"maxSurge": 0, "maxUnavailable": 1}


def test_nothing_runs_as_root_or_can_become_root() -> None:
    for program, pod in pods().items():
        assert pod["securityContext"]["runAsNonRoot"] is True, program
        for container in pod["containers"]:
            assert container["securityContext"]["allowPrivilegeEscalation"] is False, program
            assert container["securityContext"]["capabilities"] == {"drop": ["ALL"]}, program


# put.sh, with a made-up kubectl that writes down what it was given

KUBECTL = """#!{python}
import sys
args = sys.argv[1:]
if "get" in args:
    print({running!r})
elif "create" in args:  # the config map with the alarms, made from a file that has to be there
    [file] = [a.removeprefix("--from-file=") for a in args if a.startswith("--from-file=")]
    open(file).close()
    print("---")
elif args[-1] == "-":
    open({log!r}, "a").write(sys.stdin.read())
"""


def put(tmp_path: Path, running: str, *args: str) -> tuple[int, str]:
    log, kubectl = tmp_path / "log", tmp_path / "kubectl"
    log.touch()
    kubectl.write_text(KUBECTL.format(python=sys.executable, running=running, log=str(log)))
    kubectl.chmod(0o755)
    env = {**os.environ, "KUBECTL": str(kubectl)}
    done = subprocess.run([HERE / "put.sh", *args], env=env, capture_output=True, text=True)
    return done.returncode, log.read_text()


def test_the_first_time_it_wants_to_know_the_version(tmp_path: Path) -> None:
    assert put(tmp_path, "") == (2, "")
    code, sent = put(tmp_path, "", IMAGE)
    assert code == 0
    assert "image: feedlag\n" not in sent
    assert sent.count(f"image: {IMAGE}\n") == 4


def test_later_it_keeps_the_version_that_runs(tmp_path: Path) -> None:
    code, sent = put(tmp_path, "running@sha256:1 ", IMAGE)
    assert code == 0
    assert sent.count("image: running@sha256:1\n") == 4
    assert IMAGE not in sent


def test_it_keeps_its_hands_off_while_a_version_is_on_trial(tmp_path: Path) -> None:
    assert put(tmp_path, "new@sha256:2 old@sha256:1") == (1, "")
