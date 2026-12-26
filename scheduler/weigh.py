"""All of npm in the table, once in C++ and once in plain Python: memory, a start, and one job.

    python -m scheduler.weigh 4773892 /some/folder/with/two/gigabytes

Both are filled once. Then they take turns, because this computer has other things to do as well:
C++, Python, C++, Python, and so on. What counts is the middle value and how far the others are from
it. Where the two ranges touch, the answer is that we cannot tell.
"""

from __future__ import annotations

import argparse
import os
import random
import shutil
import statistics
import string
import subprocess
import sys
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

from .processes import PROGRAM, Scheduler

SERVICE = "/feedlag.scheduler.v1.Scheduler/"
HOUR = 3_600_000
PASSING = 100_000  # jobs that go all the way through, in each round
LEAST_FREE = 12e9  # bytes of disk. Below that we stop


def names(many: int) -> Iterator[str]:
    """As long as real ones: 487 names seen in the feed had 19 letters on average, 49 at most."""
    rng = random.Random(1)
    filler = "".join(rng.choices(string.ascii_lowercase, k=1_000))
    for n in range(many):
        length = min(49, max(7, round(rng.gauss(19, 8))))
        start = rng.randrange(900)
        yield f"{n:x}-{filler[start : start + 49]}"[:length].ljust(7, "x")


def memory(pid: int) -> float:
    """In MB, counting what the system has squeezed or moved out to the disk as well."""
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
        if shutil.disk_usage("/").free < LEAST_FREE:
            raise SystemExit("the disk is getting full, stopping here")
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


def one_round(scheduler: Scheduler) -> dict[str, float]:
    """Start it, run some jobs through, kill it, and leave the journal as it was."""
    size, started = scheduler.journal.stat().st_size, time.monotonic()
    scheduler.start()
    found = {"seconds for a start": time.monotonic() - started}
    pid = scheduler.process.pid
    found["MB of memory"] = memory(pid)
    used, started = cpu_seconds(pid), time.monotonic()
    hand_in(scheduler.address, (f"passing-{n}" for n in range(PASSING)), 0)
    run_through(scheduler.address, PASSING)
    found["jobs a second, one worker"] = PASSING / (time.monotonic() - started)
    found["microseconds of processor a job"] = (cpu_seconds(pid) - used) / PASSING * 1e6
    scheduler.kill()
    os.truncate(scheduler.journal, size)
    return found


def pause_while_rewriting(scheduler: Scheduler, many: int) -> list[float]:
    """The longest wait for an answer, before and while the whole journal is written anew."""
    known = Update(next(names(1)), 7, 119_000_000, False, 1.8e9)
    queue, over, waits = SchedulerQueue(scheduler.address), threading.Event(), list[float]()

    def ask_all_the_time() -> None:
        while not over.is_set():
            started = time.monotonic()
            queue.put([known], 25 * 3_600)  # it is there already, so this changes nothing
            waits.append(time.monotonic() - started)

    asking = threading.Thread(target=ask_all_the_time)
    asking.start()
    # An earlier time for each of them. That is one more change for each, and with one more after
    # that the journal is more than twice as long as it has to be.
    hand_in(scheduler.address, names(many), 12)
    before, size = max(waits), scheduler.journal.stat().st_size
    hand_in(scheduler.address, [known.package], 6)
    time.sleep(1)
    over.set()
    asking.join()
    assert scheduler.journal.stat().st_size < size, "it was not written anew"
    return [before, max(waits)]


def main() -> None:
    flags = argparse.ArgumentParser()
    flags.add_argument("many", type=int)
    flags.add_argument("folder", type=Path, help="where the journals go")
    flags.add_argument("--rounds", type=int, default=5)
    given = flags.parse_args()
    home = Path(tempfile.mkdtemp(prefix="weigh-", dir=given.folder))
    both = {"C++": PROGRAM, "Python": [sys.executable, "-m", "scheduler.plain"]}
    schedulers, rounds = dict[str, Scheduler](), dict[str, list[dict[str, float]]]()
    try:
        for name, program in both.items():
            (home / name).mkdir()
            schedulers[name] = one = Scheduler(home / name, program)
            started = time.monotonic()
            hand_in(one.address, names(given.many), 24)
            took, size = time.monotonic() - started, one.journal.stat().st_size / 1e6
            print(
                f"{name}: {given.many} jobs handed in after {took:.0f} s, {size:.0f} MB of journal"
            )
            one.kill()
            rounds[name] = []
        for n in range(given.rounds):
            for name, one in schedulers.items():
                rounds[name].append(one_round(one))
                print(
                    n + 1, name, {k: round(v, 2) for k, v in rounds[name][-1].items()}, flush=True
                )
        schedulers["Python"].journal.unlink()
        schedulers["C++"].flags = ["--slack=0"]  # writes it anew as soon as half of it is history
        schedulers["C++"].start()
        before, longest = pause_while_rewriting(schedulers["C++"], given.many)
    finally:
        for one in schedulers.values():
            one.stop()
            one.journal.unlink(missing_ok=True)
    print(f"\n{'middle value (lowest to highest)':34} {'C++':>28} {'Python':>28}")
    for what in rounds["C++"][0]:
        a, b = (sorted(one[what] for one in rounds[name]) for name in both)
        cells = [f"{statistics.median(v):,.2f} ({v[0]:,.2f} to {v[-1]:,.2f})" for v in (a, b)]
        apart = a[-1] < b[0] or b[-1] < a[0]
        print(f"{what:34} {cells[0]:>28} {cells[1]:>28}{'' if apart else '  cannot tell'}")
    print(f"C++, longest wait for an answer: {before:.2f} s while all of them were changed,")
    print(f"  {longest:.2f} s when the journal was written anew after that")


if __name__ == "__main__":
    main()
