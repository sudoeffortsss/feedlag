"""Watch it work: one scheduler, three workers, and one of them is killed in the middle of a job.

PYTHONPATH=src:. python -m scheduler.demo
"""

from __future__ import annotations

import json
import tempfile
import time
from pathlib import Path

from feedlag.adapters.scheduler import SchedulerQueue
from feedlag.ports import Update

from .processes import Scheduler, worker

PACKAGES = ["left-pad", "react", "lodash", "express", "chalk", "vue"]


def main() -> None:
    home = Path(tempfile.mkdtemp(prefix="scheduler-demo-"))
    log, started, told = home / "log", time.time(), 0
    log.touch()

    def say(what: str, at: float | None = None) -> None:
        print(f"{(at or time.time()) - started:5.1f} s  {what}", flush=True)

    scheduler = Scheduler(home)
    workers = {name: worker(scheduler.address, name, log, 1.0) for name in ("ann", "bob", "cat")}
    queue = SchedulerQueue(scheduler.address)
    queue.put([Update(p, 1, n, False, started) for n, p in enumerate(PACKAGES)], 2.0)
    say(f"handed in {len(PACKAGES)} updates, to be looked at in 2 seconds")
    try:
        while True:
            for line in log.read_text().splitlines()[told:]:
                did = json.loads(line)
                say(f"{did['who']} {did['did']} {did['package']}", did["at"])
                told += 1
                if "bob" in workers and did["who"] == "bob" and did["did"] == "took":
                    workers.pop("bob").kill()
                    say("kill -9 bob, in the middle of it")
                    for seen in queue.look().workers:
                        has = ", ".join(held.package for held in seen.holding) or "nothing"
                        say(f"  {seen.name} has {has}, last heard {seen.quiet_ms / 1000:.1f} s ago")
            left = queue.counts()
            if not left.ready + left.held:
                say("nothing left to do")
                return
            time.sleep(0.05)
    finally:
        for one in [*workers.values(), scheduler]:
            one.stop()


if __name__ == "__main__":
    main()
