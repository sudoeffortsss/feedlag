"""The same scheduler once more, written the plain way in Python. Only here to compare with.

It speaks the same protocol, follows the same rules and passes the same tests, so both can be
measured in the same way. This runs the tests on it:

    SCHEDULER="python -m scheduler.plain" python -m pytest scheduler/tests
"""

from __future__ import annotations

import argparse
import fcntl
import heapq
import json
import os
import time
import zlib
from collections import deque
from collections.abc import Callable, Iterator
from concurrent import futures
from dataclasses import dataclass, field
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Event, Thread
from typing import Any

import grpc

from feedlag.adapters import scheduler_pb2 as api

LONGEST_PAUSE, CATCH_UP = 900_000, 100

type Outbox = SimpleQueue[api.ToWorker | None]


@dataclass(slots=True)
class Job:
    package: str
    rev: int
    seq: int
    deleted: bool
    seen_at: float
    due: int
    ticket: int = 0
    again: bool = False


@dataclass
class Worker:
    name: str
    heard: int
    outbox: Outbox = field(default_factory=SimpleQueue)
    connected: bool = True


class Plain:
    def __init__(self, path: Path, silence: int, hold: int, gap: int, slack: int) -> None:
        self.path, self.silence, self.hold, self.gap, self.slack = path, silence, hold, gap, slack
        self.jobs: dict[tuple[str, int], Job] = {}
        self.waiting: list[tuple[int, int, Job]] = []  # a heap. Some entries are outdated
        self.pushed = 0
        self.held: dict[int, tuple[Job, int, int]] = {}  # ticket: job, worker, since
        self.workers: dict[int, Worker] = {}
        self.asking: deque[int] = deque()
        self.paused_until = self.free_at = self.last_worker = self.lines = self.cut_off = 0
        self.changes: list[list[Any]] = []
        self.mailbox: SimpleQueue[Callable[[int], Callable[[], None] | None]] = SimpleQueue()

        last = self._read_back()
        self.started, self.monotonic = max(time.time_ns() // 1_000_000, last + 1), time.monotonic()
        self.last_ticket, self.last_tick = self.started << 22, self.started
        for job in self.jobs.values():
            if job.ticket:
                self.held[job.ticket] = (job, 0, self.started)
            else:
                self._wait(job)
        if self.held:
            self.workers[0] = Worker("from before", self.started)

    def now(self) -> int:
        return self.started + int((time.monotonic() - self.monotonic) * 1000)

    # The journal: a checksum and one list per line

    def _read_back(self) -> int:
        good, last, bad = 0, 0, False
        self.path.touch()
        with self.path.open("rb") as file:
            for line in file:
                if not line.endswith(b"\n") or line[:8] != b"%08x" % zlib.crc32(line[9:-1]):
                    bad = True
                elif bad:
                    raise SystemExit(f"{self.path} is damaged at byte {good}")
                else:
                    last, *change = json.loads(line[9:])
                    self._apply(*change)
                    good, self.lines = good + len(line), self.lines + 1
        self.cut_off = self.path.stat().st_size - good
        os.truncate(self.path, good)
        self.file = self.path.open("ab")
        return last

    def _write(self, changes: list[list[Any]], now: int) -> None:
        for change in changes:
            line = json.dumps([now, *change]).encode()
            self.file.write(b"%08x %b\n" % (zlib.crc32(line), line))
        self.file.flush()
        if hasattr(fcntl, "F_FULLFSYNC"):
            fcntl.fcntl(self.file, fcntl.F_FULLFSYNC)
        else:
            os.fsync(self.file)
        self.lines += len(changes)

    def _start_over(self, now: int) -> None:
        fresh = self.path.with_suffix(".new")
        self.file, self.lines = fresh.open("wb"), 0
        self._write([["pause", "", 0, self.paused_until], *map(_put, self.jobs.values())], now)
        fresh.rename(self.path)

    # The rules

    def _change(self, *change: Any) -> None:
        self.changes.append(list(change))
        self._apply(*change)

    def _apply(self, kind: str, package: str, rev: int, *more: Any) -> None:
        match kind:
            case "put":
                self.jobs[package, rev] = Job(package, rev, *more)
            case "wait":
                job = self.jobs[package, rev]
                job.due, job.ticket, job.again = more[0], 0, False
            case "out":
                self.jobs[package, rev].ticket = more[0]
            case "again":
                job = self.jobs[package, rev]
                job.due, job.again = more[0], True
            case "done":
                del self.jobs[package, rev]
            case "pause":
                self.paused_until = more[0]

    def _wait(self, job: Job) -> None:
        self.pushed += 1
        heapq.heappush(self.waiting, (job.due, self.pushed, job))

    def put(self, u: api.Update, wait: int, now: int) -> bool:
        due, job = now + max(0, wait), self.jobs.get((u.package, u.rev))
        if job is None:
            self._change("put", u.package, u.rev, u.seq, u.deleted, u.seen_at, due)
            self._wait(self.jobs[u.package, u.rev])
            return True
        if not job.ticket and due < job.due:
            self._change("wait", u.package, u.rev, due)
            self._wait(job)
        elif job.ticket and (not job.again or due < job.due):
            self._change("again", u.package, u.rev, due)
        return False

    def give_back(self, ticket: int, wait: int | None, now: int) -> bool:
        if ticket not in self.held:
            return False
        job, _, _ = self.held.pop(ticket)
        dues = [now + max(0, wait)] if wait is not None else []
        dues += [max(now, job.due)] if job.again else []
        if dues:
            self._change("wait", job.package, job.rev, min(dues))
            self._wait(job)
        else:
            self._change("done", job.package, job.rev)
        return True

    def tick(self, now: int) -> dict[int, api.ToWorker]:
        if (asleep := now - self.last_tick) > self.silence / 4:
            for worker in self.workers.values():
                worker.heard = min(now, worker.heard + asleep)
            self.held = {t: (j, w, min(now, s + asleep)) for t, (j, w, s) in self.held.items()}
        self.last_tick = now
        for n in [n for n, w in self.workers.items() if now - w.heard >= self.silence]:
            self.workers.pop(n).outbox.put(None)
            self.asking = deque(a for a in self.asking if a != n)
        for ticket, (_, n, since) in list(self.held.items()):
            if n not in self.workers or now - since >= self.hold:
                self.held[ticket][0].again = False
                self.give_back(ticket, 0, now)

        letters: dict[int, api.ToWorker] = {}
        while self.asking and self.waiting and self.waiting[0][0] <= now:
            due, _, job = self.waiting[0]
            if job.ticket or job.due != due or self.jobs.get((job.package, job.rev)) is not job:
                heapq.heappop(self.waiting)  # outdated
                continue
            if now < self.paused_until or now < self.free_at:
                break
            heapq.heappop(self.waiting)
            n, self.last_ticket = self.asking.popleft(), self.last_ticket + 1
            self._change("out", job.package, job.rev, self.last_ticket)
            self.held[self.last_ticket] = (job, n, now)
            self.free_at = max(self.free_at, now - CATCH_UP) + self.gap
            out = letters.setdefault(n, api.ToWorker()).jobs.jobs.add(ticket=self.last_ticket)
            u = out.update
            u.package, u.rev, u.seq, u.deleted = job.package, job.rev, job.seq, job.deleted
            u.seen_at = job.seen_at
        return letters

    def next(self) -> int:
        soonest = [self.last_tick + self.silence // 8]
        if self.asking and self.waiting:
            soonest.append(max(self.waiting[0][0], self.paused_until, self.free_at))
        return min(soonest)

    def run(self) -> None:
        while True:
            tasks = []
            try:
                tasks.append(self.mailbox.get(timeout=max(0, self.next() - self.now()) / 1000))
                while True:
                    tasks.append(self.mailbox.get_nowait())
            except Empty:
                pass
            now = self.now()
            answers = [task(now) for task in tasks]
            letters = self.tick(now)
            if self.changes:
                self._write(self.changes, now)
                self.changes = []
            for answer in answers:
                if answer:
                    answer()
            for n, letter in letters.items():
                self.workers[n].outbox.put(letter)
            if self.lines > 2 * len(self.jobs) + self.slack:
                self._start_over(now)

    # gRPC

    def _ask(self, task: Callable[[int], Any]) -> Any:
        """Have the loop do it, and come back when that is on disk."""
        result, done = [], Event()

        def on_the_loop(now: int) -> Callable[[], None]:
            result.append(task(now))
            return done.set

        self.mailbox.put(on_the_loop)
        done.wait()
        return result[0]

    def submit(self, request: api.SubmitRequest, _: Any) -> api.SubmitReply:
        added = self._ask(
            lambda now: sum(self.put(u, request.wait_ms, now) for u in request.updates)
        )
        return api.SubmitReply(added=added)

    def look(self, _: api.LookRequest, __: Any) -> api.LookReply:
        def seen(now: int) -> api.LookReply:
            free = [job.due for job in self.jobs.values() if not job.ticket]
            ready = sum(due <= now for due in free)
            reply = api.LookReply(ready=ready, waiting=len(free) - ready)
            reply.paused_ms = max(0, self.paused_until - now)
            rows = {
                n: reply.workers.add(name=w.name, quiet_ms=now - w.heard)
                for n, w in sorted(self.workers.items())
            }
            for ticket, (job, n, since) in self.held.items():
                rows[n].holding.add(
                    ticket=ticket, package=job.package, rev=job.rev, held_ms=now - since
                )
            return reply

        answer: api.LookReply = self._ask(seen)
        return answer

    def work(self, said: Iterator[api.FromWorker], context: Any) -> Iterator[api.ToWorker]:
        outbox: Outbox = SimpleQueue()
        Thread(target=self._listen, args=(said, outbox), daemon=True).start()
        while (message := outbox.get()) is not None:
            yield message
        context.cancel()

    def _listen(self, said: Iterator[api.FromWorker], outbox: Outbox) -> None:
        me = [0]
        try:
            for message in said:
                self.mailbox.put(lambda now, m=message: self._hear(m, me, outbox, now))  # type: ignore[misc]
        except grpc.RpcError:
            pass

        def hang_up(_: int) -> None:
            if worker := self.workers.get(me[0]):
                worker.connected = False
            self.asking = deque(a for a in self.asking if a != me[0])

        self.mailbox.put(hang_up)
        outbox.put(None)

    def _hear(
        self, m: api.FromWorker, me: list[int], outbox: Outbox, now: int
    ) -> Callable[[], None] | None:
        kind, worker = m.WhichOneof("say"), self.workers.get(me[0])
        if kind == "hello":
            self.last_worker += 1
            me[0], lost = self.last_worker, []
            self.workers[me[0]] = Worker(m.hello.name, now, outbox)
            for ticket in m.hello.holding:
                if ticket in self.held:
                    job, _, since = self.held[ticket]
                    self.held[ticket] = (job, me[0], since)
                else:
                    lost.append(ticket)
            welcome = api.ToWorker(welcome=api.Welcome(silence_ms=self.silence, lost=lost))
            pause = [(outbox, _slow_down(self.paused_until - now))]
            return _send((outbox, welcome), *(pause if self.paused_until > now else []))
        if worker is None:
            return None
        worker.heard = now
        match kind:
            case "want":
                self.asking.extend([me[0]] * m.want.more)
                return None
            case "done" | "later":
                ticket = m.done.ticket if kind == "done" else m.later.ticket
                wait = None if kind == "done" else m.later.wait_ms
                accepted = self.give_back(ticket, wait, now)
                answer = api.ToWorker(answer=api.Answer(ticket=ticket, accepted=accepted))
                return _send((outbox, answer))
            case "slow_down":
                until = now + min(m.slow_down.wait_ms, LONGEST_PAUSE)
                if until > self.paused_until:
                    self._change("pause", "", 0, until)
                message = _slow_down(self.paused_until - now)
                return _send(*((w.outbox, message) for w in self.workers.values()))
        return _send((outbox, api.ToWorker(beat=api.Beat())))


def _send(*letters: tuple[Outbox, api.ToWorker]) -> Callable[[], None]:
    def send() -> None:
        for outbox, message in letters:
            outbox.put(message)

    return send


def _put(job: Job) -> list[Any]:
    j = job
    return ["put", j.package, j.rev, j.seq, j.deleted, j.seen_at, j.due, j.ticket, j.again]


def _slow_down(wait: int) -> api.ToWorker:
    return api.ToWorker(slow_down=api.SlowDown(wait_ms=wait))


def main() -> None:
    flags = argparse.ArgumentParser()
    flags.add_argument("--listen", default="127.0.0.1:50051")
    flags.add_argument("--journal", type=Path, default=Path("scheduler.journal"))
    flags.add_argument("--per_second", type=float, default=0)
    flags.add_argument("--silence_ms", type=int, default=10_000)
    flags.add_argument("--hold_ms", type=int, default=180_000)
    flags.add_argument("--slack", type=int, default=1_000_000)
    given = flags.parse_args()
    started = time.monotonic()
    gap = -int(-1000 // given.per_second) if given.per_second else 0
    plain = Plain(given.journal, given.silence_ms, given.hold_ms, gap, given.slack)
    server = grpc.server(futures.ThreadPoolExecutor(64))
    calls: dict[str, grpc.RpcMethodHandler[Any, Any]] = {
        "Submit": grpc.unary_unary_rpc_method_handler(
            plain.submit, api.SubmitRequest.FromString, api.SubmitReply.SerializeToString
        ),
        "Look": grpc.unary_unary_rpc_method_handler(
            plain.look, api.LookRequest.FromString, api.LookReply.SerializeToString
        ),
        "Work": grpc.stream_stream_rpc_method_handler(
            plain.work, api.FromWorker.FromString, api.ToWorker.SerializeToString
        ),
    }
    service = grpc.method_handlers_generic_handler("feedlag.scheduler.v1.Scheduler", calls)
    server.add_generic_rpc_handlers((service,))
    port = server.add_insecure_port(given.listen)
    server.start()
    took = round((time.monotonic() - started) * 1000)
    said = f"{len(plain.jobs)} jobs from {plain.lines} changes in {took} ms"
    print(f"port {port}, {said}, {plain.cut_off} bytes cut off", flush=True)
    plain.run()


if __name__ == "__main__":
    main()
