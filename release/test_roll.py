"""Every way a release can go wrong, tried against a pretend cluster on a clock that jumps.

The pretend cluster speaks kubectl's own words and replaces workers by the same rules as a real
Deployment. So the commands we send are tested too, not only the decisions.
"""

from __future__ import annotations

import copy
import http.server
import json
import os
import shutil
import subprocess
import threading
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import yaml
from hypothesis import given, settings
from hypothesis import strategies as st

from release import roll as r

OLD, NEW = "feedlag:1", "feedlag:2"
RELEASE = Path(__file__).parents[1] / ".github/workflows/release.yml"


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
    program: str
    name: str
    image: str
    born: float
    restarts: int = 0
    told_to_go: float | None = None
    pushed_off: bool = False  # its machine had no room. It stays on the list, as Failed
    machine_gone: float = float("inf")  # from then on it hears nothing, so it never leaves the list


def usual(image: str) -> dict[str, Any]:
    """Everything that has a version in it, as it stands between two releases."""

    def pods(program: str) -> dict[str, Any]:
        side = {"name": "log-shipper", "image": "other:9"}
        return {"template": {"spec": {"containers": [side, {"name": program, "image": image}]}}}

    return {
        "deployment/worker": {
            "metadata": {"annotations": {"deployment.kubernetes.io/revision": "7"}},
            "spec": {
                "replicas": 3,
                "minReadySeconds": 60,
                "progressDeadlineSeconds": 600,
                **pods("worker"),
            },
        },
        "deployment/poller": {"spec": {"replicas": 1, **pods("poller")}},
        "deployment/status": {"spec": {"replicas": 1, **pods("status")}},
        "cronjob/check": {"spec": {"jobTemplate": {"spec": pods("check")}}},
    }


def json_patch(about: Any, steps: list[dict[str, Any]]) -> None:
    for step in steps:
        *way, last = [part.replace("~1", "/") for part in step["path"].split("/")[1:]]
        at = about
        for part in way:
            at = at[int(part) if isinstance(at, list) else part]
        if step["op"] == "test" and at[last] != step["value"]:
            raise OSError("the server rejected our request: test failed")
        at[last] = step["value"]


def strategic_patch(about: Any, change: dict[str, Any]) -> None:
    for key, value in change.items():
        if value is None:
            about.pop(key, None)
        elif key == "containers":  # merged by name, the others stay
            for one in value:
                strategic_patch(next(c for c in about[key] if c["name"] == one["name"]), one)
        elif isinstance(value, dict):
            strategic_patch(about.setdefault(key, {}), value)
        else:
            about[key] = value


