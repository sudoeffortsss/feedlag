"""Every way a release can go wrong, tried against a pretend cluster on a clock that jumps.

The pretend cluster speaks kubectl's own words and replaces workers by the same rules as a real
Deployment. So the commands we send are tested too, not only the decisions.
"""

from __future__ import annotations

import http.server
import json
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from release import roll as r

OLD, NEW = "feedlag:1", "feedlag:2"


class Killed(BaseException):
    """The roll script itself dies, on the spot. Nothing runs after this, no clean-up either."""


@dataclass
class Clock:
    time: float = 0.0
    on_tick: Callable[[], None] = lambda: None

    def now(self) -> float:
        return self.time

    def sleep(self, seconds: float) -> None:
        until = self.time + seconds
        while self.time < until:
            self.time = min(until, self.time + 1)
            self.on_tick()


@dataclass
class Pod:
    name: str
    image: str
    born: float
    restarts: int = 0


@dataclass
class Cluster:
    """Three workers, replaced one at a time. A new one counts once it was ready for 60 seconds."""

    clock: Clock
    never_ready: set[str] = field(default_factory=set)
    crashes_after: dict[str, float] = field(default_factory=dict)
    image: str = OLD
    paused: bool = False
    note: str | None = None
    calls: int = 0
    die_at: int = -1  # the script is killed at this call,
    die_after: bool = False  # before the call goes through, or right after
    boot: float = 5  # seconds from starting to ready
    most_new: int = 0
    most_missing: int = 0

    def __post_init__(self) -> None:
        self.pods = [Pod(f"worker-{n}", OLD, -1000.0) for n in "abc"]
        self._names = iter(range(1000))
        self.clock.on_tick = self.tick

    # What kubectl would do

    def kubectl(self, args: list[str]) -> str:
        self.calls += 1
        if 0 < self.die_at < self.calls:
            raise Killed  # a dead script sends nothing, not even on its way out
        self.clock.sleep(1)  # every command takes a moment, and the cluster does not wait for us
        if self.calls == self.die_at and not self.die_after:
            raise Killed
        said = self._answer(args)
        if self.calls == self.die_at:
            raise Killed
        return said

    def _answer(self, args: list[str]) -> str:
        assert args[args.index("--namespace") + 1] == "feedlag"
        match args[:2]:
            case ["get", "deployment"]:
                return json.dumps(self._deployment())
            case ["get", "pods"]:
                assert args[args.index("--selector") + 1] == "app=worker"
                return json.dumps({"items": [self._pod(p) for p in self.pods]})
            case ["patch", "deployment"]:
                kind = args[args.index("--type") + 1]
                self._patch(kind, json.loads(args[args.index("--patch") + 1]))
                return ""
        raise AssertionError(args)

    def _deployment(self) -> dict[str, Any]:
        notes = {"deployment.kubernetes.io/revision": "7"}
        if self.note:
            notes["feedlag/rolling-from"] = self.note
        side = {"name": "log-shipper", "image": "other:9"}
        ours = {"name": "worker", "image": self.image}
        return {
            "metadata": {"annotations": notes},
            "spec": {
                "replicas": 3,
                "paused": self.paused,
                "selector": {"matchLabels": {"app": "worker"}},
                "template": {"spec": {"containers": [side, ours]}},
            },
        }

    def _pod(self, pod: Pod) -> dict[str, Any]:
        side = {"name": "log-shipper", "image": "other:9"}
        ours = {"name": "worker", "image": pod.image}
        state = {"ready": self._ready(pod), "restartCount": pod.restarts}
        return {
            "metadata": {"name": pod.name},
            "spec": {"containers": [side, ours]},
            "status": {"containerStatuses": [state]},
        }

    def _patch(self, kind: str, body: Any) -> None:
        if kind == "json":
            test, note, image = body
            assert test["op"] == "test"
            assert test["path"] == image["path"] == "/spec/template/spec/containers/1/image"
            if test["value"] != self.image:
                raise OSError("the server rejected our request: test failed")
            assert note["path"] == "/metadata/annotations/feedlag~1rolling-from"
            self.note, self.image = note["value"], image["value"]
            return
        assert kind == "strategic"
        spec = body.get("spec", {})
        self.paused = spec.get("paused", self.paused)
        for container in spec.get("template", {}).get("spec", {}).get("containers", []):
            assert container["name"] == "worker"
            self.image = container["image"]
        if "metadata" in body:
            self.note = body["metadata"]["annotations"]["feedlag/rolling-from"]

    # What the controller does by itself, once a second

    def _ready(self, pod: Pod) -> bool:
        return pod.image not in self.never_ready and self.clock.time >= pod.born + self.boot

    def tick(self) -> None:
        for pod in self.pods:
            after = self.crashes_after.get(pod.image)
            if after is not None and self.clock.time - pod.born > after:
                pod.born, pod.restarts = self.clock.time, pod.restarts + 1
        others = [p for p in self.pods if p.image != self.image]
        if others and not self.paused:
            steady = [
                p
                for p in self.pods
                if self._ready(p) and self.clock.time >= p.born + self.boot + 60
            ]
            broken = [p for p in others if not self._ready(p)]
            victim = broken[0] if broken else (others[0] if len(steady) == 3 else None)
            if victim is not None:
                self.pods.remove(victim)
                self.pods.append(Pod(f"worker-{next(self._names)}", self.image, self.clock.time))
        self.most_new = max(self.most_new, sum(p.image == NEW for p in self.pods))
        self.most_missing = max(self.most_missing, sum(not self._ready(p) for p in self.pods))

    def versions(self) -> set[str]:
        return {p.image for p in self.pods}


