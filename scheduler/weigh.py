"""All of npm in the table: how much memory, how long a start takes, and what one job costs.

python -m scheduler.weigh 4773892
SCHEDULER="python -m scheduler.plain" python -m scheduler.weigh 4773892 --no-rewrite

For a moment while the journal is written anew there are two of them on the disk.
"""

from __future__ import annotations

import argparse
import json
import random
import statistics
import string
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterable, Iterator
from itertools import batched
from pathlib import Path
from queue import SimpleQueue

import grpc

from feedlag.adapters import scheduler_pb2 as api
from feedlag.adapters.scheduler import SchedulerQueue
from feedlag.ports import Update

from .processes import COMMAND, Scheduler

SERVICE = "/feedlag.scheduler.v1.Scheduler/"
HOUR = 3_600_000


def names(many: int) -> Iterator[str]:
    """As long as real ones: 487 names seen in the feed had 19 letters on average, 49 at most."""
    rng = random.Random(1)
    filler = "".join(rng.choices(string.ascii_lowercase, k=1_000))
    for n in range(many):
        length = min(49, max(7, round(rng.gauss(19, 8))))
        start = rng.randrange(900)
        yield f"{n:x}-{filler[start : start + 49]}"[:length].ljust(7, "x")


def memory(pid: int) -> float:
    """In MB, counting what the system has squeezed or moved out as well."""
    said = subprocess.run(["footprint", "-p", str(pid)], capture_output=True, text=True).stdout
    for line in said.splitlines():
        if "Footprint:" in line:
            number, unit = line.split("Footprint:")[1].split()[:2]
            return float(number) * {"KB": 1 / 1024, "MB": 1, "GB": 1024}[unit]
    rss = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True)
    return int(rss.stdout) / 1024


def cpu_seconds(pid: int) -> float:
    said = subprocess.run(["ps", "-o", "time=", "-p", str(pid)], capture_output=True, text=True)
    minutes, seconds = said.stdout.split(":")
    return int(minutes) * 60 + float(seconds)


def hand_in(address: str, packages: Iterable[str], hours: int) -> None:
    channel = grpc.insecure_channel(address)
    submit = channel.unary_unary(
        SERVICE + "Submit", api.SubmitRequest.SerializeToString, api.SubmitReply.FromString
    )
    for some in batched(packages, 10_000, strict=False):  # one call can carry four megabytes
        request = api.SubmitRequest(wait_ms=hours * HOUR)
        for package in some:
            request.updates.add(package=package, rev=7, seq=119_000_000, seen_at=1.8e9)
        submit(request)
    channel.close()


def run_through(address: str, many: int) -> None:
    """One worker with a thousand hands takes `many` jobs and finishes each one at once."""
    said: SimpleQueue[api.FromWorker | None] = SimpleQueue()
    said.put(api.FromWorker(hello=api.Hello(name="w")))
    said.put(api.FromWorker(want=api.Want(more=1_000)))
    channel, finished = grpc.insecure_channel(address), 0
    work = channel.stream_stream(
        SERVICE + "Work", api.FromWorker.SerializeToString, api.ToWorker.FromString
    )
    for message in work(iter(said.get, None)):
        for job in message.jobs.jobs:
            said.put(api.FromWorker(done=api.Done(ticket=job.ticket)))
        if more := len(message.jobs.jobs):
            said.put(api.FromWorker(want=api.Want(more=more)))
        finished += message.answer.accepted
        if finished == many:
            break
    channel.close()


def longest_silence(queue: SchedulerQueue, over: threading.Event, found: list[float]) -> None:
    """Hands in something that is there already, over and over. How long does each answer take?"""
    known = Update(next(names(1)), 7, 119_000_000, False, 1.8e9)
    while not over.is_set():
        started = time.monotonic()
        queue.put([known], 25 * 3_600)
        found.append(time.monotonic() - started)


def main() -> None:
    flags = argparse.ArgumentParser()
    flags.add_argument("many", type=int)
    flags.add_argument("folder", nargs="?", help="where the journal goes")
    flags.add_argument("--no-rewrite", action="store_true")
    given = flags.parse_args()
    many, home = given.many, Path(tempfile.mkdtemp(prefix="weigh-", dir=given.folder))
    found: dict[str, float | int | str] = {"scheduler": " ".join(COMMAND)[-40:], "jobs": many}
    scheduler = Scheduler(home, slack=0)
    try:
        found["MB with an empty table"] = memory(scheduler.process.pid)
        started = time.monotonic()
        hand_in(scheduler.address, names(many), 24)
        found["seconds to hand all of them in"] = time.monotonic() - started
        found["MB with all of them"] = memory(scheduler.process.pid)
        found["MB of journal"] = scheduler.journal.stat().st_size / 1e6

        starts = []
        for _ in range(5):
            scheduler.kill()
            started = time.monotonic()
            scheduler.start()
            starts.append(time.monotonic() - started)
        assert f" {many} jobs" in scheduler.said, scheduler.said
        found["seconds for a start, median of 5"] = statistics.median(starts)
        found["seconds for a start, longest"] = max(starts)
        found["MB after a start"] = memory(scheduler.process.pid)

        passing, before = min(many, 100_000), cpu_seconds(scheduler.process.pid)
        started = time.monotonic()
        hand_in(scheduler.address, (f"passing-{n}" for n in range(passing)), 0)
        run_through(scheduler.address, passing)
        found["jobs a second, one worker"] = passing / (time.monotonic() - started)
        used = cpu_seconds(scheduler.process.pid) - before
        found["microseconds of processor per job"] = used / passing * 1e6

        if given.no_rewrite:
            return
        # All of them again with an earlier time. That is one more change for each, and then the
        # journal is more than twice as long as it has to be and is written anew.
        queue, over = SchedulerQueue(scheduler.address, patience=300), threading.Event()
        waits: list[float] = []
        watcher = threading.Thread(target=longest_silence, args=(queue, over, waits))
        watcher.start()
        hand_in(scheduler.address, names(many), 12)
        hand_in(scheduler.address, [next(names(1))], 6)
        time.sleep(1)
        over.set()
        watcher.join()
        found["longest wait for an answer meanwhile"] = max(waits)
        found["MB of journal afterwards"] = scheduler.journal.stat().st_size / 1e6
    finally:
        scheduler.stop()
        scheduler.journal.unlink()
        for what, value in found.items():
            print(f"{what:40} {value:,.2f}" if isinstance(value, float) else f"{what:40} {value}")
        print(json.dumps(found))


if __name__ == "__main__":
    main()