@dataclass
class Cluster:
    """Three workers, one of everything else, and Kubernetes replacing them.

    The rules are the ones in its own source, pkg/controller/deployment: rolling.go and sync.go with
    maxSurge 0 and maxUnavailable 1 for the workers, recreate.go for the poller. The status page has
    different settings, but here it is enough to treat it like the poller.
    """

    clock: Clock
    never_ready: set[tuple[str, str]] = field(default_factory=set)  # program and version
    crashes_after: dict[tuple[str, str], float] = field(default_factory=dict)
    deaf: tuple[float, float] = (0, 0)  # between these two moments kubectl gets no answer
    calls: int = 0
    fails_at: int = -1  # at this call the script is killed, or only this one answer is lost,
    fails_with: type[BaseException] = Killed
    fails_after: bool = False  # before the call goes through, or right after
    dead: bool = False
    boot: float = 5  # seconds from starting to ready
    most_new: int = 0
    most_missing: int = 0

    def __post_init__(self) -> None:
        self.about = usual(OLD)
        self.pods = [Pod("worker", f"worker-{n}", OLD, -1000.0) for n in "abc"]
        self.pods += [Pod(program, f"{program}-a", OLD, -1000.0) for program in r.SINGLES]
        self.fine_for: dict[str, float] = {}  # by version: how long until a ready pod counts
        self._names = iter(range(1000))
        self.clock.on_tick = self.tick
        self.tick()

    def image(self, program: str) -> str:
        """The version this program is supposed to run."""
        spec = self.about[f"deployment/{program}"]["spec"]
        return str(spec["template"]["spec"]["containers"][1]["image"])

    @property
    def note(self) -> str | None:
        notes = self.about["deployment/worker"]["metadata"]["annotations"]
        note: str | None = notes.get("feedlag/rolling-from")
        return note

    def everything_on(self, image: str) -> bool:
        """And nothing left over from the release."""
        return self.about == usual(image) and {p.image for p in self.running()} == {image}

    # What kubectl would do

    def kubectl(self, args: list[str]) -> str:
        self.calls += 1
        if self.dead:
            raise Killed  # a dead script sends nothing, not even on its way out
        self.clock.sleep(1)  # every command takes a moment, and the cluster does not wait for us
        if self.deaf[0] <= self.clock.time < self.deaf[1]:
            raise OSError("Unable to connect to the server")
        if self.calls != self.fails_at:
            return self._answer(args)
        self.dead = self.fails_with is Killed
        if self.fails_after:
            self._answer(args)
        raise self.fails_with("Unable to connect to the server")

    def _answer(self, args: list[str]) -> str:
        assert args[args.index("--namespace") + 1] == "feedlag"
        match args[:3]:
            case ["get", "pods", _]:
                assert args[args.index("--selector") + 1] == "program in (worker, poller, status)"
                return json.dumps({"items": [self._pod(p) for p in self.pods]})
            case ["get", kind, name]:
                return json.dumps(self.about[f"{kind}/{name}"])
            case ["patch", kind, name]:
                body = json.loads(args[args.index("--patch") + 1])
                after = copy.deepcopy(self.about[f"{kind}/{name}"])  # all of it or nothing
                if args[args.index("--type") + 1] == "json":
                    json_patch(after, body)
                else:
                    strategic_patch(after, body)
                if name == "worker" and (
                    after["spec"]["progressDeadlineSeconds"] <= after["spec"]["minReadySeconds"]
                ):
                    raise OSError("progressDeadlineSeconds: must be greater than minReadySeconds")
                self.about[f"{kind}/{name}"] = after
                return ""
        raise AssertionError(args)

    def _pod(self, pod: Pod) -> dict[str, Any]:
        side = {"name": "log-shipper", "image": "other:9"}
        about: dict[str, Any] = {"name": pod.name, "labels": {"program": pod.program}}
        if pod.told_to_go is not None:
            about["deletionTimestamp"] = "2026-12-26T03:00:00Z"
        # What a container says about itself comes from its machine, also after that is gone.
        gone = self.clock.time >= pod.machine_gone
        state = {"ready": gone or self.ready(pod), "restartCount": pod.restarts}
        status = {
            "phase": "Running",
            "conditions": [
                {"type": "PodScheduled", "status": "True"},
                {"type": "Ready", "status": str(self.ready(pod))},
            ],
            "containerStatuses": [state],
        }
        return {
            "metadata": about,
            "spec": {"containers": [side, {"name": pod.program, "image": pod.image}]},
            "status": {"phase": "Failed", "reason": "Evicted"} if pod.pushed_off else status,
        }

    # What Kubernetes does by itself. We look once a second

    def ready(self, pod: Pod) -> bool:
        starts = (pod.program, pod.image) not in self.never_ready
        return starts and pod.born + self.boot <= self.clock.time < pod.machine_gone

    def counts(self, pod: Pod) -> bool:
        ready_since = pod.born + self.boot
        return self.ready(pod) and self.clock.time >= ready_since + self.fine_for[pod.image]

    def running(self, *programs: str) -> list[Pod]:
        here = [p for p in self.pods if not p.pushed_off and p.told_to_go is None]
        return [p for p in here if p.program in (programs or ("worker", *r.SINGLES))]

    def start(self, program: str, image: str) -> None:
        name = f"{program}-{next(self._names)}"
        self.pods.append(Pod(program, name, image, self.clock.time))

    def push_off(self, pod: Pod) -> None:
        pod.pushed_off = True
        self.start(pod.program, pod.image)  # the same version starts somewhere else

    def tick(self) -> None:
        now = self.clock.time
        for pod in self.pods[:]:
            if pod.told_to_go is not None:
                finishing = 20  # one that was told to go ends what it is doing first
                if pod.told_to_go + finishing <= now < pod.machine_gone:
                    self.pods.remove(pod)
                continue
            after = self.crashes_after.get((pod.program, pod.image))
            if after is not None and now - pod.born > after and not pod.pushed_off:
                pod.born, pod.restarts = now, pod.restarts + 1
            if now >= pod.machine_gone + 300:  # Kubernetes waits this long for a silent machine
                pod.told_to_go = now
                self.start(pod.program, pod.image)
        self.replace_workers(now)
        for program in r.SINGLES:
            self.replace_single(program, now)

    def replace_workers(self, now: float) -> None:
        # Only the current version hears of a new waiting time. Older ones keep what they had.
        current = self.image("worker")
        self.fine_for[current] = self.about["deployment/worker"]["spec"]["minReadySeconds"]
        workers = self.running("worker")
        ours = [p for p in workers if p.image == current]
        others = [p for p in workers if p.image != current]
        self.most_new = max(self.most_new, len(ours if current == NEW else others))
        self.most_missing = max(self.most_missing, 3 - sum(self.ready(p) for p in workers))
        if len(workers) < 3:
            self.start("worker", current)
        elif others and all(self.counts(p) for p in ours):
            min(others, key=self.counts).told_to_go = now  # one that does not count goes first

    def replace_single(self, program: str, now: float) -> None:
        """There are never two pollers. The next one waits until the last one is really gone."""
        here = [p for p in self.pods if p.program == program and now < p.machine_gone + 300]
        if not here:
            self.start(program, self.image(program))
        for pod in here:
            if pod.image != self.image(program) and pod.told_to_go is None:
                pod.told_to_go = now


