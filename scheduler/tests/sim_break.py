"""Break the scheduler in one place at a time, and see whether the random nights notice.

A test that stays green proves something only if it goes red when the code is wrong. So this makes
one small mistake after another in a copy of the sources and counts how many nights it takes until
sim_test catches it. The mistakes it cannot see are in the list too, with the test that does see
them. If that ever changes, this script fails.

    python tests/sim_break.py FOLDER            all of them
    python tests/sim_break.py FOLDER 10 20      only numbers 10 to 19
    CMAKE_ARGS="-DCMAKE_PREFIX_PATH=..."        more options for cmake, if it needs any
"""

import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

HERE = Path(__file__).resolve().parent.parent

MISTAKES = r"""
table.cc: a quiet worker is never given up
-    if (now - it->second.heard >= rules_.silence) {
+    if (false) {

table.cc: a quiet worker is given up a millisecond late
-    if (now - it->second.heard >= rules_.silence) {
+    if (now - it->second.heard > rules_.silence) {

table.cc: a worker that is alive keeps a job for ever
-    if (!workers_.contains(held.worker) || now - held.since >= rules_.hold) {
+    if (!workers_.contains(held.worker)) {

table.cc: a job is taken back a millisecond late
-    if (!workers_.contains(held.worker) || now - held.since >= rules_.hold) {
+    if (!workers_.contains(held.worker) || now - held.since > rules_.hold) {

table.cc: our own sleep counts against everybody
-  if (const Ms asleep = now - last_tick_; asleep > rules_.silence / 4) {
+  if (const Ms asleep = now - last_tick_; asleep > rules_.silence * 1'000) {

table.cc: our own sleep counts against the jobs, though not against the workers
-    for (auto& [ticket, held] : held_) held.since = std::min(now, held.since + asleep);

table.cc: a worker that has been given up still gets jobs
-      std::erase(asking_, it->first);

table.cc: a job that was taken back has to wait another second
-  for (Ticket ticket : take_back) put_back(ticket, now);
+  for (Ticket ticket : take_back) put_back(ticket, now + 1'000);

table.cc: a job keeps its ticket when it goes to somebody else
-    const Ticket ticket = ++last_ticket_;
+    const Ticket ticket = last_ticket_ = slot + 1;

table.cc: after a restart the tickets start from one again
-  last_ticket_ = static_cast<Ticket>(now) << 22;

table.cc: a worker that comes back does not keep its jobs
-      it->second.worker = arrival.id;

table.cc: a worker that comes back is not told what it has lost
-      arrival.lost.push_back(ticket);

table.cc: the wait is ignored
-bool Table::put(Update update, Ms wait, Ms now) {
-  const Ms due = after(wait, now);
+bool Table::put(Update update, Ms, Ms now) {
+  const Ms due = now;

table.cc: a job goes out before it is due
-  while (!asking_.empty() && !waiting_.empty() && waiting_.begin()->first <= now &&
+  while (!asking_.empty() && !waiting_.empty() &&

table.cc: whoever asked last is served first
-    const WorkerId worker = asking_.front();
-    asking_.pop_front();
+    const WorkerId worker = asking_.back();
+    asking_.pop_back();

table.cc: a job goes into a broken connection
-  if (auto it = workers_.find(worker); it != workers_.end()) it->second.connected = false;
-  std::erase(asking_, worker);
+  if (auto it = workers_.find(worker); it != workers_.end()) it->second.connected = false;

table.cc: a broken connection can still ask for jobs
-  if (auto it = workers_.find(worker); it != workers_.end() && it->second.connected) {
+  if (auto it = workers_.find(worker); it != workers_.end()) {

table.cc: npm's break is ignored
-         now >= paused_until_ && now >= free_at_) {
+         now >= free_at_) {

table.cc: a short break ends a long one
-  if (until > paused_until_) change({.kind = Change::kPause, .at = until});
+  change({.kind = Change::kPause, .at = until});

table.cc: npm can stop us for a year
-  const Ms until = now + std::clamp<Ms>(wait, 0, rules_.longest_pause);
+  const Ms until = now + wait;

table.cc: there is no limit
-    free_at_ = std::max(free_at_, now - rules_.catch_up) + rules_.gap;

table.cc: after a quiet hour, a whole hour is caught up on at once
-    free_at_ = std::max(free_at_, now - rules_.catch_up) + rules_.gap;
+    free_at_ += rules_.gap;

table.cc: being late is never caught up on
-    free_at_ = std::max(free_at_, now - rules_.catch_up) + rules_.gap;
+    free_at_ = now + rules_.gap;

table.cc: handed in twice, and the earlier time is ignored
-      if (due < job.due) {
+      if (false) {

table.cc: handed in twice, and the later time counts
-      if (due < job.due) {
+      if (due != job.due) {

table.cc: handed in while somebody has it, and forgotten
-    } else if (!job.again || due < job.due) {
+    } else if (false) {

table.cc: handed in twice while somebody has it, and the later time counts
-    } else if (!job.again || due < job.due) {
+    } else {

table.cc: finished, although it was handed in again in the meantime
-  if (jobs_[slot].again) {
+  if (false) {

table.cc: put back for a minute, although it was handed in again in the meantime
-  const Job& job = jobs_[it->second.slot];
-  const Ms due = after(wait, now);
-  put_back(ticket, job.again ? std::min(due, std::max(job.due, now)) : due);
+  put_back(ticket, after(wait, now));

table.cc: it waits so long that it takes itself for having been asleep
-  Ms soonest = last_tick_ + rules_.silence / 8;  // or it would look as if we had been asleep
+  Ms soonest = last_tick_ + rules_.silence / 2;

table.cc: it sleeps past the moment when a job has to be taken back
-  for (const auto& [ticket, held] : held_) soonest = std::min(soonest, held.since + rules_.hold);

table.cc: it never sleeps during a break
-    soonest = std::min(soonest, std::max({waiting_.begin()->first, paused_until_, free_at_}));
+    soonest = std::min(soonest, waiting_.begin()->first);

table.cc: after a restart nobody gets the time to come back
-  if (!held_.empty()) workers_[kBeforeRestart] = {.name = "from before", .heard = now};

table.cc: after a restart it does not notice what is handed in twice
-    known_.insert(slot);
-    if (job.ticket == 0) {
+    if (job.ticket == 0) {

table.cc: writing the journal anew forgets what was handed in again
-    if (job.again) each({.kind = Change::kAgain, .slot = slot, .at = job.due});

table.cc: writing the journal anew forgets npm's break
-  each({.kind = Change::kPause, .at = paused_until_});

table.cc: writing the journal anew forgets who has what
-    each({.kind = Change::kPut, .slot = slot, .at = job.due, .ticket = job.ticket, .update = job});
+    each({.kind = Change::kPut, .slot = slot, .at = job.due, .update = job});

change.cc: the journal leaves out a field
-  put(out, c.update.seq);
+  put(out, std::int64_t{0});

journal.cc: nobody looks at the checksum
-  return checksum(record) == head.sum ? record : std::string_view{};
+  return record;

journal.cc: the half-written end stays in the file
-    if (cut_off_ > 0 && ftruncate(file_, static_cast<off_t>(bytes_)) != 0) trouble("shorten");

loop.cc: nothing is ever written down
-  journal_.write(table_.take_changes(), moment);

loop.cc: the workers hear of it before it is on disk
-  journal_.write(table_.take_changes(), moment);
-
-  for (const Answer& answer : answers) answer();
-  deliver(turn);
+  for (const Answer& answer : answers) answer();
+  deliver(turn);
+  journal_.write(table_.take_changes(), moment);

loop.cc: the journal is never written anew
-  if (journal_.changes() > 2 * table_.size() + slack_) journal_.start_over(table_, moment);
+  if (slack_ == 0) journal_.start_over(table_, moment);

table.cc: a finished job leaves its place empty for ever [only a waste of memory: weigh.py]
-  change({.kind = Change::kDone, .slot = slot});
-  free_.push_back(slot);
+  change({.kind = Change::kDone, .slot = slot});

journal.cc: a damaged disk is taken for a crash [JournalDeathTest.DamageInTheMiddleStopsTheProgram]
-      if (found.damaged) {
+      if (false) {

journal.cc: two schedulers on one journal [JournalDeathTest.OnlyOneSchedulerPerJournal]
-  if (flock(lock_, LOCK_EX | LOCK_NB) != 0) give_up("another scheduler is using " + path_);

journal.cc: it does not wait for the disk [no test can: it would take a real power cut]
-  to_disk(file_);
-}
-
-void Journal::start_over(const Table& table, Ms now) {
+}
+
+void Journal::start_over(const Table& table, Ms now) {
"""


