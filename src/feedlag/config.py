"""Settings from the environment, and the real services built from them.

Every program starts here, so the same image runs on a laptop, in a test and in the cloud. Only
the environment differs.
"""

from __future__ import annotations

import os
import socket
import time
from dataclasses import dataclass
from functools import cached_property
from typing import Any

import boto3
from botocore.config import Config

from .adapters.aws import DynamoLedger, S3Raw, SqsQueue
from .adapters.mongo import MongoRecords
from .adapters.npm import DOCUMENTS, FEED, PublicNpm
from .core.people import People


class SystemClock:
    def now(self) -> float:
        return time.time()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


@dataclass(frozen=True)
class Settings:
    queue_url: str
    table: str
    bucket: str
    mongo_uri: str
    people_key: str
    feed: str = FEED
    documents: str = DOCUMENTS
    name: str = "worker"
    speed: float = 1.0  # drills run the clock faster: every wait is divided by this
    hold: int = 180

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
            name=got.get("FEEDLAG_NAME", f"{socket.gethostname()}-{os.getpid()}"),
            speed=float(got.get("FEEDLAG_SPEED", "1")),
            hold=int(got.get("FEEDLAG_HOLD", "180")),
        )


class Services:
    """Each one is made when it is first used, so a program only connects to what it needs."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.clock = SystemClock()

    def _aws(self, service: str) -> Any:
        # The library retries on its own a few times. More threads than connections would queue up.
        config = Config(retries={"mode": "standard", "max_attempts": 5}, max_pool_connections=32)
        return boto3.client(service, config=config)  # type: ignore[call-overload]

    @cached_property
    def queue(self) -> SqsQueue:
        return SqsQueue(self._aws("sqs"), self.settings.queue_url, hold=self.settings.hold)

    @cached_property
    def ledger(self) -> DynamoLedger:
        return DynamoLedger(self._aws("dynamodb"), self.settings.table)

    @cached_property
    def raw(self) -> S3Raw:
        return S3Raw(self._aws("s3"), self.settings.bucket)

    @cached_property
    def records(self) -> MongoRecords:
        return MongoRecords(self.settings.mongo_uri)

    @cached_property
    def npm(self) -> PublicNpm:
        return PublicNpm(self.settings.feed, self.settings.documents)

    @cached_property
    def people(self) -> People:
        return People(self.settings.people_key.encode())
