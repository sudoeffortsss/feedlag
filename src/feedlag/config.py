"""Settings from the environment, and the services built from them.

Every program starts here, so the same image runs on a laptop, in a test and in the cloud. Only
the environment differs. Where a cloud service is named, `disk:/some/folder` means that folder, and
the queue can also be `scheduler://host:port`, our own scheduler.
"""

from __future__ import annotations

import os
import socket
import time
from collections.abc import Sequence
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any

from .adapters.disk import DiskLedger, DiskQueue, DiskRaw
from .adapters.mongo import MongoRecords
from .adapters.npm import DOCUMENTS, FEED, PublicNpm
from .core.people import People
from .ports import Ledger, Npm, Queue, Raw

DISK, SCHEDULER = "disk:", "scheduler://"


class SystemClock:
    def __init__(self, stop: Sequence[bool] = ()) -> None:
        self._stop = stop

    def now(self) -> float:
        return time.time()

    def sleep(self, seconds: float) -> None:
        """Wakes up early if the program is told to stop."""
        until = time.monotonic() + seconds
        while not self._stop and (left := until - time.monotonic()) > 0:
            time.sleep(min(left, 0.25))


@dataclass(frozen=True)
class Settings:
    queue_url: str  # an SQS address, disk:/folder, or scheduler://host:port
    table: str  # a DynamoDB table, or disk:/folder
    bucket: str  # an S3 bucket, or disk:/folder
    mongo_uri: str
    people_key: str
    feed: str = FEED
    documents: str = DOCUMENTS
    per_second: float = 2.0  # requests to npm, all threads of one program together
    name: str = "worker"
    threads: int = 8
    speed: float = 1.0  # drills run the clock faster: every wait is divided by this
    hold: int = 180  # seconds until the queue gives an update to somebody else
    metrics_port: int = 0  # 0 means: do not serve them
    status_port: int = 8080
    status_host: str = "127.0.0.1"  # only this machine; in the cloud 0.0.0.0, which is everybody

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Settings:
        got = dict(os.environ if env is None else env)
        missing = [
            name
            for name in ("QUEUE_URL", "TABLE", "BUCKET", "MONGO_URI", "PEOPLE_KEY")
            if not got.get(f"FEEDLAG_{name}")
        ]
        if missing:
            raise SystemExit("not set: " + ", ".join(f"FEEDLAG_{name}" for name in missing))
        return cls(
            queue_url=got["FEEDLAG_QUEUE_URL"],
            table=got["FEEDLAG_TABLE"],
            bucket=got["FEEDLAG_BUCKET"],
            mongo_uri=got["FEEDLAG_MONGO_URI"],
            people_key=got["FEEDLAG_PEOPLE_KEY"],
            feed=got.get("FEEDLAG_NPM_FEED", FEED),
            documents=got.get("FEEDLAG_NPM_DOCUMENTS", DOCUMENTS),
            per_second=float(got.get("FEEDLAG_NPM_PER_SECOND", "2")),
            name=got.get("FEEDLAG_NAME", f"{socket.gethostname()}-{os.getpid()}"),
            threads=int(got.get("FEEDLAG_THREADS", "8")),
            speed=float(got.get("FEEDLAG_SPEED", "1")),
            hold=int(got.get("FEEDLAG_HOLD", "180")),
            metrics_port=int(got.get("FEEDLAG_METRICS_PORT", "0")),
            status_port=int(got.get("FEEDLAG_STATUS_PORT", "8080")),
            status_host=got.get("FEEDLAG_STATUS_HOST", "127.0.0.1"),
        )


class Services:
    """Each one is made when it is first used, so a program only connects to what it needs."""

    def __init__(self, settings: Settings, stop: Sequence[bool] = ()) -> None:
        self.settings = settings
        self.clock = SystemClock(stop)

    def _aws(self, service: str) -> Any:
        import boto3
        from botocore.config import Config

        # The library retries on its own a few times. More threads than connections would queue up.
        config = Config(retries={"mode": "standard", "max_attempts": 5}, max_pool_connections=32)
        return boto3.client(service, config=config)  # type: ignore[call-overload]

    @cached_property
    def queue(self) -> Queue:
        url, hold = self.settings.queue_url, self.settings.hold
        if url.startswith(DISK):
            return DiskQueue(_folder(url), hold=hold)
        if url.startswith(SCHEDULER):
            from .adapters.scheduler import SchedulerQueue

            return SchedulerQueue(url.removeprefix(SCHEDULER), name=self.settings.name)
        from .adapters.aws import SqsQueue

        return SqsQueue(self._aws("sqs"), url, hold=hold)

    @cached_property
    def ledger(self) -> Ledger:
        if self.settings.table.startswith(DISK):
            return DiskLedger(_folder(self.settings.table))
        from .adapters.aws import DynamoLedger

        return DynamoLedger(self._aws("dynamodb"), self.settings.table)

    @cached_property
    def raw(self) -> Raw:
        if self.settings.bucket.startswith(DISK):
            return DiskRaw(_folder(self.settings.bucket))
        from .adapters.aws import S3Raw

        return S3Raw(self._aws("s3"), self.settings.bucket)

    @cached_property
    def records(self) -> MongoRecords:
        return MongoRecords(self.settings.mongo_uri)

    @cached_property
    def public_npm(self) -> PublicNpm:
        s = self.settings
        return PublicNpm(s.feed, s.documents, per_second=s.per_second)

    @cached_property
    def npm(self) -> Npm:
        if self.settings.queue_url.startswith(SCHEDULER):
            from .adapters.scheduler import PoliteNpm, SchedulerQueue

            assert isinstance(self.queue, SchedulerQueue)
            return PoliteNpm(self.public_npm, self.queue)
        return self.public_npm

    @cached_property
    def people(self) -> People:
        return People(self.settings.people_key.encode())


def _folder(where: str) -> Path:
    return Path(where.removeprefix(DISK)).expanduser()
