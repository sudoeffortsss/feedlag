#!/usr/bin/env python3
"""Put a new version out, watch it, and take it back if anything looks wrong.

One worker gets the new version first. For ten minutes we watch the alarms, and we check that this
worker gets work done. Only then do the others follow, one at a time. The poller comes last, because
the workers must understand whatever a new one puts on the queue, and with it the status page and
the daily check. Then we watch five minutes more. If there is trouble at any point, everything goes
back to the old version. Nobody has to be awake for that.

This file needs nothing but Python 3.9. It is installed on the machine and is not part of the image
it replaces: a broken release must not take the way back down with it.

    roll.py ghcr.io/owner/feedlag@sha256:0123...

It does not start while an alarm is ringing. If the new version is there to end it, say which one:

    roll.py --despite "WorkersFail UpdatesOverdue" ghcr.io/owner/feedlag@sha256:0123...

Those two count for nothing then. Any other one still takes everything back. Only the one about too
many questions to npm never counts, see monitor/alarms.yml.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Any, NoReturn, Protocol, TypeVar

WATCH = 600.0  # how long the first worker is on trial
AFTER = 300.0  # and how long all of them: some faults only show once the last old worker is gone
EVERY = 15.0  # seconds between two looks
START_UP = 300.0  # a worker that is not ready by then will not get there
AT_LEAST = 10  # updates a worker must finish while it is watched, or pages a poller must read
ASKS = 3  # one lost question means nothing, three in a row do

SINGLES = ("poller", "status")  # there is one of each, so none can go first

T = TypeVar("T")

DONE = "done"
NOT_STARTED = "not started"
WENT_BACK = "went back"
CLEANED_UP = "cleaned up"  # an earlier roll had died halfway


@dataclass(frozen=True)
class Pod:
    program: str  # worker, or one of the singles
    name: str
    image: str
    ready: bool
    restarts: int


@dataclass(frozen=True)
class Look:
    """What the cluster says right now."""

    image: str  # the version the workers are supposed to run
    came_from: str  # the version before, while a roll is under way, else ""
    wanted: int  # how many workers there should be
    pods: tuple[Pod, ...]

    def up(self, program: str, image: str) -> set[str]:
        return {
            p.name for p in self.pods if (p.program, p.image, p.ready) == (program, image, True)
        }

    def workers_on(self, image: str) -> bool:
        workers = [p for p in self.pods if p.program == "worker"]
        return len(self.up("worker", image)) == len(workers) == self.wanted

    def singles_on(self, image: str) -> bool:
        return all(len(self.up(program, image)) == 1 for program in SINGLES)

    def all_on(self, image: str) -> bool:
        return self.workers_on(image) and self.singles_on(image)


class Fleet(Protocol):
    def look(self) -> Look: ...
    def start(self, old: str, new: str) -> None:
        """Move one worker to `new` and no more, and write down `old` in the same step."""
        ...

    def go_on(self) -> None:
        """Let the other workers follow."""
        ...

    def bring_along(self, image: str) -> None:
        """Move everything that is not a worker."""
        ...

    def put_back(self, old: str) -> None:
        """All the workers, however many have moved."""
        ...

    def finish(self) -> None:
        """Forget the note about where we came from."""
        ...


class Numbers(Protocol):
    def ringing(self) -> list[str]:
        """The alarms that are on, without those that say nothing about a version."""
        ...

    def done_by(self, pod: str) -> float:
        """Updates a worker has brought to an end since it started, or pages a poller has read."""
        ...


class Clock(Protocol):
    def now(self) -> float: ...
    def sleep(self, seconds: float) -> None: ...


class Trouble(Exception):
    """The new version must not stay."""


class NeedsAPerson(Exception):
    """Even the old version does not come up. The note stays, so the next roll starts here."""


def roll(
    fleet: Fleet,
    numbers: Numbers,
    clock: Clock,
    new: str,
    say: Callable[[str], None] = print,
    despite: Collection[str] = (),
) -> tuple[str, str]:
    """Returns how it ended, and why. `despite` names alarms that a person knows about."""

    def patiently(what: str, ask: Callable[[], T]) -> T:
        for attempt in range(1, ASKS):
            try:
                return ask()
            except OSError as error:
                say(f"{what}, attempt {attempt}: {error}")
                clock.sleep(5)
        return ask()

    def look() -> Look:
        return patiently("looking at the cluster", fleet.look)

    def ringing() -> list[str]:
        try:
            heard = patiently("asking for alarms", numbers.ringing)
        except OSError:
            return ["nobody answers when we ask for alarms"]  # not knowing is not all quiet
        return [name for name in heard if name not in despite]

    def done_by(pod: str) -> float:
        return patiently("counting its work", lambda: numbers.done_by(pod))

    def check() -> Look:
        if heard := ringing():
            raise Trouble("alarm: " + ", ".join(heard))
        seen = look()
        # The others can cover for a worker that keeps falling over, and then no alarm rings.
        if fell := [p.name for p in seen.pods if p.image == new and p.restarts]:
            raise Trouble(f"{', '.join(fell)} had to be started again")
        return seen

    def wait(
        what: str, enough: Callable[[Look], bool], most: float, ask: Callable[[], Look] = check
    ) -> Look:
        until = clock.now() + most
        while not enough(seen := ask()):
            if clock.now() >= until:
                raise Trouble(f"after {most:.0f} seconds still not {what}")
            clock.sleep(2)
        return seen

    def watch(who: str, seconds: float, fine: Callable[[Look], bool], if_not: str) -> None:
        say(f"watching for {seconds:.0f} seconds, {who} above all")
        before, until = done_by(who), clock.now() + seconds
        while clock.now() < until:
            clock.sleep(EVERY)
            if not fine(check()):
                raise Trouble(if_not)
        # One that does nothing raises no alarm as long as others do its share.
        if (did := done_by(who) - before) < AT_LEAST:
            raise Trouble(f"{who} got {did:.0f} things done, expected at least {AT_LEAST}")
        say(f"{who} got {did:.0f} things done")

    def back(old: str) -> None:
        for attempt in range(10):
            try:
                fleet.put_back(old)
                fleet.bring_along(old)
                wait("back on the old version", lambda x: x.all_on(old), START_UP, look)
                fleet.finish()
                return
            except Exception as error:
                say(f"going back, attempt {attempt + 1}: {error}")
                clock.sleep(EVERY)
        raise NeedsAPerson(f"not everything comes up on {old} either")

    now = look()
    if now.came_from:
        say(f"an earlier roll never finished, going back to {now.came_from}")
        back(now.came_from)
        return CLEANED_UP, f"back on {now.came_from}, start again"
    if now.image == new:
        return DONE, "already there"
    if heard := ringing():
        return NOT_STARTED, "already in trouble: " + ", ".join(heard)

    old = now.image
    if despite:
        say(f"paying no attention to {', '.join(despite)}")
    try:
        say(f"one worker moves from {old} to {new}")
        try:
            fleet.start(old, new)
        except OSError as error:
            if not look().came_from:  # someone else was faster, or it never got there
                return NOT_STARTED, str(error)
        seen = wait("one new worker", lambda x: any(p.image == new for p in x.pods), START_UP)
        [first] = [p.name for p in seen.pods if p.image == new]
        wait(f"ready: {first}", lambda x: first in x.up("worker", new), START_UP)
        watch(first, WATCH, lambda x: first in x.up("worker", new), f"{first} did not stay up")

        say("the other workers follow")
        patiently("letting them follow", fleet.go_on)
        wait("all workers new", lambda x: x.workers_on(new), START_UP * now.wanted)

        say("the poller follows, and the rest")
        patiently("moving the rest", lambda: fleet.bring_along(new))
        seen = wait("everything new", lambda x: x.singles_on(new), START_UP)
        [poller] = seen.up("poller", new)
        # Machines come and go, so one worker may be missing. Two at once is no accident. The status
        # page has to be there, because the alarms are made from its numbers.
        enough = now.wanted - 1
        watch(
            poller,
            AFTER,
            lambda x: len(x.up("worker", new)) >= enough and x.singles_on(new),
            "not everything stayed up",
        )
        patiently("taking the note off", fleet.finish)
        return DONE, f"{now.wanted} workers and everything else on {new}"
    except BaseException as why:  # Ctrl-C and a stop signal count too: never leave it half done
        say(f"going back to {old}: {why or type(why).__name__}")
        back(old)
        if not isinstance(why, Exception):
            raise
        return WENT_BACK, str(why)


# The real ones


USUAL = {"minReadySeconds": 60, "progressDeadlineSeconds": 600}  # as in k8s/worker.yaml
A_DAY = {"minReadySeconds": 86_400, "progressDeadlineSeconds": 90_000}


def with_image(program: str, image: str) -> dict[str, Any]:
    return {"template": {"spec": {"containers": [{"name": program, "image": image}]}}}


def image_in(spec: dict[str, Any], program: str) -> str:
    [image] = [c["image"] for c in spec["containers"] if c["name"] == program]
    return str(image)


class Kubernetes:
    """The files in k8s/, through kubectl. They say that workers are replaced one at a time.

    We change the image, our note, and how long a new worker must have been fine before Kubernetes
    goes on to the next one. For the first worker that is a day. So Kubernetes itself stops there,
    and it does so even if this script has died in the meantime.
    """

    NOTE = "feedlag/rolling-from"

    def __init__(self, kubectl: Callable[[list[str]], str]) -> None:
        self._kubectl = kubectl

    def look(self) -> Look:
        about = self._get("deployment", "worker")
        ours = f"program in (worker, {', '.join(SINGLES)})"
        pods = self._get("pods", "--selector", ours)["items"]
        return Look(
            image=image_in(about["spec"]["template"]["spec"], "worker"),
            came_from=about["metadata"].get("annotations", {}).get(self.NOTE, ""),
            wanted=about["spec"]["replicas"],
            pods=tuple(
                self._pod(p)
                for p in pods
                # A pod whose machine is gone, or that was pushed off it, can stay on the list
                # for days. Its replacement is on the list as well.
                if not p["metadata"].get("deletionTimestamp")
                and p["status"].get("phase") not in ("Failed", "Succeeded")
            ),
        )

    def start(self, old: str, new: str) -> None:
        """All of it or nothing, and only if the version is still the one we saw.

        Any order of separate steps would have a gap in it. If the script died there, either
        Kubernetes would replace worker after worker with nobody watching, or the next roll would
        not know that this one was never finished.
        """
        about = self._get("deployment", "worker")
        names = [c["name"] for c in about["spec"]["template"]["spec"]["containers"]]
        image = f"/spec/template/spec/containers/{names.index('worker')}/image"
        note = "/metadata/annotations/" + self.NOTE.replace("/", "~1")
        steps = [
            {"op": "test", "path": image, "value": old},
            {"op": "add", "path": note, "value": old},
            *({"op": "add", "path": f"/spec/{k}", "value": v} for k, v in A_DAY.items()),
            {"op": "replace", "path": image, "value": new},
        ]
        self._patch("deployment", "worker", steps, "json")

    def go_on(self) -> None:
        self._patch("deployment", "worker", {"spec": USUAL})

    def bring_along(self, image: str) -> None:
        for program in SINGLES:
            self._patch("deployment", program, {"spec": with_image(program, image)})
        check = {"jobTemplate": {"spec": with_image("check", image)}}
        self._patch("cronjob", "check", {"spec": check})

    def put_back(self, old: str) -> None:
        self._patch("deployment", "worker", {"spec": {**USUAL, **with_image("worker", old)}})

    def finish(self) -> None:
        self._patch("deployment", "worker", {"metadata": {"annotations": {self.NOTE: None}}})

    def _get(self, *what: str) -> dict[str, Any]:
        got: dict[str, Any] = json.loads(
            self._kubectl(["get", *what, "--namespace", "feedlag", "--output", "json"])
        )
        return got

    def _patch(self, kind: str, name: str, body: object, how: str = "strategic") -> None:
        self._kubectl(
            [
                *["patch", kind, name, "--namespace", "feedlag"],
                *["--type", how, "--patch", json.dumps(body)],
            ]
        )

    def _pod(self, pod: dict[str, Any]) -> Pod:
        program, status = pod["metadata"]["labels"]["program"], pod["status"]
        # Each container says "ready" too, but nobody corrects that on a machine that is gone.
        ready = {"type": "Ready", "status": "True"}.items()
        return Pod(
            program=program,
            name=pod["metadata"]["name"],
            image=image_in(pod["spec"], program),
            ready=any(ready <= c.items() for c in status.get("conditions", [])),
            restarts=sum(s["restartCount"] for s in status.get("containerStatuses", [])),
        )


class Prometheus:
    def __init__(self, url: str) -> None:
        self.url = url.rstrip("/")

    def ringing(self) -> list[str]:
        """Without those that say nothing about a version. monitor/alarms.yml marks them."""
        found = [a["labels"] for a in self._ask("alerts", {})["alerts"] if a["state"] == "firing"]
        return sorted({x["alertname"] for x in found if x.get("stops_a_release") != "no"})

    def done_by(self, pod: str) -> float:
        # A worker only moves the first of these two, and a poller only the second.
        counts = "feedlag_updates_settled_total|feedlag_pages_total"
        query = f'sum({{__name__=~"{counts}", pod="{pod}"}})'
        result = self._ask("query", {"query": query})["result"]
        return float(result[0]["value"][1]) if result else 0.0

    def _ask(self, what: str, how: dict[str, str]) -> dict[str, Any]:
        url = f"{self.url}/api/v1/{what}?{urllib.parse.urlencode(how)}"
        with urllib.request.urlopen(url, timeout=10) as reply:  # an error status raises OSError
            data: dict[str, Any] = json.load(reply)["data"]
        return data


class WallClock:
    def now(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


def run_kubectl(args: list[str]) -> str:
    program = os.environ.get("KUBECTL", "kubectl").split()
    try:
        done = subprocess.run([*program, *args], capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired as error:
        raise OSError("kubectl did not answer for a minute") from error
    if done.returncode:
        raise OSError(done.stderr.strip() or f"kubectl gave {done.returncode}")
    return done.stdout


def stop(*_: object) -> NoReturn:
    raise SystemExit("told to stop")


def main() -> int:
    cli = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    cli.add_argument("image")
    cli.add_argument("--prometheus", default="http://prometheus.feedlag:9090")
    cli.add_argument("--despite", default="", help="alarms to leave out, with a space between them")
    given = cli.parse_args()
    signal.signal(signal.SIGTERM, stop)

    def say(line: str) -> None:
        print(time.strftime("%H:%M:%S"), line, flush=True)

    end, why = roll(
        Kubernetes(run_kubectl),
        Prometheus(given.prometheus),
        WallClock(),
        given.image,
        say,
        given.despite.split(),
    )
    say(f"{end}: {why}")
    return 0 if end == DONE else 1


if __name__ == "__main__":
    sys.exit(main())
