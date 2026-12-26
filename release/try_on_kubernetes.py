"""The same releases on the real control plane of Kubernetes 1.37.4.

test_roll.py tries hundreds of ways to fail against a pretend cluster that we wrote after reading
Kubernetes' source. This is how we find out whether we read it right. The API server, the
controllers and the scheduler are the real programs, running on this machine. What is still
pretended are the machines and their containers. kwok plays them, one process for each machine, so
we can take a machine away by ending its process.

So this shows which pods Kubernetes replaces, when, and how many at a time. It does not show that
our own programs run in a cluster.

    make cluster      needs kwok, takes about six minutes
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from release import roll as r

ROOT = Path(__file__).parents[1]
VERSION = "v1.37.4"
BINARIES = os.environ.get("KUBERNETES_BINARIES")  # a folder with them, else kwokctl fetches them
MACHINES = ("main", "spare-1", "spare-2")

NEVER_READY = "feedlag:3-never-ready"


def stages() -> str:
    """What a machine does, in kwok's words: report for work, then start and end pods."""

    def stage(
        name: str, when: list[tuple[str, ...]], after: float, then: object, kind: str = "Pod"
    ) -> str:
        rules = [
            {"key": key, "operator": how, **({"values": list(values)} if values else {})}
            for key, how, *values in when
        ]
        return json.dumps(
            {
                "apiVersion": "kwok.x-k8s.io/v1alpha1",
                "kind": "Stage",
                "metadata": {"name": name},
                "spec": {
                    "resourceRef": {"apiGroup": "v1", "kind": kind},
                    "selector": {"matchExpressions": rules},
                    "delay": {"durationMilliseconds": int(after * 1000)},
                    "next": then,
                },
            }
        )

    def started(ready: bool) -> dict[str, str]:
        now = "{{ Now | Quote }}"
        return {
            "statusTemplate": f"""
phase: Running
startTime: {now}
conditions:
- type: Ready
  status: "{ready}"
  lastTransitionTime: {now}
containerStatuses:
{{{{ range .spec.containers }}}}
- name: {{{{ .name | Quote }}}}
  image: {{{{ .image | Quote }}}}
  ready: {str(ready).lower()}
  restartCount: 0
  state:
    running:
      startedAt: {now}
{{{{ end }}}}
"""
        }

    here = """
conditions:
- type: Ready
  status: "True"
  lastHeartbeatTime: {{ Now | Quote }}
  lastTransitionTime: {{ Now | Quote }}
"""
    ready = '.status.conditions.[] | select( .type == "Ready" ) | .status'
    image, told_to_go = ".spec.containers.[0].image", ".metadata.deletionTimestamp"
    new = [(told_to_go, "DoesNotExist"), (".status.phase", "In", "Pending")]
    return "\n---\n".join(
        [
            stage("report", [(ready, "NotIn", "True")], 0, {"statusTemplate": here}, "Node"),
            stage("start", [*new, (image, "NotIn", NEVER_READY)], 2, started(True)),
            stage("start-badly", [*new, (image, "In", NEVER_READY)], 2, started(False)),
            stage("end", [(told_to_go, "Exists")], 3, {"delete": True}),
        ]
    )


