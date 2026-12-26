#include "table.h"

#include <algorithm>
#include <limits>

namespace feedlag {

Table::Table(const Rules& rules)
    : rules_(rules), known_(0, Hash{.jobs = &jobs_}, Same{.jobs = &jobs_}) {}

bool Table::put(Update update, Ms wait, Ms now) {
  const Ms due = after(wait, now);
  if (auto found = known_.find(key_of(update)); found != known_.end()) {
    const Slot slot = *found;
    const Job& job = jobs_[slot];
    if (job.ticket == 0) {
      if (due < job.due) {
        waiting_.erase({job.due, slot});
        change({.kind = Change::kWait, .slot = slot, .at = due});
      }
    } else if (!job.again || due < job.due) {
      change({.kind = Change::kAgain, .slot = slot, .at = due});
    }
    return false;
  }
  Slot slot = static_cast<Slot>(jobs_.size());
  if (!free_.empty()) {
    slot = free_.back();
    free_.pop_back();
  }
  change({.kind = Change::kPut, .slot = slot, .at = due, .update = std::move(update)});
  known_.insert(slot);
  return true;
}

Table::Arrival Table::arrive(std::string name, const std::vector<Ticket>& holding, Ms now) {
  Arrival arrival{.id = ++last_worker_, .lost = {}};
  workers_[arrival.id] = {.name = std::move(name), .heard = now};
  for (Ticket ticket : holding) {
    if (auto it = held_.find(ticket); it != held_.end()) {
      it->second.worker = arrival.id;
    } else {
      arrival.lost.push_back(ticket);
    }
  }
  return arrival;
}

void Table::hang_up(WorkerId worker) {
  if (auto it = workers_.find(worker); it != workers_.end()) it->second.connected = false;
  std::erase(asking_, worker);
}

void Table::beat(WorkerId worker, Ms now) {
  if (auto it = workers_.find(worker); it != workers_.end()) it->second.heard = now;
}

void Table::want(WorkerId worker, int more) {
  if (auto it = workers_.find(worker); it != workers_.end() && it->second.connected) {
    asking_.insert(asking_.end(), static_cast<std::size_t>(std::clamp(more, 0, 1'000)), worker);
  }
}

bool Table::done(Ticket ticket, Ms now) {
  const auto it = held_.find(ticket);
  if (it == held_.end()) return false;
  const Slot slot = it->second.slot;
  if (jobs_[slot].again) {
    put_back(ticket, std::max(jobs_[slot].due, now));
    return true;
  }
  held_.erase(it);
  known_.erase(slot);  // while the job still has its name
  change({.kind = Change::kDone, .slot = slot});
  free_.push_back(slot);
  return true;
}

bool Table::later(Ticket ticket, Ms wait, Ms now) {
  const auto it = held_.find(ticket);
  if (it == held_.end()) return false;
  const Job& job = jobs_[it->second.slot];
  const Ms due = after(wait, now);
  put_back(ticket, job.again ? std::min(due, std::max(job.due, now)) : due);
  return true;
}

void Table::pause(Ms wait, Ms now) {
  const Ms until = now + std::clamp<Ms>(wait, 0, rules_.longest_pause);
  if (until > paused_until_) change({.kind = Change::kPause, .at = until});
}

Table::Turn Table::tick(Ms now) {
  // If we have not looked for a while, then it was us who stopped, and whatever the workers said in
  // the meantime is still on its way in. That time counts against nobody.
  if (const Ms asleep = now - last_tick_; asleep > rules_.silence / 4) {
    for (auto& [id, worker] : workers_) worker.heard = std::min(now, worker.heard + asleep);
    for (auto& [ticket, held] : held_) held.since = std::min(now, held.since + asleep);
  }
  last_tick_ = now;

  Turn turn;
  for (auto it = workers_.begin(); it != workers_.end();) {
    if (now - it->second.heard >= rules_.silence) {
      if (it->first != kBeforeRestart) turn.gone.push_back(it->first);
      std::erase(asking_, it->first);
      it = workers_.erase(it);
    } else {
      ++it;
    }
  }
  std::vector<Ticket> take_back;
  for (const auto& [ticket, held] : held_) {
    if (!workers_.contains(held.worker) || now - held.since >= rules_.hold) {
      take_back.push_back(ticket);
    }
  }
  for (Ticket ticket : take_back) put_back(ticket, now);

  while (!asking_.empty() && !waiting_.empty() && waiting_.begin()->first <= now &&
         now >= paused_until_ && now >= free_at_) {
    const WorkerId worker = asking_.front();
    asking_.pop_front();
    const Slot slot = waiting_.begin()->second;
    waiting_.erase(waiting_.begin());
    const Ticket ticket = ++last_ticket_;
    change({.kind = Change::kOut, .slot = slot, .ticket = ticket});
    held_[ticket] = {.slot = slot, .worker = worker, .since = now};
    free_at_ = std::max(free_at_, now - rules_.catch_up) + rules_.gap;
    turn.out.push_back({.worker = worker, .ticket = ticket, .update = jobs_[slot]});
  }
  return turn;
}

Ms Table::next() const {
  Ms soonest = last_tick_ + rules_.silence / 8;  // or it would look as if we had been asleep
  for (const auto& [id, worker] : workers_) {
    soonest = std::min(soonest, worker.heard + rules_.silence);
  }
  for (const auto& [ticket, held] : held_) soonest = std::min(soonest, held.since + rules_.hold);
  if (!asking_.empty() && !waiting_.empty()) {
    soonest = std::min(soonest, std::max({waiting_.begin()->first, paused_until_, free_at_}));
  }
  return soonest;
}

std::size_t Table::ready(Ms now) const {
  const auto not_yet = waiting_.upper_bound({now, std::numeric_limits<Slot>::max()});
  return static_cast<std::size_t>(std::distance(waiting_.begin(), not_yet));
}

Ms Table::after(Ms wait, Ms now) const {
  return now + std::clamp<Ms>(wait, 0, rules_.longest_wait);
}

void Table::put_back(Ticket ticket, Ms due) {
  const Slot slot = held_.at(ticket).slot;
  held_.erase(ticket);
  change({.kind = Change::kWait, .slot = slot, .at = due});
}

void Table::change(Change c) {
  if (c.kind == Change::kPut || c.kind == Change::kWait) waiting_.insert({c.at, c.slot});
  changes_.push_back(c);
  apply(std::move(c));
}

// What each change means. Used when it happens, and again when the journal is read back.
void Table::apply(Change c) {
  if (c.kind == Change::kPause) {
    paused_until_ = c.at;
    return;
  }
  if (c.kind == Change::kPut) {
    if (c.slot >= jobs_.size()) jobs_.resize(std::size_t{c.slot} + 1);
    if (!jobs_[c.slot].free()) give_up("the journal puts a job where one already is");
    static_cast<Update&>(jobs_[c.slot]) = std::move(c.update);
  }
  if (c.slot >= jobs_.size() || jobs_[c.slot].free())
    give_up("the journal changes a job nobody put");
  Job& job = jobs_[c.slot];
  switch (c.kind) {
    case Change::kPut:
    case Change::kWait:
      job.due = c.at;
      job.ticket = c.ticket;
      job.again = false;
      return;
    case Change::kOut:
      job.ticket = c.ticket;
      return;
    case Change::kAgain:
      job.due = c.at;
      job.again = true;
      return;
    case Change::kDone:
      job = Job{};
      return;
    default:
      give_up("the journal has a change this version does not know");
  }
}

// Everything that can be worked out from the jobs is worked out here once, instead of being kept up
// to date while the journal is read. That is most of why a start is quick.
void Table::wake(Ms now) {
  known_.reserve(jobs_.size());
  std::vector<std::pair<Ms, Slot>> waiting;
  for (Slot slot = 0; slot < jobs_.size(); ++slot) {
    const Job& job = jobs_[slot];
    if (job.free()) {
      free_.push_back(slot);
      continue;
    }
    known_.insert(slot);
    if (job.ticket == 0) {
      waiting.emplace_back(job.due, slot);
    } else {
      held_[job.ticket] = {.slot = slot, .worker = kBeforeRestart, .since = now};
    }
  }
  std::ranges::sort(waiting);
  waiting_ = {waiting.begin(), waiting.end()};

  // Whoever had a job before we went down gets the usual ten seconds to come back and say so.
  if (!held_.empty()) workers_[kBeforeRestart] = {.name = "from before", .heard = now};
  last_tick_ = now;
  free_at_ = now;  // nothing to catch up on, or every restart would be a burst

  // The time of the start in front, a counter behind. The counter would have to pass four million
  // a millisecond to reach the next start's numbers. Not even a scheduler that has lost its journal
  // can give out a number that an old worker still has in its hands.
  last_ticket_ = static_cast<Ticket>(now) << 22;
}

void Table::everything(const std::function<void(const Change&)>& each) const {
  each({.kind = Change::kPause, .at = paused_until_});
  for (Slot slot = 0; slot < jobs_.size(); ++slot) {
    const Job& job = jobs_[slot];
    if (job.free()) continue;
    each({.kind = Change::kPut, .slot = slot, .at = job.due, .ticket = job.ticket, .update = job});
    if (job.again) each({.kind = Change::kAgain, .slot = slot, .at = job.due});
  }
}

}  // namespace feedlag
