"""The smallest worker there is: takes a job, spends a moment on it, says it is done.

It writes down what it does, one line each, in a file that all workers share.
"""

from __future__ import annotations

import json
import sys
import time

from feedlag.adapters.scheduler import SchedulerQueue


def main() -> None:
    address, name, path, seconds = sys.argv[1:]
    queue = SchedulerQueue(address, name=name, listen=1.0)
    with open(path, "a", buffering=1, encoding="utf-8") as log:
        while True:
            for job in queue.take(1):
                for did in ("took", "finished"):
                    line = {"at": time.time(), "who": name, "did": did, "ticket": job.receipt}
                    log.write(json.dumps({**line, "package": job.update.package}) + "\n")
                    if did == "took":
                        time.sleep(float(seconds))
                queue.done(job)


if __name__ == "__main__":
    main()