@dataclass
class Cluster:
    home: Path
    machines: dict[str, subprocess.Popen[bytes]] = field(default_factory=dict)

    def run(self, *command: str, given: str | None = None) -> str:
        done = subprocess.run(command, input=given, capture_output=True, text=True, env=self.env)
        if done.returncode:
            raise RuntimeError(f"{' '.join(command)}\n{done.stdout}{done.stderr}")
        return done.stdout

    @property
    def env(self) -> dict[str, str]:
        return {
            **os.environ,
            "KWOK_WORKDIR": str(self.home / "kwok"),
            "KUBECONFIG": str(self.home / "kubeconfig"),
            "PATH": f"{self.home / 'bin'}:{os.environ['PATH']}",
        }

    def start(self) -> None:
        about = {"apiVersion": "config.kwok.x-k8s.io/v1alpha1", "kind": "KwokctlConfiguration"}
        only_here = {"bindAddress": "127.0.0.1", "kubeVersion": VERSION}
        (self.home / "kwokctl.yaml").write_text(json.dumps({**about, "options": only_here}))
        (self.home / "stages.yaml").write_text(stages())
        # Without kwok's own controller, because each machine gets one. With the factor 1, a machine
        # that is silent is noticed after 40 seconds. Kubernetes by itself would wait 50.
        how = [
            "--runtime=binary",
            "--disable=kwok-controller",
            "--heartbeat-factor=1",
            "--wait=90s",
        ]
        if BINARIES:
            for name in ("etcd", "kube-apiserver", "kube-controller-manager", "kube-scheduler"):
                how.append(f"--{name}-binary={BINARIES}/{name}")
        self.kwokctl("create", "cluster", *how, f"--kubeconfig={self.home / 'kubeconfig'}")
        for name in MACHINES:
            self.join(name)

    def kwokctl(self, *args: str) -> str:
        config = ["--config", str(self.home / "kwokctl.yaml"), "--name", "feedlag"]
        return self.run("kwokctl", *config, *args)

    def join(self, name: str) -> None:
        role = {"node-role.kubernetes.io/control-plane": ""} if name == "main" else {}
        room = {"cpu": "2", "memory": "2Gi", "pods": "20"}
        node = {
            "apiVersion": "v1",
            "kind": "Node",
            "metadata": {"name": name, "labels": {"kubernetes.io/hostname": name, **role}},
            "status": {"capacity": room, "allocatable": room},
        }
        self.run("kubectl", "apply", "--filename", "-", given=json.dumps(node))
        play = ["kwok", "--manage-single-node", name, "--node-lease-duration-seconds", "40"]
        files = [
            f"--kubeconfig={self.home / 'kubeconfig'}",
            f"--config={self.home / 'stages.yaml'}",
        ]
        with (self.home / f"{name}.log").open("wb") as log:
            self.machines[name] = subprocess.Popen(
                [*play, *files], stdout=log, stderr=log, env=self.env
            )

    def lose(self, name: str) -> None:
        self.machines.pop(name).kill()

    def stop(self) -> None:
        for machine in self.machines.values():
            machine.kill()
        self.kwokctl("delete", "cluster")

    def kubectl(self, args: list[str]) -> str:
        """What run_kubectl does, but in this cluster."""
        done = subprocess.run(["kubectl", *args], capture_output=True, text=True, env=self.env)
        if done.returncode:
            raise OSError(done.stderr.strip())
        return done.stdout

    def pods(self, program: str = "worker") -> list[dict[str, Any]]:
        found = self.kubectl(
            ["get", "pods", "-n", "feedlag", "-l", f"program={program}", "-o", "json"]
        )
        items: list[dict[str, Any]] = json.loads(found)["items"]
        return items


class Numbers:
    """In place of Prometheus. Everybody works, and the alarms ring when a test says so."""

    def __init__(self) -> None:
        self.alarms: list[str] = []

    def ringing(self) -> list[str]:
        return self.alarms

    def done_by(self, pod: str) -> float:
        return time.monotonic() * 10


class Watcher(threading.Thread):
    """Looks four times a second and remembers the worst it saw."""

    def __init__(self, cluster: Cluster, new: str) -> None:
        super().__init__(daemon=True)
        self.cluster, self.new, self.over = cluster, new, threading.Event()
        self.fewest_up, self.most_new = 99, 0

    def run(self) -> None:
        while not self.over.wait(0.25):
            try:
                pods = self.cluster.pods()
            except OSError:  # one lost answer, and it would be blind for the rest of the test
                continue
            here = [p for p in pods if "deletionTimestamp" not in p["metadata"]]
            up = [p for p in here if condition(p, "Ready") == "True"]
            self.fewest_up = min(self.fewest_up, len(up))
            self.most_new = max(self.most_new, sum(image(p) == self.new for p in here))

    def __enter__(self) -> Watcher:
        self.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.over.set()
        self.join()


def condition(pod: dict[str, Any], what: str) -> str:
    return next((c["status"] for c in pod["status"].get("conditions", []) if c["type"] == what), "")


def image(pod: dict[str, Any]) -> str:
    return str(pod["spec"]["containers"][0]["image"])


@pytest.fixture(scope="module")
def cluster(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Cluster]:
    home = tmp_path_factory.mktemp("cluster")
    shutil.copytree(ROOT / "k8s", home / "k8s")
    (home / "monitor").mkdir()  # which alarms there are makes no difference here
    (home / "monitor/alarms.yml").write_text("groups: []\n")
    (home / "bin").mkdir()
    if BINARIES:
        (home / "bin/kubectl").symlink_to(f"{BINARIES}/kubectl")
    cluster = Cluster(home)
    cluster.start()
    try:
        cluster.kubectl(["apply", "-f", str(ROOT / "k8s/namespace.yaml")])
        settings = ["feedlag", "-n", "feedlag", "--from-literal=FEEDLAG_TABLE=x"]
        cluster.kubectl(["create", "configmap", *settings])
        cluster.kubectl(["create", "secret", "generic", *settings])
        first = put(cluster, "feedlag:1")
        assert first.returncode == 0, first.stderr
        until(lambda: look(cluster).all_on("feedlag:1"), 60)
        yield cluster
    finally:
        cluster.stop()


@pytest.fixture(autouse=True)
def quicker(monkeypatch: pytest.MonkeyPatch) -> None:
    """The order of things is what we are after, not ten minutes of nothing happening."""
    short = {"WATCH": 15.0, "AFTER": 10.0, "EVERY": 2.0, "START_UP": 40.0}
    for name, seconds in short.items():
        monkeypatch.setattr(r, name, seconds)
    monkeypatch.setattr(r, "USUAL", {"minReadySeconds": 5, "progressDeadlineSeconds": 120})