@dataclass
class Bell:
    """The alarms. Each worker finishes one update every two seconds unless its version is lazy."""

    cluster: Cluster
    rings_at: float = float("inf")
    only_if_new_is_out: bool = False
    silent_from: float = float("inf")  # from then on nobody answers
    silent_for: float = float("inf")
    lazy: set[str] = field(default_factory=set)

    def ringing(self) -> list[str]:
        now = self.cluster.clock.time
        if self.silent_from <= now < self.silent_from + self.silent_for:
            raise TimeoutError("timed out")
        if now >= self.rings_at and (not self.only_if_new_is_out or NEW in self.cluster.versions()):
            return ["OldestUpdateWaitsTooLong"]
        return []

    def settled(self, worker: str) -> float:
        [pod] = [p for p in self.cluster.pods if p.name == worker]
        return 0.0 if pod.image in self.lazy else (self.cluster.clock.time - pod.born) // 2


@pytest.fixture
def cluster() -> Cluster:
    return Cluster(Clock())


def go(cluster: Cluster, bell: Bell | None = None) -> tuple[str, str]:
    said: list[str] = []
    fleet = r.Kubernetes(cluster.kubectl)
    return r.roll(fleet, bell or Bell(cluster), cluster.clock, NEW, said.append)


def test_a_good_version_ends_up_everywhere(cluster: Cluster) -> None:
    assert go(cluster) == (r.DONE, f"3 workers on {NEW}")
    assert cluster.versions() == {NEW}
    assert cluster.note is None
    assert not cluster.paused
    assert cluster.most_missing == 1  # never two workers down at the same time


def test_nobody_follows_during_the_first_ten_minutes(cluster: Cluster) -> None:
    bell = Bell(cluster, rings_at=590)
    assert go(cluster, bell)[0] == r.WENT_BACK
    assert cluster.most_new == 1


@pytest.mark.parametrize("ring", [40, 300, 600, 640, 700, 950])
def test_an_alarm_at_any_point_takes_everyone_back(cluster: Cluster, ring: float) -> None:
    end, why = go(cluster, Bell(cluster, rings_at=ring, only_if_new_is_out=True))
    assert end == r.WENT_BACK
    assert "OldestUpdateWaitsTooLong" in why
    assert cluster.versions() == {OLD}
    assert cluster.note is None
    assert not cluster.paused