@dataclass
class Bell:
    """What Prometheus would say. Everyone gets one thing done every two seconds, unless lazy."""

    cluster: Cluster
    rings_at: float = float("inf")
    only_if_new_is_out: bool = False
    silent_from: float = float("inf")  # from then on nobody answers
    silent_for: float = float("inf")
    lazy: set[tuple[str, str]] = field(default_factory=set)

    def ringing(self) -> list[str]:
        now = self.cluster.clock.time
        if self.silent_from <= now < self.silent_from + self.silent_for:
            raise TimeoutError("timed out")
        new_is_out = NEW in {p.image for p in self.cluster.running()}
        if now >= self.rings_at and (new_is_out or not self.only_if_new_is_out):
            return ["OldestUpdateWaitsTooLong"]
        return []

    def done_by(self, pod: str) -> float:
        [this] = [p for p in self.cluster.pods if p.name == pod]
        lazy = (this.program, this.image) in self.lazy
        return 0.0 if lazy else (self.cluster.clock.time - this.born) // 2


@pytest.fixture
def cluster() -> Cluster:
    return Cluster(Clock())


def go(
    cluster: Cluster,
    bell: Bell | None = None,
    on: dict[str, Callable[[], None]] | None = None,
    despite: Collection[str] = (),
) -> tuple[str, str]:
    """`on` makes something happen the moment the script says these words."""

    def hear(line: str) -> None:
        for words, happens in (on or {}).items():
            if words in line:
                happens()

    fleet, numbers = r.Kubernetes(cluster.kubectl), bell or Bell(cluster)
    return r.roll(fleet, numbers, cluster.clock, NEW, hear, despite)


def test_a_good_version_ends_up_everywhere(cluster: Cluster) -> None:
    assert go(cluster) == (r.DONE, f"3 workers and everything else on {NEW}")
    assert cluster.everything_on(NEW)
    assert cluster.most_missing == 1  # never two workers down at the same time


def test_nobody_follows_during_the_first_ten_minutes(cluster: Cluster) -> None:
    bell = Bell(cluster, rings_at=590)
    assert go(cluster, bell)[0] == r.WENT_BACK
    assert cluster.most_new == 1


def test_the_poller_moves_when_every_worker_can_read_what_it_writes(cluster: Cluster) -> None:
    before: dict[str, set[str]] = {}

    def look() -> None:
        for program in ("worker", "poller"):
            before[program] = {p.image for p in cluster.running(program)}

    go(cluster, on={"the poller follows": look})
    assert before == {"worker": {NEW}, "poller": {OLD}}


