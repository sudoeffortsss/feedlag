"""The smallest worker there is: takes a job, asks npm, says it is done.

It writes down what it does, one line each, in a file that all workers share. Without the address of
an npm it only waits a moment instead of asking.
"""

from __future__ import annotations

import json
import logging
import sys
import time

from feedlag.adapters.npm import PublicNpm
from feedlag.adapters.scheduler import PoliteNpm, SchedulerQueue
from feedlag.ports import Reply


def main() -> None:
    logging.basicConfig(level=logging.ERROR)  # losing the scheduler is part of the plan here
    address, name, path, seconds, *npm_at = sys.argv[1:]
    queue = SchedulerQueue(address, name=name, listen=1.0)
    npm = PoliteNpm(PublicNpm(documents=npm_at[0], per_second=1_000), queue) if npm_at else None
    with open(path, "a", buffering=1, encoding="utf-8") as log:
        while True:
            for job in queue.take(1):
                line = {"who": name, "package": job.update.package, "ticket": job.receipt}

                def note(did: str, line: dict[str, str] = line) -> None:
                    log.write(json.dumps({"at": time.time(), "did": did, **line}) + "\n")

                note("took")
                time.sleep(float(seconds))
                reply = npm.document(job.update.package) if npm else Reply(200)
                if reply.status == 200:
                    before = queue.no_longer_ours
                    queue.done(job)
                    note("finished" if queue.no_longer_ours == before else "no longer had")
                else:
                    queue.later(job, float(reply.retry_after or 1))
                    note("put back")


if __name__ == "__main__":
    main()
