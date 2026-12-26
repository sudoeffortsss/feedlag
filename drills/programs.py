"""Two programs only the drills need. Everything else they start is the real `feedlag` command.

`careless` is a worker that takes each message off the queue before the work is done. It is the
control group: a drill that does not catch it losing updates would prove nothing about the real
worker. `aws` is a stand-in for AWS that keeps everything in memory.
"""

from __future__ import annotations

import signal
import sys
from collections.abc import Sequence

from feedlag import programs
from feedlag.config import Services, Settings
from feedlag.ports import Counts, Job, Queue, Update


class Careless:
    """The same queue, except that a message is gone the moment somebody takes it."""

    def __init__(self, queue: Queue) -> None:
        self._queue, self.hold = queue, queue.hold

    def put(self, updates: Sequence[Update], wait: float) -> None:
        self._queue.put(updates, wait)

    def take(self, most: int) -> list[Job]:
        jobs = self._queue.take(most)
        for job in jobs:
            self._queue.done(job)
        return jobs

    def done(self, job: Job) -> None: ...

    def later(self, job: Job, wait: float) -> None:
        self.put([job.update], wait)

    def counts(self) -> Counts:
        return self._queue.counts()


def careless() -> None:
    services, stop = Services(Settings.from_env()), list[bool]()
    signal.signal(signal.SIGTERM, lambda *_: stop.append(True))
    services.queue = Careless(services.queue)
    programs.run_worker(services, stop)


def stand_in_for_aws(port: int) -> None:
    from moto.server import ThreadedMotoServer

    ThreadedMotoServer(ip_address="127.0.0.1", port=port, verbose=False).start()
    signal.pause()


if __name__ == "__main__":
    if sys.argv[1] == "aws":
        stand_in_for_aws(int(sys.argv[2]))
    else:
        careless()