def put(cluster: Cluster, *version: str) -> subprocess.CompletedProcess[str]:
    command = ["bash", str(cluster.home / "k8s/put.sh"), *version]
    return subprocess.run(command, capture_output=True, text=True, env=cluster.env)


def look(cluster: Cluster) -> r.Look:
    return r.Kubernetes(cluster.kubectl).look()


def until(so: Callable[[], bool], most: float) -> float:
    """How long it took."""
    began = time.monotonic()
    while not so():
        assert time.monotonic() < began + most, "it never came to that"
        time.sleep(0.5)
    return time.monotonic() - began


def go(
    cluster: Cluster, new: str, on: dict[str, Callable[[], None]] | None = None
) -> tuple[str, str]:
    numbers = Numbers()

    def hear(line: str) -> None:
        print(time.strftime("%H:%M:%S"), line)
        for words, happens in (on or {}).items():
            if words in line:
                happens()

    return r.roll(r.Kubernetes(cluster.kubectl), numbers, r.WallClock(), new, hear)


def test_everything_in_k8s_was_accepted(cluster: Cluster) -> None:
    here = json.loads(cluster.kubectl(["get", "deploy,cronjob", "-n", "feedlag", "-o", "json"]))
    names = {x["metadata"]["name"] for x in here["items"]}
    assert names == {"worker", "poller", "status", "prometheus", "check"}


def test_a_good_version_moves_one_at_a_time(cluster: Cluster) -> None:
    after_the_first: list[int] = []
    with Watcher(cluster, "feedlag:2") as watcher:
        end = go(
            cluster,
            "feedlag:2",
            on={"the other workers follow": lambda: after_the_first.append(watcher.most_new)},
        )
    assert end[0] == r.DONE
    assert after_the_first == [1]
    assert watcher.fewest_up == 2
    assert look(cluster).all_on("feedlag:2")


def test_a_version_that_never_gets_ready_is_taken_back(cluster: Cluster) -> None:
    old = look(cluster).image
    with Watcher(cluster, NEVER_READY) as watcher:
        end = go(cluster, NEVER_READY)
    assert end[0] == r.WENT_BACK
    assert watcher.most_new == 1
    assert watcher.fewest_up == 2
    assert look(cluster).all_on(old)


def test_nobody_follows_when_the_script_dies(cluster: Cluster) -> None:
    """It dies right after the change. For a minute nobody is there but Kubernetes."""
    old, new = look(cluster).image, "feedlag:4"
    with Watcher(cluster, new) as watcher:
        r.Kubernetes(cluster.kubectl).start(old, new)
        time.sleep(5)
        refused = put(cluster)  # and somebody comes by with new settings
        time.sleep(55)
    assert watcher.most_new == 1
    assert refused.returncode == 1
    assert "on trial" in refused.stderr
    assert go(cluster, new)[0] == r.CLEANED_UP
    assert look(cluster).all_on(old)


def test_a_machine_that_is_gone(cluster: Cluster, monkeypatch: pytest.MonkeyPatch) -> None:
    """In the last minutes of a release. One worker less is no reason to go back."""
    monkeypatch.setattr(r, "AFTER", 100.0)
    lost: list[dict[str, Any]] = []

    def take_away() -> None:
        pods = cluster.pods()
        homes = [p["spec"]["nodeName"] for p in pods]
        # Kubernetes may have put two of the three on the same one.
        alone = next(name for name in MACHINES[1:] if homes.count(name) == 1)
        lost.append(pods[homes.index(alone)])
        cluster.lose(alone)

    assert go(cluster, "feedlag:5", on={"for 100 seconds": take_away})[0] == r.DONE

    # What we believe about such a worker, and what everything above depends on.
    [now] = [p for p in cluster.pods() if p["metadata"]["name"] == lost[0]["metadata"]["name"]]
    assert condition(now, "Ready") == "False"
    assert now["status"]["containerStatuses"][0]["ready"], "its container still says it is fine"
    assert "deletionTimestamp" in now["metadata"], "it was told to go, but there is nobody to hear"
    assert len(look(cluster).up("worker", "feedlag:5")) == 3

    # It stays on the list, and the next release does not mind.
    monkeypatch.setattr(r, "AFTER", 10.0)
    assert go(cluster, "feedlag:6")[0] == r.DONE


def test_the_lost_machine_comes_off_the_list(cluster: Cluster) -> None:
    script = ["bash", str(ROOT / "infra/aws/forget-machines.sh"), str(cluster.home / "silent")]
    for machines in (3, 2):  # the first look only remembers
        subprocess.run(script, env=cluster.env, check=True)
        nodes = cluster.kubectl(["get", "nodes", "--no-headers"]).splitlines()
        assert len(nodes) == machines
    until(lambda: len(cluster.pods()) == 3, 120)  # and Kubernetes clears away what was on it
