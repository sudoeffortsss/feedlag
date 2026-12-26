"""Run the poller and the workers in one process on a clock that jumps to the next event.

Nothing here is a simplified copy: it is the same poller and the same worker, with memory in place
of the network services. Used by the release check and by the tests.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .adapters.memory import JumpClock, MemoryLedger, MemoryQueue, MemoryRaw, MemoryRecords
from .core.people import People
from .poller import Poller
from .ports import Npm
from .worker import Worker


@dataclass
class OneBox:
    npm: Npm
    clock: JumpClock
    people: People
    ledger: MemoryLedger = field(default_factory=MemoryLedger)
    records: MemoryRecords = field(default_factory=MemoryRecords)
    raw: MemoryRaw = field(default_factory=MemoryRaw)

    def __post_init__(self) -> None:
        self.queue = MemoryQueue(self.clock)
        self.poller = Poller(self.npm, self.queue, self.ledger, self.raw, self.clock)
        self._next_page = self.clock.now()

    def worker(self, name: str = "worker-1") -> Worker:
        position = self.ledger.load_position()
        return Worker(
            self.npm,
            self.queue,
            self.ledger,
            self.records,
            self.raw,
            self.people,
            self.clock,
            watching_since=position.watching_since if position else self.clock.now(),
            name=name,
        )

    def run(self, until: float, *, finish: bool = True) -> None:
        """Keep reading the feed until `until`, then stop reading and finish what is queued.

        Without `finish` everything stops at that moment, in the middle of whatever is going on.
        """
        worker = None
        while finish or self.clock.now() < until:
            now = self.clock.now()
            if now < until and now >= self._next_page:
                self.poller.run_once()
                self._next_page = now + self.poller.every
            worker = worker or self.worker()  # after the first page: it asks since when we watch
            for job in self.queue.take(10):
                worker.handle(job)
            soon = [t for t in (self.queue.next_at(),) if t is not None]
            if now < until:
                soon.append(self._next_page)
            if not finish:
                soon.append(until)
            if not soon:
                return
            self.clock.time = max(now, min(soon))
