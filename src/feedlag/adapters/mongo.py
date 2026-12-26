"""Package records in MongoDB, one document per package.

The current state and the list of changes sit in the same document on purpose. MongoDB writes one
document all at once, so a crash can never leave the state moved forward with the change missing.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, cast

from pymongo import MongoClient
from pymongo.errors import DuplicateKeyError
from pymongo.write_concern import WriteConcern

from ..core.record import Record


class MongoRecords:
    def __init__(self, uri: str, database: str = "feedlag") -> None:
        self.client: MongoClient[dict[str, Any]] = MongoClient(uri, tz_aware=True)
        # A write counts once it is on disk on a majority of the machines.
        self.records = self.client[database].get_collection(
            "packages", write_concern=WriteConcern(w="majority", j=True)
        )

    def load(self, package: str) -> Record | None:
        return cast("Record | None", self.records.find_one({"_id": package}))

    def make_indexes(self) -> None:
        """Only packages with a named change are in this index. Most have none."""
        self.records.create_index(
            [("changed_at", -1)], partialFilterExpression={"changed_at": {"$gt": 0}}
        )

    def latest_changes(self, most: int) -> list[Record]:
        found = self.records.find({"changed_at": {"$gt": 0}}, {"versions": 0})
        return cast("list[Record]", list(found.sort("changed_at", -1).limit(most)))

    def revisions(self, packages: Sequence[str]) -> dict[str, int]:
        found = self.records.find({"_id": {"$in": list(packages)}}, {"rev": 1})
        return {x["_id"]: x["rev"] for x in found}

    def save(self, record: Record, expected_rev: int | None) -> bool:
        body = cast("dict[str, Any]", record)
        if expected_rev is None:
            try:
                self.records.insert_one(body)
            except DuplicateKeyError:
                return False
            return True
        done = self.records.replace_one({"_id": record["_id"], "rev": expected_rev}, body)
        return done.matched_count == 1
