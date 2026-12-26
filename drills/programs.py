"""Three programs only the drills need. Everything else they start is the real `feedlag` command.

`careless` is a worker that takes each message off the queue before the work is done. `hasty` is one
that calls an update done, and writes the copy of its record a few seconds later. They are the
control group: a drill that does not catch them would prove nothing about the real worker. `aws` is
a stand-in for AWS that keeps everything in memory.
"""

from __future__ import annotations

import signal
import sys
import threading
from collections.abc import Iterable, Sequence

from feedlag import programs
from feedlag.config import Services, Settings
from feedlag.core.record import Record
from feedlag.ports import Counts, Job, Queue, Raw, Update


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


class Hasty:
    """The same raw store, except that it says "kept" at once and writes the record later."""

    def __init__(self, raw: Raw, later: float) -> None:
        self._raw, self._later = raw, later

    def keep_page(self, updates: Sequence[Update]) -> None:
        self._raw.keep_page(updates)

    def keep_record(self, update: Update, record: Record) -> None:
        threading.Timer(self._later, self._raw.keep_record, (update, record)).start()

    def pages(self, since: float = 0.0) -> Iterable[list[Update]]:
        return self._raw.pages(since)

    def kept(self, package: str | None = None) -> Iterable[Record]:
        return self._raw.kept(package)


def bad_worker(kind: str) -> None:
    services, stop = Services(Settings.from_env()), list[bool]()
    signal.signal(signal.SIGTERM, lambda *_: stop.append(True))
    if kind == "careless":
        services.queue = Careless(services.queue)
    else:
        services.raw = Hasty(services.raw, later=5 / services.settings.speed)
    programs.run_worker(services, stop)


def stand_in_for_aws(port: int) -> None:
    from moto.server import ThreadedMotoServer

    ThreadedMotoServer(ip_address="127.0.0.1", port=port, verbose=False).start()
    signal.pause()


if __name__ == "__main__":
    if sys.argv[1] == "aws":
        stand_in_for_aws(int(sys.argv[2]))
    else:
        bad_worker(sys.argv[1])
