"""Real services on this machine: a private mongod, and moto standing in for AWS."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import boto3
import pytest
from moto.dynamodb.models import DynamoDBBackend
from moto.server import ThreadedMotoServer
from pymongo import MongoClient

MONGOD = (
    os.environ.get("MONGOD")
    or shutil.which("mongod")
    or ("/opt/homebrew/opt/mongodb-community/bin/mongod")
)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture(scope="session")
def mongo_uri() -> Iterator[str]:
    """A mongod of our own, on a free port."""
    if not Path(MONGOD).exists():
        pytest.skip("no mongod on this machine")
    port, home = free_port(), tempfile.mkdtemp(prefix="feedlag-mongod-")
    server = subprocess.Popen(
        [MONGOD, "--dbpath", home, "--port", str(port), "--bind_ip", "127.0.0.1", "--quiet",
         "--replSet", "rs0", "--wiredTigerCacheSizeGB", "0.25"],
        stdout=subprocess.DEVNULL,
    )  # fmt: skip
    uri = f"mongodb://127.0.0.1:{port}/?directConnection=true"
    try:
        client: MongoClient[dict[str, Any]] = MongoClient(uri, serverSelectionTimeoutMS=120_000)
        client.admin.command(
            "replSetInitiate", {"_id": "rs0", "members": [{"_id": 0, "host": f"127.0.0.1:{port}"}]}
        )
        while not client.admin.command("hello").get("isWritablePrimary"):
            time.sleep(0.05)
        yield uri
    finally:
        server.terminate()
        server.wait(20)
        shutil.rmtree(home, ignore_errors=True)


@pytest.fixture(scope="session")
def aws_url() -> Iterator[str]:
    # This covers up a gap in the stand-in, and none of ours. The real DynamoDB checks a condition
    # and writes in one step. The stand-in checks, and writes a moment later without a lock. On a
    # slow machine a second worker can get in between, and both are told that they were first.
    turn, update = threading.Lock(), DynamoDBBackend.update_item

    def one_at_a_time(*args: Any, **how: Any) -> Any:
        with turn:
            return update(*args, **how)

    DynamoDBBackend.update_item = one_at_a_time  # type: ignore[method-assign]
    port = free_port()
    server = ThreadedMotoServer(ip_address="127.0.0.1", port=port, verbose=False)
    server.start()
    yield f"http://127.0.0.1:{port}"
    server.stop()


@pytest.fixture
def aws(aws_url: str) -> Any:
    """Make a client for one service. The keys are made up; nothing here can reach real AWS."""

    def client(service: str) -> Any:
        return boto3.client(
            service,  # type: ignore[call-overload]
            endpoint_url=aws_url,
            region_name="us-east-1",
            aws_access_key_id="local",
            aws_secret_access_key="local",
        )

    return client


@pytest.fixture
def name() -> str:
    return f"t{uuid.uuid4().hex[:12]}"
