"""Look at the pipeline from outside the machines it runs on.

The alarms in monitor/ run next to the pipeline, so when that machine dies they die with it. AWS
wakes this function every ten minutes instead, see infra/aws/outside.tf. It only reads, holds no key
and prints three numbers. CloudWatch compares them with the limits and sends the mail. So nothing
here has to remember what was already said, and if this stops running, that is noticed too.
"""

from __future__ import annotations

import os
import time

import boto3
import orjson

from . import books, status
from .adapters.aws import DynamoLedger, S3Raw
from .ports import Ledger, Raw, State

# Which raw lines to look up in the ledger, in seconds ago. A younger one may still be on its way
# there. The rest is long enough to meet each line twice, because an alarm needs two bad looks.
SINCE, UNTIL = 2_400.0, 600.0


def look(ledger: Ledger, raw: Raw, now: float) -> dict[str, float]:
    place, waiting = ledger.load_position(), ledger.oldest(State.OPEN, status.MOST)
    kept = books.first_book(ledger, raw, since=now - SINCE, until=now - UNTIL)
    return {
        "MinutesFeedNotRead": (now - (place.read_at if place else 0.0)) / 60,  # never: since 1970
        "MinutesOverdue": max((status.overdue(e, now) for e in waiting), default=0.0) / 60,
        "LinesWithoutEntry": len(kept.without_entry),
    }


def handler(event: object, context: object) -> None:
    """Print one line of JSON that CloudWatch makes metrics of: its "embedded metric format"."""
    ledger = DynamoLedger(boto3.client("dynamodb"), os.environ["FEEDLAG_TABLE"])
    raw = S3Raw(boto3.client("s3"), os.environ["FEEDLAG_BUCKET"])
    group, now = os.environ["AWS_LAMBDA_FUNCTION_NAME"], time.time()
    numbers = look(ledger, raw, now)
    metrics = {"Namespace": group, "Dimensions": [[]], "Metrics": [{"Name": n} for n in numbers]}
    about = {"Timestamp": int(now * 1000), "CloudWatchMetrics": [metrics]}
    print(orjson.dumps({"_aws": about, **numbers}).decode())