def test_kubernetes_stops_at_one_even_with_nobody_there(cluster: Cluster) -> None:
    r.Kubernetes(cluster.kubectl).start(OLD, NEW)
    cluster.clock.sleep(86_000)  # almost a day
    assert [p.image for p in cluster.running("worker")].count(NEW) == 1
    assert cluster.most_new == 1


@pytest.mark.parametrize("ring", [5, 40, 300, 600, 640, 700, 800, 1000])
def test_an_alarm_at_any_point_takes_everyone_back(cluster: Cluster, ring: float) -> None:
    end, why = go(cluster, Bell(cluster, rings_at=ring, only_if_new_is_out=True))
    assert end == r.WENT_BACK
    assert "OldestUpdateWaitsTooLong" in why
    assert cluster.everything_on(OLD)


@pytest.mark.parametrize(("ring", "most"), [(300, 40), (1000, 180)])
def test_the_way_back_is_short(cluster: Cluster, ring: float, most: float) -> None:
    """Seconds from the alarm until everything runs the old version: one worker, then all three."""
    go(cluster, Bell(cluster, rings_at=ring))
    assert cluster.everything_on(OLD)
    assert cluster.clock.time - ring < most


@pytest.mark.parametrize(("program", "most_new"), [("worker", 1), ("poller", 3), ("status", 3)])
def test_a_version_that_does_not_start_goes_back(
    cluster: Cluster, program: str, most_new: int
) -> None:
    cluster.never_ready = {(program, NEW)}
    end, why = go(cluster)
    assert end == r.WENT_BACK
    assert "still not" in why
    assert cluster.everything_on(OLD)
    assert cluster.most_new == most_new
    if program == "worker":
        assert cluster.clock.time < r.START_UP + 40


@pytest.mark.parametrize("boot", [0, 40])
@pytest.mark.parametrize("program", ["worker", "poller", "status"])
def test_a_program_that_falls_over_takes_everyone_back(
    cluster: Cluster, program: str, boot: float
) -> None:
    """With 0 it is up again before we look, and only the count of restarts gives it away."""
    cluster.crashes_after, cluster.boot = {(program, NEW): 200}, boot
    end, why = go(cluster)
    assert end == r.WENT_BACK
    assert "had to be started again" in why
    assert cluster.everything_on(OLD)


def test_so_does_a_worker_that_only_starts_to_at_the_end(cluster: Cluster) -> None:
    def start_to_fall_over() -> None:
        cluster.crashes_after = {("worker", NEW): 200}

    cluster.boot = 0
    end, why = go(cluster, on={"300 seconds": start_to_fall_over})
    assert end == r.WENT_BACK
    assert "had to be started again" in why
    assert cluster.everything_on(OLD)


@pytest.mark.parametrize("program", ["worker", "poller"])
def test_one_that_quietly_does_nothing_takes_everyone_back(cluster: Cluster, program: str) -> None:
    """The other workers do its share, and a quiet feed is no alarm for a while."""
    end, why = go(cluster, Bell(cluster, lazy={(program, NEW)}))
    assert end == r.WENT_BACK
    assert "got 0 things done" in why
    assert cluster.everything_on(OLD)


@pytest.mark.parametrize(("machines", "ends"), [(1, r.DONE), (2, r.WENT_BACK)])
def test_one_machine_may_go_at_the_end_but_not_two(
    cluster: Cluster, machines: int, ends: str
) -> None:
    def take_away() -> None:
        for pod in cluster.running("worker")[:machines]:
            pod.machine_gone = cluster.clock.time

    assert go(cluster, on={"300 seconds": take_away})[0] == ends
    assert cluster.everything_on(NEW if ends == r.DONE else OLD)


def test_the_status_page_has_to_stay_because_the_alarms_need_it(cluster: Cluster) -> None:
    def take_away() -> None:
        [page] = cluster.running("status")
        page.machine_gone = cluster.clock.time

    end, why = go(cluster, on={"300 seconds": take_away})
    assert end == r.WENT_BACK
    assert "not everything stayed up" in why
    assert cluster.everything_on(OLD)


