// The scheduler's rules once more, in the plainest way there is: one list, and a look through all
// of it for every question. Too slow to use, short enough to read and see that it is right.
//
// It shares no idea with the real table. That one remembers moments and keeps sorted indexes. This
// one remembers how long everybody has been quiet, and adds to it whenever time passes.
#pragma once

#include <algorithm>
#include <cstddef>
#include <map>
#include <optional>
#include <vector>

#include "table.h"

namespace feedlag {

struct Naive {
  struct Job {
    Update update;
    Ms due = 0;
    Ticket ticket = 0;  // 0: nobody has it
    WorkerId who = 0;
    Ms held = 0;         // for how long
    bool again = false;  // handed in once more while somebody has it
  };
  struct Worker {
    Ms quiet = 0;  // for how long
    bool connected = true;
  };

  Rules rules;
  Ms now = 0;
  Ms paused_until = 0;
  std::vector<Job> jobs;
  std::map<WorkerId, Worker> workers;
  std::vector<WorkerId> hands;  // free ones, in the order they were offered
  std::vector<Ms> given;        // when each job went out, since the start

  void pass(Ms time) {
    now += time;
    if (time > rules.silence / 4) return;  // the scheduler was asleep, that counts against nobody
    for (auto& [id, worker] : workers) worker.quiet += time;
    for (Job& job : jobs) job.held += time;
  }

  bool put(const Update& update, Ms wait) {
    const Ms due = now + std::clamp<Ms>(wait, 0, rules.longest_wait);
    for (Job& job : jobs) {
      if (job.update.package != update.package || job.update.rev != update.rev) continue;
      const bool first_since_handed_out = job.ticket != 0 && !job.again;
      job.due = first_since_handed_out ? due : std::min(job.due, due);
      job.again = job.ticket != 0;
      return false;
    }
    jobs.push_back({.update = update, .due = due});
    return true;
  }

  Job* find(Ticket ticket) {
    const auto job = std::ranges::find(jobs, ticket, &Job::ticket);
    return ticket == 0 || job == jobs.end() ? nullptr : &*job;
  }

  // With a wait: look at it again after that long. Without one: it is finished.
  bool give_back(Ticket ticket, std::optional<Ms> wait) {
    Job* job = find(ticket);
    if (job == nullptr) return false;
    std::optional<Ms> due;
    if (wait) due = now + std::clamp<Ms>(*wait, 0, rules.longest_wait);
    if (job->again) {
      const Ms asked_for = std::max(job->due, now);
      due = std::min(due.value_or(asked_for), asked_for);
    }
    if (due) {
      put_back(*job, *due);
    } else {
      jobs.erase(jobs.begin() + (job - jobs.data()));
    }
    return true;
  }

  void arrive(WorkerId id, const std::vector<Ticket>& holding) {
    workers[id] = {};
    for (Ticket ticket : holding) {
      if (Job* job = find(ticket)) job->who = id;
    }
  }

  void beat(WorkerId id) {
    if (workers.contains(id)) workers[id].quiet = 0;
  }

  void hang_up(WorkerId id) {
    if (workers.contains(id)) workers[id].connected = false;
    std::erase(hands, id);
  }

  void want(WorkerId id, int more) {
    if (!workers.contains(id) || !workers[id].connected) return;
    for (int n = 0; n < more; ++n) hands.push_back(id);
  }

  void pause(Ms wait) {
    paused_until = std::max(paused_until, now + std::clamp<Ms>(wait, 0, rules.longest_pause));
  }

  // Whoever has been quiet for too long is forgotten, and what nobody has any more can go again.
  std::vector<WorkerId> look() {
    std::vector<WorkerId> gone;
    for (const auto& [id, worker] : workers) {
      if (worker.quiet >= rules.silence) gone.push_back(id);
    }
    for (WorkerId id : gone) {
      workers.erase(id);
      std::erase(hands, id);
    }
    for (Job& job : jobs) {
      const bool lost = !workers.contains(job.who) || job.held >= rules.hold;
      if (job.ticket != 0 && lost) put_back(job, now);
    }
    std::erase(gone, WorkerId{0});  // nobody, only a name for whoever had a job before a restart
    return gone;
  }

  std::optional<Ms> earliest() const {  // of the jobs that nobody has
    std::optional<Ms> due;
    for (const Job& job : jobs) {
      if (job.ticket == 0) due = std::min(due.value_or(job.due), job.due);
    }
    return due;
  }

  // When the next job goes out, if there is one and a free hand for it.
  std::optional<Ms> next_out() const {
    if (!earliest() || hands.empty()) return {};
    Ms at = std::max(*earliest(), paused_until);
    // The limit: n jobs later is at least n gaps later, less what may be caught up on.
    for (std::size_t n = 0; n < given.size(); ++n) {
      const auto later = static_cast<Ms>(given.size() - n);
      at = std::max(at, given[n] + later * rules.gap - rules.catch_up);
    }
    return at;
  }

  // The next moment at which something happens by itself.
  std::optional<Ms> next() const {
    std::optional<Ms> at = next_out();
    const auto consider = [&](Ms when) { at = std::min(at.value_or(when), when); };
    for (const auto& [id, worker] : workers) consider(now + rules.silence - worker.quiet);
    for (const Job& job : jobs) {
      if (job.ticket != 0) consider(now + rules.hold - job.held);
    }
    return at;
  }

  void hand_out(Job& job, WorkerId who, Ticket ticket) {
    job.who = who;
    job.ticket = ticket;
    job.held = 0;
    hands.erase(hands.begin());
    given.push_back(now);
  }

  // Only what was on disk is still known. Whoever had a job gets the usual time to come back.
  void restart(Ms when) {
    now = when;
    workers.clear();
    hands.clear();
    given.clear();
    for (Job& job : jobs) {
      if (job.ticket == 0) continue;
      job.who = 0;
      job.held = 0;
      workers[0] = {};
    }
  }

 private:
  static void put_back(Job& job, Ms due) {
    job.due = due;
    job.ticket = 0;
    job.again = false;
  }
};

}  // namespace feedlag