def test_a_version_that_does_not_start_goes_back(cluster: Cluster) -> None:
    cluster.never_ready = {NEW}
    end, why = go(cluster)
    assert end == r.WENT_BACK
    assert "still not ready" in why
    assert cluster.versions() == {OLD}
    assert cluster.most_new == 1


def test_a_version_that_keeps_crashing_goes_back(cluster: Cluster) -> None:
    cluster.crashes_after = {NEW: 100}
    end, why = go(cluster)
    assert end == r.WENT_BACK
    assert "did not stay up" in why
    assert cluster.versions() == {OLD}


def test_a_crash_between_two_looks_is_still_noticed(cluster: Cluster) -> None:
    """It is up again before we look, so only the count of restarts gives it away."""
    cluster.crashes_after, cluster.boot = {NEW: 200}, 0
    end, why = go(cluster)
    assert end == r.WENT_BACK
    assert "did not stay up" in why


def test_a_worker_that_quietly_does_nothing_goes_back(cluster: Cluster) -> None:
    """The other two do its share, so no alarm would ever tell."""
    end, why = go(cluster, Bell(cluster, lazy={NEW}))
    assert end == r.WENT_BACK
    assert "finished 0 updates" in why
    assert cluster.versions() == {OLD}


def test_nothing_starts_while_an_alarm_is_ringing(cluster: Cluster) -> None:
    assert go(cluster, Bell(cluster, rings_at=0))[0] == r.NOT_STARTED
    assert cluster.most_new == 0
    assert cluster.note is None


def test_not_being_able_to_ask_counts_as_an_alarm(cluster: Cluster) -> None:
    end, why = go(cluster, Bell(cluster, silent_from=200))
    assert end == r.WENT_BACK
    assert "nobody answers" in why
    assert cluster.versions() == {OLD}


def test_one_lost_question_does_not(cluster: Cluster) -> None:
    assert go(cluster, Bell(cluster, silent_from=200, silent_for=8))[0] == r.DONE


def test_the_same_version_again_changes_nothing(cluster: Cluster) -> None:
    go(cluster)
    before = [p.name for p in cluster.pods]
    assert go(cluster) == (r.DONE, "already there")
    assert [p.name for p in cluster.pods] == before


def test_if_someone_else_changed_the_version_we_leave_it_alone(cluster: Cluster) -> None:
    fleet = r.Kubernetes(cluster.kubectl)
    cluster.image = "feedlag:hand-made"
    with pytest.raises(OSError, match="test failed"):
        fleet.start(OLD, NEW)
    assert cluster.image == "feedlag:hand-made"
    assert cluster.note is None


def test_when_the_old_version_does_not_come_up_either_a_person_is_called(cluster: Cluster) -> None:
    cluster.never_ready = {NEW}

    def and_now_the_old_one(line: str) -> None:
        if "going back" in line:
            cluster.never_ready = {NEW, OLD}

    with pytest.raises(r.NeedsAPerson):
        r.roll(
            r.Kubernetes(cluster.kubectl), Bell(cluster), cluster.clock, NEW, and_now_the_old_one
        )
    assert cluster.note == OLD  # so the next roll knows where to start


@pytest.mark.parametrize("moment", [100, 650, 900])
def test_told_to_stop_it_first_puts_everything_back(cluster: Cluster, moment: float) -> None:
    class Impatient(Bell):
        def ringing(self) -> list[str]:
            if self.cluster.clock.time > moment and self.cluster.image == NEW:
                r.stop()  # what a stop signal runs
            return []

    with pytest.raises(SystemExit):
        go(cluster, Impatient(cluster))
    assert cluster.versions() == {OLD}
    assert cluster.note is None
    assert not cluster.paused