@pytest.mark.parametrize("how", ["pushed off", "machine gone"])
def test_a_worker_lost_last_week_does_not_block_a_release(cluster: Cluster, how: str) -> None:
    """Its replacement has long been running, but Kubernetes keeps the lost one on the list."""
    if how == "pushed off":
        cluster.push_off(cluster.pods[0])
    else:
        cluster.pods[0].machine_gone = 0
    cluster.clock.sleep(400)
    assert len(cluster.pods) == 6
    assert go(cluster)[0] == r.DONE


def test_nothing_starts_while_an_alarm_is_ringing(cluster: Cluster) -> None:
    assert go(cluster, Bell(cluster, rings_at=0))[0] == r.NOT_STARTED
    assert cluster.most_new == 0
    assert cluster.everything_on(OLD)


@dataclass
class Bells(Bell):
    """Several alarms, each from some moment on."""

    since: dict[str, float] = field(default_factory=dict)

    def ringing(self) -> list[str]:
        return [name for name, at in self.since.items() if self.cluster.clock.time >= at]


def test_a_version_that_ends_an_alarm_can_get_out(cluster: Cluster) -> None:
    """The alarm rings before it, and goes on ringing until every worker has the new version."""
    ringing = Bells(cluster, since={"WorkersFail": 0, "UpdatesOverdue": 0})
    assert go(cluster, ringing, despite=["UpdatesOverdue", "WorkersFail"])[0] == r.DONE
    assert cluster.everything_on(NEW)


@pytest.mark.parametrize("other", ["UpdatesOverdue", "WorkersFailOften"])
def test_an_alarm_that_nobody_named_still_stops_it(cluster: Cluster, other: str) -> None:
    """Also one that begins like the one that somebody did name."""
    ringing = Bells(cluster, since={"WorkersFail": 0, other: 0})
    end, why = go(cluster, ringing, despite=["WorkersFail"])
    assert (end, why) == (r.NOT_STARTED, f"already in trouble: {other}")
    assert cluster.most_new == 0


@pytest.mark.parametrize("ring", [5, 300, 700, 1000])
def test_an_alarm_that_nobody_named_still_takes_it_back(cluster: Cluster, ring: float) -> None:
    ringing = Bells(cluster, since={"WorkersFail": 0, "UpdatesOverdue": ring})
    end, why = go(cluster, ringing, despite=["WorkersFail"])
    assert (end, why) == (r.WENT_BACK, "alarm: UpdatesOverdue")
    assert cluster.everything_on(OLD)


def test_silence_cannot_be_left_out(cluster: Cluster) -> None:
    """Naming an alarm is no reason to go on when nobody can say what is ringing."""
    assert go(cluster, Bell(cluster, silent_from=0), despite=["WorkersFail"])[0] == r.NOT_STARTED


@pytest.mark.parametrize(
    ("said", "names"),
    [
        ([], []),  # by hand
        (["--despite", ""], []),  # by the machine, when nobody named one
        (["--despite", "WorkersFail UpdatesOverdue"], ["WorkersFail", "UpdatesOverdue"]),
    ],
)
def test_the_names_get_from_the_command_line_to_the_roll(
    monkeypatch: pytest.MonkeyPatch, said: list[str], names: list[str]
) -> None:
    given: list[Any] = []

    def pretend(*args: Any) -> tuple[str, str]:
        given.extend(args)
        return r.DONE, "in words only"

    monkeypatch.setattr(r, "roll", pretend)
    monkeypatch.setattr("signal.signal", lambda *_: None)
    monkeypatch.setattr("sys.argv", ["roll.py", *said, NEW])
    assert r.main() == 0
    assert (given[3], given[-1]) == (NEW, names)


def test_not_being_able_to_ask_counts_as_an_alarm(cluster: Cluster) -> None:
    end, why = go(cluster, Bell(cluster, silent_from=200))
    assert end == r.WENT_BACK
    assert "nobody answers" in why
    assert cluster.everything_on(OLD)


def test_one_lost_question_does_not(cluster: Cluster) -> None:
    assert go(cluster, Bell(cluster, silent_from=200, silent_for=8))[0] == r.DONE


def test_a_cluster_that_is_gone_for_a_minute_goes_back_once_it_answers(cluster: Cluster) -> None:
    cluster.deaf = (200, 260)
    assert go(cluster)[0] == r.WENT_BACK
    assert cluster.everything_on(OLD)