class Mistake(NamedTuple):
    file: str
    meaning: str
    seen_by: str  # empty if the random nights should see it
    old: str
    new: str


def read(block: str) -> Mistake:
    title, *lines = block.splitlines()
    parts = re.fullmatch(r"(\S+): (.*?)(?: \[(.*)\])?", title)
    assert parts, title
    old, new = ("".join(x[1:] + "\n" for x in lines if x[0] == sign) for sign in "-+")
    return Mistake(parts[1], parts[2], parts[3] or "", old, new)


def run(*command: str | Path, **more: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, capture_output=True, text=True, env={**os.environ, **more})


def build(folder: Path) -> str:
    made = run("cmake", "--build", folder, "-j2", "--target", "sim_test")
    return made.stdout[-1500:] if made.returncode else ""


def noticed(folder: Path) -> str:
    """How, or nothing. A scheduler that stops itself has been noticed too."""
    got = run(folder / "sim_test", SIM_NIGHTS="3000", SIM_NIGHTS_ON_DISK="8")
    if got.returncode == 0:
        return ""
    if found := re.search(r"(on a real disk, )?night (\d+): (.*)", got.stdout):
        return f"{found[1] or ''}night {int(found[2]) + 1}: {found[3]}"
    return "it stopped: " + (got.stderr.strip().splitlines() or ["without a word"])[-1][-90:]


