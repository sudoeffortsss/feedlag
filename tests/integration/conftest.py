"""Real services on this machine: a private mongod, and moto standing in for AWS."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import tempfile
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import boto3
import pytest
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
    """MONGO_URI if it is set (that is how the automated checks run), else a mongod of our own."""
    if given := os.environ.get("MONGO_URI"):
        yield given
        return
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
        client: MongoClient[dict[str, Any]] = MongoClient(uri, serverSelectionTimeoutMS=20_000)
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