@pytest.mark.parametrize("after", [False, True])
def test_any_one_lost_answer_does_no_harm(after: bool) -> None:
    """Every command of a whole roll in turn: it never arrived, or it did and we were not told."""
    whole = Cluster(Clock())
    go(whole)
    not_started = []
    for call in range(1, whole.calls + 1):
        cluster = Cluster(Clock(), fails_at=call, fails_with=OSError, fails_after=after)
        end, _ = go(cluster)
        assert end in (r.DONE, r.NOT_STARTED)
        assert cluster.everything_on(NEW if end == r.DONE else OLD)
        if end == r.NOT_STARTED:
            not_started.append(call)
    # The start is two commands, a look and the change itself. It is not tried a second time.
    assert not_started == ([3] if after else [3, 4])


def test_the_same_version_again_changes_nothing(cluster: Cluster) -> None:
    go(cluster)
    before = [p.name for p in cluster.running()]
    assert go(cluster) == (r.DONE, "already there")
    assert [p.name for p in cluster.running()] == before


def test_if_someone_else_changed_the_version_we_leave_it_alone(cluster: Cluster) -> None:
    def someone_is_faster() -> None:
        cluster.about = usual("feedlag:hand-made")

    end, why = go(cluster, on={"one worker moves": someone_is_faster})
    assert end == r.NOT_STARTED
    assert "test failed" in why
    assert cluster.about == usual("feedlag:hand-made")


@pytest.mark.parametrize("program", ["worker", "poller", "status"])
def test_when_the_old_version_does_not_come_up_either_a_person_is_called(
    cluster: Cluster, program: str
) -> None:
    def the_old_one_breaks_too() -> None:
        cluster.never_ready = {(program, NEW), (program, OLD)}

    cluster.never_ready = {(program, NEW)}
    with pytest.raises(r.NeedsAPerson):
        go(cluster, on={"going back": the_old_one_breaks_too})
    assert cluster.note == OLD  # so the next roll knows where to start


@pytest.mark.parametrize("moment", [100, 650, 900])
def test_told_to_stop_it_first_puts_everything_back(cluster: Cluster, moment: float) -> None:
    class Impatient(Bell):
        def ringing(self) -> list[str]:
            if self.cluster.clock.time > moment and self.cluster.image("worker") == NEW:
                r.stop()  # what a stop signal runs
            return []

    with pytest.raises(SystemExit):
        go(cluster, Impatient(cluster))
    assert cluster.everything_on(OLD)


def comes_back_right(call: int, after: bool, wait: float, ring: float) -> None:
    """The script dies at one call. Kubernetes carries on alone until someone starts a new roll.

    The first thing that roll does is go back to the old version, unless the one before had
    already come to an end.
    """
    cluster = Cluster(Clock(), fails_at=call, fails_after=after)
    bell = Bell(cluster, rings_at=ring, only_if_new_is_out=True)
    let_go: list[bool] = []
    try:
        go(cluster, bell, on={"the other workers follow": lambda: let_go.append(True)})
        finished = True
    except Killed:
        finished = False
    cluster.clock.sleep(wait)
    assert let_go or cluster.most_new <= 1  # Kubernetes never goes further than we had told it to
    half_done = cluster.note is not None

    cluster.fails_at, cluster.dead, bell.rings_at = -1, False, float("inf")
    end, _ = go(cluster, bell)
    assert end == (r.CLEANED_UP if half_done else r.DONE)
    assert not (finished and half_done)
    assert cluster.everything_on(OLD if half_done else NEW)
    # And from there a release works again.
    assert go(cluster, bell)[0] == r.DONE
    assert cluster.everything_on(NEW)
    assert cluster.most_missing == 1


@pytest.mark.parametrize("ring", [300, 1000, float("inf")])
@pytest.mark.parametrize("after", [False, True])
def test_killed_at_every_single_step(after: bool, ring: float) -> None:
    """Not a sample. A roll takes a known number of commands, and we die at each of them.

    Once from the start of a roll that ends well, and twice from the moment one turns back.
    """
    whole, turned_back = Cluster(Clock()), [0]
    bell = Bell(whole, rings_at=ring, only_if_new_is_out=True)
    go(whole, bell, on={"going back": lambda: turned_back.append(whole.calls)})
    for call in range(turned_back[-1] + 1, whole.calls + 1):
        comes_back_right(call, after, wait=0, ring=ring)
        comes_back_right(call, after, wait=700, ring=ring)