def comes_back_right(die_at: int, die_after: bool, wait: float, ring: float) -> None:
    """The script dies at one call. Kubernetes carries on alone until someone starts a new roll.

    The first thing that roll does is go back to the old version, unless the one before had
    already come to an end.
    """
    cluster = Cluster(Clock(), die_at=die_at, die_after=die_after)
    bell = Bell(cluster, rings_at=ring, only_if_new_is_out=True)
    try:
        go(cluster, bell)
        finished = True
    except Killed:
        finished = False
    cluster.clock.sleep(wait)
    half_done = cluster.note is not None

    cluster.die_at, bell.rings_at = -1, float("inf")
    end, _ = go(cluster, bell)
    assert end == (r.CLEANED_UP if half_done else r.DONE)
    assert not (finished and half_done)
    assert cluster.versions() == ({OLD} if half_done else {NEW})
    assert cluster.note is None
    assert not cluster.paused
    # And from there a release works again.
    assert go(cluster, bell)[0] == r.DONE
    assert cluster.versions() == {NEW}
    assert cluster.most_missing == 1


@pytest.mark.parametrize("die_after", [False, True])
def test_killed_at_every_single_step(die_after: bool) -> None:
    """Not a sample. A whole roll takes a known number of commands, and we die at each of them."""
    whole = Cluster(Clock())
    go(whole)
    for die_at in range(1, whole.calls + 1):
        comes_back_right(die_at, die_after, wait=0, ring=float("inf"))
        comes_back_right(die_at, die_after, wait=700, ring=float("inf"))


@settings(max_examples=200, deadline=None)
@given(
    die_at=st.integers(1, 300),
    die_after=st.booleans(),
    wait=st.floats(0, 2000),
    ring=st.floats(0, 1500),
)
def test_killed_while_an_alarm_is_ringing(
    die_at: int, die_after: bool, wait: float, ring: float
) -> None:
    """The two together: also dying on the way back, or while waiting for it."""
    comes_back_right(die_at, die_after, wait, ring)


# Prometheus


@pytest.fixture
def prometheus() -> Iterator[tuple[r.Prometheus, dict[str, Any]]]:
    """A server that answers whatever the test puts into `say`, in Prometheus's own format."""
    say: dict[str, Any] = {"status": 200}

    class Answer(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            say["asked"] = self.path
            self.send_response(say["status"])
            self.end_headers()
            self.wfile.write(json.dumps({"status": "success", "data": say.get("data")}).encode())

        def log_message(self, *_: object) -> None: ...

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Answer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield r.Prometheus(f"http://127.0.0.1:{server.server_port}/"), say
    server.shutdown()
    server.server_close()


def test_only_alarms_that_fire_count(prometheus: tuple[r.Prometheus, dict[str, Any]]) -> None:
    real, say = prometheus
    say["data"] = {
        "alerts": [
            {"labels": {"alertname": "FeedIsQuiet"}, "state": "firing"},
            {"labels": {"alertname": "FeedIsQuiet"}, "state": "firing"},
            {"labels": {"alertname": "MaybeSoon"}, "state": "pending"},
        ]
    }
    assert real.ringing() == ["FeedIsQuiet"]


def test_how_much_one_worker_did(prometheus: tuple[r.Prometheus, dict[str, Any]]) -> None:
    real, say = prometheus
    say["data"] = {"result": [{"metric": {}, "value": [1.8e9, "42"]}]}
    assert real.settled("worker-x1") == 42
    assert "pod%3D%22worker-x1%22" in say["asked"]
    say["data"] = {"result": []}  # it has not been read once yet
    assert real.settled("worker-x1") == 0


def test_an_error_page_is_not_all_quiet(prometheus: tuple[r.Prometheus, dict[str, Any]]) -> None:
    real, say = prometheus
    say["status"] = 503
    with pytest.raises(OSError, match="503"):
        real.ringing()
