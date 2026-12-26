"""The measuring job: the same work in the same container, wherever it runs.

It replays recorded npm traffic through the whole pipeline, again and again for a minute. All of it
happens in memory and the clock jumps, so no network and no waiting is in it. What is left is how
fast this machine reads documents, compares them and writes records.

It reports in lines of JSON, because its log is the one thing that every cloud hands back:

    {"feedlag": "up", ...}      Python runs
    {"feedlag": "ready", ...}   everything is loaded, a worker could start now
    {"feedlag": "done", ...}    how fast it was, and what came out

    python -m compare.job --seconds 60
"""

import json
import os
import time

RUN = os.urandom(4).hex()  # one log can hold several runs


def report(what: str, **more: object) -> None:
    print(json.dumps({"feedlag": what, "run": RUN, "at": time.time(), **more}), flush=True)


if __name__ == "__main__":
    report("up")  # before anything large is loaded

# ruff: noqa: E402
import argparse
import hashlib
import platform
import resource
import signal
import sys
from pathlib import Path

from release import replay

TAPES = Path(replay.__file__).parent / "tapes"


def work(tape: Path, seconds: float) -> dict[str, object]:
    began = time.perf_counter()
    rounds: list[float] = []
    records = b""
    while not rounds or time.perf_counter() - began < seconds:
        start = time.perf_counter()
        after = b"\n".join(replay.records_after(tape).values())
        rounds.append(time.perf_counter() - start)
        if records and after != records:
            raise RuntimeError("two rounds ended differently")
        records = after
    updates = int(json.loads(records.splitlines()[0])["updates"])
    return {
        "updates": updates * len(rounds),
        "per_second": round(updates * len(rounds) / sum(rounds), 1),
        "slowest_round": round(updates / max(rounds), 1),
        "fastest_round": round(updates / min(rounds), 1),
        # Two places can only be compared if both of these are the same.
        "tape": hashlib.sha256(tape.read_bytes()).hexdigest()[:16],
        "records": hashlib.sha256(records).hexdigest()[:16],
    }


def machine() -> dict[str, object]:
    most = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return {
        "processor": processor(),
        "python": platform.python_version(),
        "memory_mb": round(most / (1 << 20 if sys.platform == "darwin" else 1 << 10)),
    }


def processor() -> str:
    try:
        lines = Path("/proc/cpuinfo").read_text().splitlines()
    except FileNotFoundError:
        return platform.machine()
    names = [line.split(":", 1)[1].strip() for line in lines if line.startswith("model name")]
    return names[0] if names else platform.machine()


def main() -> None:
    cli = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    cli.add_argument("--seconds", type=float, default=60.0)
    cli.add_argument("--tape", type=Path, help="recorded traffic, by default the largest we have")
    cli.add_argument(
        "--stay",
        action="store_true",
        help="wait for a stop signal at the end: both clouds start again what ends",
    )
    given = cli.parse_args()
    tape = given.tape or max(TAPES.glob("*.gz"), key=lambda path: path.stat().st_size)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

    report("ready")
    report("done", **work(tape, given.seconds), **machine())
    if given.stay:
        signal.pause()


if __name__ == "__main__":
    main()