@settings(max_examples=200, deadline=None)
@given(
    call=st.integers(1, 300),
    after=st.booleans(),
    wait=st.floats(0, 2000),
    ring=st.floats(0, 1500),
)
def test_killed_while_an_alarm_is_ringing(call: int, after: bool, wait: float, ring: float) -> None:
    """The two together: also dying on the way back, or while waiting for it."""
    comes_back_right(call, after, wait, ring)


# What GitHub sends to the machine


def ask(folder: Path, *, despite: str = "", refuses: bool = False) -> tuple[bool, str, list[str]]:
    """The step that asks, as it is, with an `aws` of ours. Did it go well, what did it write down,
    and what did it say to AWS?
    """
    job = yaml.safe_load(RELEASE.read_text())["jobs"]["roll"]
    [step] = [step for step in job["steps"] if step.get("id") == "ask"]
    filled_in = {
        "${{ needs.image.outputs.image }}": NEW,
        "${{ vars.MAIN_MACHINE }}": "i-1",
        "${{ inputs.despite }}": despite,
    }
    answer = "echo 'no such machine' >&2; exit 254" if refuses else "echo command-1"
    (folder / "aws").write_text(f"""#!/bin/bash\nprintf '%s\\0' "$@" > {folder}/said\n{answer}\n""")
    (folder / "aws").chmod(0o755)
    (folder / "output").touch()
    env = {"PATH": f"{folder}:{os.environ['PATH']}", "GITHUB_OUTPUT": str(folder / "output")}
    env |= {name: filled_in[value] for name, value in (job["env"] | step["env"]).items()}
    done = subprocess.run(["bash", "-e", "-c", step["run"]], env=env, capture_output=True)
    said = (folder / "said").read_text().split("\0")
    return done.returncode == 0, (folder / "output").read_text(), said


def test_nobody_is_named_unless_somebody_does_it() -> None:
    """A name that stays in the form would leave that alarm out of every release."""
    on = yaml.safe_load(RELEASE.read_text())[True]  # what YAML makes of the word "on"
    assert "default" not in on["workflow_dispatch"]["inputs"]["despite"]


needs_jq = pytest.mark.skipif(shutil.which("jq") is None, reason="GitHub's machines have jq")


@needs_jq
@pytest.mark.parametrize("despite", ["", "WorkersFail UpdatesOverdue"])
def test_alarms_are_only_mentioned_if_somebody_named_them(tmp_path: Path, despite: str) -> None:
    fine, noted, said = ask(tmp_path, despite=despite)
    assert (fine, noted) == (True, "command=command-1\n")
    sent = json.loads(said[said.index("--parameters") + 1])
    assert sent == {"image": [NEW]} | ({"despite": [despite]} if despite else {})


@needs_jq
def test_a_refusal_ends_the_release_right_there(tmp_path: Path) -> None:
    assert ask(tmp_path, refuses=True)[:2] == (False, "")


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
            {"labels": {"alertname": "NotOurs", "stops_a_release": "no"}, "state": "firing"},
            {"labels": {"alertname": "Ours", "stops_a_release": "yes"}, "state": "firing"},
        ]
    }
    assert real.ringing() == ["FeedIsQuiet", "Ours"]


def test_how_much_one_worker_did(prometheus: tuple[r.Prometheus, dict[str, Any]]) -> None:
    real, say = prometheus
    say["data"] = {"result": [{"metric": {}, "value": [1.8e9, "42"]}]}
    assert real.done_by("worker-x1") == 42
    assert "pod%3D%22worker-x1%22" in say["asked"]
    say["data"] = {"result": []}  # it has not been read once yet
    assert real.done_by("worker-x1") == 0


def test_an_error_page_is_not_all_quiet(prometheus: tuple[r.Prometheus, dict[str, Any]]) -> None:
    real, say = prometheus
    say["status"] = 503
    with pytest.raises(OSError, match="503"):
        real.ringing()
