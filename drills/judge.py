"""Was anything lost? Three ways of looking, and none of them trusts the others.

The first two are the project's own books. First: every line taken from the feed has come to an
end. Second: for every package npm lists, we hold that revision or a newer one. The third is only
possible here, where npm stands still at the end: ask for every document again, build its record
from nothing, and compare it with the one we stored.

And one more question: is there a good copy of the record for everything that is called done?
Nothing in the pipeline needs those copies, so nothing in it would miss them.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, cast

import orjson

from feedlag import books
from feedlag.config import Services
from feedlag.core.people import People
from feedlag.core.record import Record, build
from feedlag.ports import Entry, Reply, State


@dataclass(frozen=True)
class Verdict:
    updates: int  # different updates taken from the feed
    lost: list[tuple[str, int]]  # no entry, never finished, or we are behind npm
    wrong: list[str]  # we hold the right revision, but not what npm says is in it
    unkept: list[tuple[str, int]]  # done, but no copy was kept, or one that says something else
    parked: int  # set aside with a reason, for a person to look at
    entries: list[Entry]


def judge(services: Services, began: int) -> Verdict:
    npm, ledger, records = services.npm, services.ledger, services.records
    report = books.first_book(ledger, services.raw)
    books.second_book(report, npm, ledger, records, began, npm.head())
    entries = list(ledger.everything())
    lost = {
        *report.without_entry,
        *((e.update.package, e.update.rev) for e in entries if e.state is State.OPEN),
        *((package, rev) for package, rev, _ in report.behind_npm),
    }
    written = (State.RECORDED, State.GONE)
    ended = {(e.update.package, e.update.rev) for e in entries if e.state in written}
    kept = {(record["_id"], record["rev"]): record for record in services.raw.kept()}
    unkept = {(e.update.package, e.got_rev or 0) for e in entries if e.state in written} - {*kept}
    wrong = []
    for u in npm.page(began, 10_000).updates:  # the last line of each package, as npm keeps it
        if (u.package, u.rev) in ended:
            reply = npm.document(u.package)
            if not _same(records.load(u.package), reply, services.people):
                wrong.append(u.package)
            if not _same(kept.get((u.package, u.rev)), reply, services.people):
                unkept.add((u.package, u.rev))
    return Verdict(report.seen, sorted(lost), wrong, sorted(unkept), report.parked, entries)


def _same(held: Record | None, reply: Reply, people: People) -> bool:
    if held is None:
        return False
    if reply.status == 404:
        return held["gone_at"] is not None
    fresh = build(orjson.loads(reply.body), people)
    fields = ["rev", "gone_at"]
    if fresh["gone_at"] is None:  # after a removal we keep the last versions on purpose
        fields += ["latest", "owners", "versions"]
    ours, theirs = cast("dict[str, Any]", held), cast("dict[str, Any]", fresh)
    named = [(c["kind"], c.get("version"), c["to_rev"]) for c in held["changes"]]
    return all(ours[f] == theirs[f] for f in fields) and len(named) == len(set(named))