def main() -> int:
    folder, *span = sys.argv[1:]
    copy, made = Path(folder).absolute() / "copy", Path(folder).absolute() / "build"
    shutil.rmtree(copy, ignore_errors=True)
    for part in ("src", "tests", "proto"):
        # With new times, or what the last run built from a broken file would look up to date.
        shutil.copytree(HERE / part, copy / part, copy_function=shutil.copyfile)
    shutil.copy(HERE / "CMakeLists.txt", copy)
    options = shlex.split(os.environ.get("CMAKE_ARGS", ""))
    setup = run("cmake", "-S", copy, "-B", made, "-G", "Ninja", *options)
    if wrong := setup.stderr if setup.returncode else build(made) or noticed(made):
        print("it does not even work without a mistake:", wrong)
        return 2

    every = [read(block) for block in MISTAKES.strip().split("\n\n")]
    first, last = map(int, span) if span else (0, len(every))
    missed = surprises = 0
    for number, mistake in enumerate(every[first:last], first):
        path = copy / "src" / mistake.file
        source = path.read_text()
        if source.count(mistake.old) != 1:
            print(f"{number:2}  {mistake.meaning}\n      the code has changed, this no longer fits")
            surprises += 1
            continue
        path.write_text(source.replace(mistake.old, mistake.new))
        broken = build(made)
        how = "it does not build: " + broken if broken else noticed(made)
        path.write_text(source)
        missed += not how
        surprises += bool(broken) or bool(how) == bool(mistake.seen_by)
        print(f"{number:2}  {mistake.meaning}\n      {how or 'NOT NOTICED. ' + mistake.seen_by}")
        sys.stdout.flush()
    print(f"{last - first} mistakes, {missed} not noticed, {surprises} other than expected")
    return 1 if surprises else 0


if __name__ == "__main__":
    sys.exit(main())
