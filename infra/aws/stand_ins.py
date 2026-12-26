"""AWS and npm, played on this machine for machine.yml. SIGUSR1 keeps npm busy for 20 seconds."""

import json
import os
import signal
import sys

import boto3
from moto.server import ThreadedMotoServer

from drills.npm_server import NpmServer
from drills.traffic import FastClock, MadeUp
from feedlag.adapters.aws import make_tables

here = sys.argv[1]  # an address of this machine. For a program on the cluster, 127.0.0.1 is itself
os.environ["AWS_ENDPOINT_URL"] = f"http://{here}:5000"
ThreadedMotoServer(ip_address="0.0.0.0", port=5000, verbose=False).start()
queue = make_tables(boto3.client("sqs"), boto3.client("dynamodb"), boto3.client("s3"), "feedlag")
npm = MadeUp(FastClock(speed=10))
signal.signal(signal.SIGUSR1, lambda *_: npm.play(200))
with NpmServer(npm, speed=10, address=here) as server:
    ours = {"QUEUE_URL": queue, "TABLE": "feedlag", "BUCKET": "feedlag", "SPEED": "10"}
    ours |= {"NPM_FEED": server.feed, "NPM_DOCUMENTS": server.documents}
    aws = {k: v for k, v in os.environ.items() if k.startswith("AWS_")}
    print(json.dumps({f"FEEDLAG_{k}": v for k, v in ours.items()} | aws), flush=True)
    while True:
        signal.pause()
