#!/usr/bin/env python3
"""Put a new version out, watch it, and take it back if anything looks wrong.

One worker gets the new version first. For ten minutes we watch the alarms, and we check that this
worker gets work done. Only then do the others follow, one at a time, and we watch five minutes
more. If there is trouble at any point, every worker goes back to the old version. Nobody has to be
awake for that.

This file needs nothing but Python 3.9. It is installed on the machine and is not part of the image
it replaces: a broken release must not take the way back down with it.

    roll.py ghcr.io/owner/feedlag@sha256:0123...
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
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, NoReturn, Protocol, TypeVar

WATCH = 600.0  # how long the first worker is on trial
AFTER = 300.0  # and how long all of them: some faults only show once the last old worker is gone
EVERY = 15.0  # seconds between two looks
START_UP = 300.0  # a worker that is not ready by then will not get there
AT_LEAST = 10  # updates the first worker must finish while it is watched
ASKS = 3  # one lost question means nothing, three in a row do

T = TypeVar("T")

DONE = "done"
NOT_STARTED = "not started"
WENT_BACK = "went back"
CLEANED_UP = "cleaned up"  # an earlier roll had died halfway


@dataclass(frozen=True)
class Worker:
    name: str
    image: str
    ready: bool
    restarts: int


@dataclass(frozen=True)
class Look:
    """What the cluster says right now."""

    image: str  # the version the workers are supposed to run
    came_from: str  # the version before, while a roll is under way, else ""
    wanted: int
    workers: tuple[Worker, ...]

    def up(self, image: str) -> set[str]:
        return {w.name for w in self.workers if w.image == image and w.ready}

    def all_on(self, image: str) -> bool:
        return len(self.up(image)) == len(self.workers) == self.wanted


class Fleet(Protocol):
    def look(self) -> Look: ...
    def start(self, old: str, new: str) -> None:
        """Move one worker to `new` and no more, and write down `old` in the same step."""
        ...

    def go_on(self) -> None:
        """Let the others follow."""
        ...

    def put_back(self, old: str) -> None: ...
    def finish(self) -> None:
        """Forget the note about where we came from."""
        ...


class Alarms(Protocol):
    def ringing(self) -> list[str]: ...
    def settled(self, worker: str) -> float:
        """How many updates this worker has brought to an end since it started."""
        ...


class Clock(Protocol):
    def now(self) -> float: ...
    def sleep(self, seconds: float) -> None: ...


class Trouble(Exception):
    """The new version must not stay."""


class NeedsAPerson(Exception):
    """Even the old version does not come up. The note stays, so the next roll starts here."""


def roll(
    fleet: Fleet, alarms: Alarms, clock: Clock, new: str, say: Callable[[str], None] = print
) -> tuple[str, str]:
    """Returns how it ended, and why."""

    def patiently(what: str, ask: Callable[[], T]) -> T:
        for attempt in range(1, ASKS):
            try:
                return ask()
            except OSError as error:
                say(f"{what}, attempt {attempt}: {error}")
                clock.sleep(5)
        return ask()

    def look() -> Look:
        return patiently("looking at the workers", fleet.look)

    def ringing() -> list[str]:
        try:
            return patiently("asking for alarms", alarms.ringing)
        except OSError:
            return ["nobody answers when we ask for alarms"]  # not knowing is not all quiet

    def check() -> Look:
        if heard := ringing():
            raise Trouble("alarm: " + ", ".join(heard))
        seen = look()
        # The others can cover for a worker that keeps falling over, and then no alarm rings.
        if fell := [w.name for w in seen.workers if w.image == new and w.restarts]:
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

    def watch(seconds: float, fine: Callable[[Look], bool], if_not: str) -> None:
        until = clock.now() + seconds
        while clock.now() < until:
            clock.sleep(EVERY)
            if not fine(check()):
                raise Trouble(if_not)

    def back(old: str) -> None:
        for attempt in range(10):
            try:
                fleet.put_back(old)
                wait("back on the old version", lambda x: x.all_on(old), START_UP, look)
                fleet.finish()
                return
            except Exception as error:
                say(f"going back, attempt {attempt + 1}: {error}")
                clock.sleep(EVERY)
        raise NeedsAPerson(f"the workers do not come up on {old} either")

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
    try:
        say(f"one worker moves from {old} to {new}")
        try:
            fleet.start(old, new)
        except OSError as error:
            if not look().came_from:  # someone else was faster, or it never got there
                return NOT_STARTED, str(error)
        seen = wait("one new worker", lambda x: any(w.image == new for w in x.workers), START_UP)
        [first] = [w.name for w in seen.workers if w.image == new]
        wait(f"ready: {first}", lambda x: first in x.up(new), START_UP)

        say(f"watching {first} for {WATCH:.0f} seconds")
        before = patiently("counting its work", lambda: alarms.settled(first))
        watch(WATCH, lambda x: first in x.up(new), f"{first} did not stay up")
        # A worker that does nothing raises no alarm, because the others do its share.
        did = patiently("counting its work", lambda: alarms.settled(first)) - before
        if did < AT_LEAST:
            raise Trouble(f"{first} finished {did:.0f} updates, expected at least {AT_LEAST}")

        say(f"{first} finished {did:.0f} updates, the others follow")
        patiently("letting the others follow", fleet.go_on)
        wait("everyone on the new version", lambda x: x.all_on(new), START_UP * now.wanted)
        say(f"watching all of them for {AFTER:.0f} seconds")
        # Machines come and go, so one worker may be missing. Two at once is no accident.
        watch(AFTER, lambda x: len(x.up(new)) >= now.wanted - 1, "two or more workers are not up")
        patiently("taking the note off", fleet.finish)
        return DONE, f"{now.wanted} workers on {new}"
    except BaseException as why:  # Ctrl-C and a stop signal count too: never leave it half done
        say(f"going back to {old}: {why or type(why).__name__}")
        back(old)
        if not isinstance(why, Exception):
            raise
        return WENT_BACK, str(why)


# The real ones


USUAL = {"minReadySeconds": 60, "progressDeadlineSeconds": 600}  # as in k8s/worker.yaml
A_DAY = {"minReadySeconds": 86_400, "progressDeadlineSeconds": 90_000}


class Kubernetes:
    """A Deployment, through kubectl. It is told to replace one worker at a time.

    We change the image, our note, and how long a new worker must have been fine before Kubernetes
    goes on to the next one. For the first worker that is a day. So Kubernetes itself stops there,
    and it does so even if this script has died in the meantime.
    """

    NOTE = "feedlag/rolling-from"

    def __init__(
        self,
        kubectl: Callable[[list[str]], str],
        *,
        namespace: str = "feedlag",
        deployment: str = "worker",
        container: str = "worker",
    ) -> None:
        self._kubectl, self._container = kubectl, container
        self._scope, self._name = ["--namespace", namespace], deployment

    def look(self) -> Look:
        about = self._get("deployment", self._name)
        labels = about["spec"]["selector"]["matchLabels"]
        pods = self._get("pods", "--selector", ",".join(f"{k}={v}" for k, v in labels.items()))
        return Look(
            image=self._ours(about["spec"]["template"]["spec"])["image"],
            came_from=about["metadata"].get("annotations", {}).get(self.NOTE, ""),
            wanted=about["spec"]["replicas"],
            workers=tuple(
                self._worker(p)
                for p in pods["items"]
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
        about = self._get("deployment", self._name)
        names = [c["name"] for c in about["spec"]["template"]["spec"]["containers"]]
        image = f"/spec/template/spec/containers/{names.index(self._container)}/image"
        note = "/metadata/annotations/" + self.NOTE.replace("/", "~1")
        steps = [
            {"op": "test", "path": image, "value": old},
            {"op": "add", "path": note, "value": old},
            *({"op": "add", "path": f"/spec/{k}", "value": v} for k, v in A_DAY.items()),
            {"op": "replace", "path": image, "value": new},
        ]
        self._patch("json", steps)

    def go_on(self) -> None:
        self._patch("strategic", {"spec": USUAL})

    def put_back(self, old: str) -> None:
        pods = {"spec": {"containers": [{"name": self._container, "image": old}]}}
        self._patch("strategic", {"spec": {**USUAL, "template": pods}})

    def finish(self) -> None:
        self._patch("strategic", {"metadata": {"annotations": {self.NOTE: None}}})

    def _get(self, *what: str) -> dict[str, Any]:
        got: dict[str, Any] = json.loads(
            self._kubectl(["get", *what, *self._scope, "--output", "json"])
        )
        return got

    def _patch(self, kind: str, body: object) -> None:
        self._kubectl(
            [
                *["patch", "deployment", self._name, *self._scope],
                *["--type", kind, "--patch", json.dumps(body)],
            ]
        )

    def _ours(self, spec: dict[str, Any]) -> dict[str, Any]:
        [ours] = [c for c in spec["containers"] if c["name"] == self._container]
        return dict(ours)

    def _worker(self, pod: dict[str, Any]) -> Worker:
        status = pod["status"]
        # Each container says "ready" too, but nobody corrects that on a machine that is gone.
        ready = {"type": "Ready", "status": "True"}.items()
        return Worker(
            name=pod["metadata"]["name"],
            image=self._ours(pod["spec"])["image"],
            ready=any(ready <= c.items() for c in status.get("conditions", [])),
            restarts=sum(s["restartCount"] for s in status.get("containerStatuses", [])),
        )


class Prometheus:
    def __init__(self, url: str) -> None:
        self.url = url.rstrip("/")

    def ringing(self) -> list[str]:
        found = self._ask("alerts", {})["alerts"]
        return sorted({a["labels"]["alertname"] for a in found if a["state"] == "firing"})

    def settled(self, worker: str) -> float:
        query = f'sum(feedlag_updates_settled_total{{pod="{worker}"}})'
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
    given = cli.parse_args()
    signal.signal(signal.SIGTERM, stop)

    def say(line: str) -> None:
        print(time.strftime("%H:%M:%S"), line, flush=True)

    end, why = roll(
        Kubernetes(run_kubectl), Prometheus(given.prometheus), WallClock(), given.image, say
    )
    say(f"{end}: {why}")
    return 0 if end == DONE else 1


if __name__ == "__main__":
    sys.exit(main())
