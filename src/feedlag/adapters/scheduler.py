"""The queue on our own scheduler (see `scheduler/README.md`), in place of SQS.

SQS has to be asked for work over and over. Here every worker keeps one connection open, and a job
comes down it the moment it is due. The connection also carries the sign of life: a worker that is
silent for ten seconds loses its jobs to somebody else.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections import deque
from collections.abc import Iterator, Sequence
from dataclasses import asdict
from queue import Empty, SimpleQueue

import grpc

from ..ports import Counts, Job, NotQueued, Npm, Page, Reply, Update
from . import scheduler_pb2 as api

log = logging.getLogger("feedlag.scheduler")

AT_ONCE = 1_000  # updates in one call
AGAIN_AFTER = 0.2  # seconds between two attempts to connect
BREAK = 60.0  # when npm says "slow down" but not for how long


class SchedulerQueue:
    """`take` waits up to `listen` seconds for work.

    When the scheduler is away, the other calls wait up to `patience` seconds for it to come back,
    and then fail the way a network call fails.
    """

    def __init__(
        self, address: str, *, name: str = "worker", listen: float = 10.0, patience: float = 30.0
    ) -> None:
        self.address, self.name, self.listen, self.patience = address, name, listen, patience
        backoff = [(f"grpc.{which}_reconnect_backoff_ms", 1_000) for which in ("min", "max")]
        self._channel = grpc.insecure_channel(address, backoff)
        service = "/feedlag.scheduler.v1.Scheduler/"
        self._submit = self._channel.unary_unary(
            service + "Submit", api.SubmitRequest.SerializeToString, api.SubmitReply.FromString
        )
        self._look = self._channel.unary_unary(
            service + "Look", api.LookRequest.SerializeToString, api.LookReply.FromString
        )
        self._work = self._channel.stream_stream(
            service + "Work", api.FromWorker.SerializeToString, api.ToWorker.FromString
        )

        # How often a job was no longer ours when we wanted to give it back. It went to somebody
        # else, or the scheduler died after writing down that it is done and before telling us.
        self.no_longer_ours = 0
        self._news = threading.Condition()  # guards everything below
        self._line: SimpleQueue[api.FromWorker | None] | None = None  # None: not connected
        self._call: grpc.Call | None = None
        self._silence = 10.0  # seconds. The scheduler tells us the real number
        self._beats = 0  # since we last heard anything back
        self._inbox: deque[Job] = deque()  # handed to us, not yet taken by a thread
        self._mine: set[int] = set()  # every ticket we have, in the inbox or being worked on
        self._unanswered: dict[int, api.FromWorker] = {}  # said, but not confirmed
        self._hands = 0  # free hands waiting in take()
        self._asked = 0  # jobs we asked for that have not come yet
        self._break_until = 0.0
        self._keeper: threading.Thread | None = None
        self._cut_off = False
        self._closing = False

    # The queue, as the pipeline knows it

    @property
    def hold(self) -> float:
        """The least time a job stays ours if we die right after taking it.

        Our last sign of life can be a third of the allowed silence old by then.
        """
        return self._silence / 2

    def put(self, updates: Sequence[Update], wait: float) -> None:
        left, until = list(updates), time.monotonic() + self.patience
        while left:
            some = [api.Update(**asdict(update)) for update in left[:AT_ONCE]]
            try:
                self._submit(
                    api.SubmitRequest(updates=some, wait_ms=_ms(wait)),
                    timeout=max(0.0, until - time.monotonic()),
                    wait_for_ready=True,
                )
            except grpc.RpcError as error:
                if error.code() is not grpc.StatusCode.UNAVAILABLE:
                    raise NotQueued(left) from error
                # It went away during the call. Handing in an update twice makes one job.
                time.sleep(AGAIN_AFTER)
            else:
                del left[:AT_ONCE]

    def take(self, most: int) -> list[Job]:
        with self._news:
            if self._keeper is None:
                self._keeper = threading.Thread(target=self._stay_connected, daemon=True)
                self._keeper.start()
            self._hands += most
            self._ask()
            self._news.wait_for(lambda: self._inbox, self.listen)
            self._hands -= most
            return [self._inbox.popleft() for _ in range(min(most, len(self._inbox)))]

    def done(self, job: Job) -> None:
        ticket = int(job.receipt)
        self._give_back(ticket, api.FromWorker(done=api.Done(ticket=ticket)))

    def later(self, job: Job, wait: float) -> None:
        ticket = int(job.receipt)
        self._give_back(ticket, api.FromWorker(later=api.Later(ticket=ticket, wait_ms=_ms(wait))))

    def counts(self) -> Counts:
        """Exact, which SQS does not promise."""
        seen = self.look()
        return Counts(
            ready=seen.ready, held=seen.waiting + sum(len(w.holding) for w in seen.workers)
        )

    # What only this queue can do

    def look(self) -> api.LookReply:
        """Everything that is going on: who has which job, and since when."""
        try:
            seen: api.LookReply = self._look(
                api.LookRequest(), timeout=self.patience, wait_for_ready=True
            )
        except grpc.RpcError as error:
            raise ConnectionError(f"the scheduler did not answer: {error.code().name}") from error
        return seen

    def slow_down(self, seconds: float) -> None:
        """npm wants a break. Nobody gets a job until it is over, and everybody hears about it."""
        with self._news:
            self._break_until = max(self._break_until, time.monotonic() + seconds)
            if self._line:
                self._line.put(api.FromWorker(slow_down=api.SlowDown(wait_ms=_ms(seconds))))

    def break_left(self) -> float:
        """Seconds until npm may be asked again. 0 if it may be asked now."""
        return max(0.0, self._break_until - time.monotonic())

    def close(self) -> None:
        self._closing = True
        self._channel.close()

    # The connection

    def _give_back(self, ticket: int, message: api.FromWorker) -> None:
        """Returns once the scheduler has confirmed it, or has said that the job went to someone
        else. Then there is nothing left for us to do about it.
        """
        with self._news:
            if ticket not in self._mine:
                return
            self._unanswered[ticket] = message
            if self._line:
                self._line.put(message)
            if not self._news.wait_for(lambda: ticket not in self._mine, self.patience):
                raise TimeoutError("the scheduler did not answer")

    def _ask(self) -> None:
        more = self._hands - len(self._inbox) - self._asked
        if self._line and more > 0:
            self._line.put(api.FromWorker(want=api.Want(more=more)))
            self._asked += more

    def _stay_connected(self) -> None:
        while not self._closing:
            line: SimpleQueue[api.FromWorker | None] = SimpleQueue()
            with self._news:
                self._beats = 0
                line.put(api.FromWorker(hello=api.Hello(name=self.name, holding=self._mine)))
            why = "it hung up"
            try:
                self._call = self._work(self._speak(line))
                for message in self._call:
                    self._listen_to(message, line)
            except grpc.RpcError as error:
                why = error.code().name
            except ValueError:  # the channel was closed
                return
            with self._news:
                self._line = None
            line.put(None)
            if not self._cut_off and not self._closing:
                self._cut_off = True  # say it once, not five times a second
                log.warning("no connection to the scheduler at %s: %s", self.address, why)
            time.sleep(AGAIN_AFTER)

    def _speak(self, line: SimpleQueue[api.FromWorker | None]) -> Iterator[api.FromWorker]:
        """Everything we say on one connection. gRPC runs this on a thread of its own.

        With nothing to say for a while it says "still here", so this is the heartbeat as well.
        """
        while True:
            try:
                message = line.get(timeout=self._silence * 0.3)
            except Empty:
                message = api.FromWorker(beat=api.Beat())
                self._beats += 1
                if self._beats > 4 and self._call is not None:
                    self._call.cancel()  # it answers every beat, so it is gone or cut off
                    return
            if message is None:
                return
            yield message

    def _listen_to(self, message: api.ToWorker, line: SimpleQueue[api.FromWorker | None]) -> None:
        with self._news:
            self._beats = 0
            match message.WhichOneof("say"):
                case "welcome":
                    self._silence = message.welcome.silence_ms / 1000
                    for ticket in message.welcome.lost:
                        self._let_go(ticket, accepted=False)
                    self._line, self._asked = line, 0
                    for said in self._unanswered.values():
                        line.put(said)
                    if left := self.break_left():
                        line.put(api.FromWorker(slow_down=api.SlowDown(wait_ms=_ms(left))))
                    self._ask()
                    if self._cut_off:
                        self._cut_off = False
                        log.info("connected to the scheduler again")
                case "jobs":
                    for job in message.jobs.jobs:
                        u = job.update
                        update = Update(u.package, u.rev, u.seq, u.deleted, u.seen_at)
                        self._inbox.append(Job(update, str(job.ticket)))
                        self._mine.add(job.ticket)
                    self._asked -= len(message.jobs.jobs)
                case "answer":
                    self._let_go(message.answer.ticket, accepted=message.answer.accepted)
                case "slow_down":  # the scheduler knows the longest one, and cuts absurd ones short
                    self._break_until = time.monotonic() + message.slow_down.wait_ms / 1000
            self._news.notify_all()

    def _let_go(self, ticket: int, *, accepted: bool) -> None:
        if not accepted:
            log.info("ticket %s is no longer ours", ticket)
            self.no_longer_ours += ticket in self._unanswered
        self._mine.discard(ticket)
        self._unanswered.pop(ticket, None)
        self._inbox = deque(job for job in self._inbox if job.receipt != str(ticket))


class PoliteNpm:
    """npm, for workers that share a `SchedulerQueue`: when it tells one of them to slow down, all
    of them stop. Until the break is over we know what npm would say, so we do not ask.
    """

    def __init__(self, npm: Npm, queue: SchedulerQueue) -> None:
        self.npm, self.queue = npm, queue

    def head(self) -> int:
        return self.npm.head()

    def page(self, since: int, most: int) -> Page:
        return self.npm.page(since, most)

    def document(self, package: str) -> Reply:
        if left := self.queue.break_left():
            return Reply(429, retry_after=f"{left:.3f}")
        reply = self.npm.document(package)
        if reply.status == 429:
            try:
                wanted = float(reply.retry_after or BREAK)
            except ValueError:  # it can also be a date, which is rare
                wanted = BREAK
            self.queue.slow_down(wanted)
        return reply


def _ms(seconds: float) -> int:
    return math.ceil(seconds * 1000)
