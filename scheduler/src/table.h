// Every job there is: what is due, who has it, and who has gone quiet.
//
// Nothing in here looks at a clock, starts a thread or opens a file. The time comes in as an
// argument and what happened goes out as a list of changes. That is what lets a test push it
// through a day of trouble in a second.
#pragma once

#include <cstddef>
#include <deque>
#include <functional>
#include <string>
#include <utility>
#include <vector>

#include "absl/container/btree_map.h"
#include "absl/container/btree_set.h"
#include "absl/container/flat_hash_set.h"
#include "change.h"

namespace feedlag {

using WorkerId = std::uint64_t;  // one connection. The same program gets a new one each time

struct Rules {
  Ms silence = 10'000;         // a worker this quiet has lost its jobs
  Ms hold = 180'000;           // nobody keeps one job longer than this, however alive they are
  Ms gap = 0;                  // at least this long between two hand-outs, 0 for no limit
  Ms catch_up = 100;           // if we are late with one, the next may come this much sooner
  Ms longest_pause = 900'000;  // npm can ask for a break, but not for a year
  Ms longest_wait = 31'536'000'000;  // a year
};

class Table {
 public:
  explicit Table(const Rules& rules);
  Table(const Table&) = delete;  // the index points into the jobs
  Table& operator=(const Table&) = delete;

  // Hand in one update. False if it is here already; then the earlier of the two times counts. If
  // a worker has it at this moment, it is looked at once more afterwards: whoever handed it in may
  // know something that worker does not.
  bool put(Update update, Ms wait, Ms now);

  // A worker opened a connection. `holding` are tickets it still has from an earlier one. Those
  // that are still good move over to the new connection, the rest come back in `lost`.
  struct Arrival {
    WorkerId id;
    std::vector<Ticket> lost;
  };
  Arrival arrive(std::string name, const std::vector<Ticket>& holding, Ms now);

  // The connection broke. That is not a death: the worker may be fine and on its way back, so its
  // jobs stay its own until it has been quiet for too long. It just gets no new ones here.
  void hang_up(WorkerId worker);

  void beat(WorkerId worker, Ms now);
  void want(WorkerId worker, int more);

  // Both say false, and change nothing, if the ticket is an old one.
  bool done(Ticket ticket, Ms now);
  bool later(Ticket ticket, Ms wait, Ms now);

  // npm told somebody to slow down. Nobody gets a job until it is over.
  void pause(Ms wait, Ms now);

  // Take back what quiet workers had, then hand out whatever is due.
  struct HandOut {
    WorkerId worker;
    Ticket ticket;
    Update update;
  };
  struct Turn {
    std::vector<HandOut> out;
    std::vector<WorkerId> gone;  // quiet for too long, and forgotten
  };
  Turn tick(Ms now);

  // When tick() has to be called again, if nothing else happens before that.
  Ms next() const;

  // What happened since the last call, for the journal. Nobody may be told before it is on disk.
  std::vector<Change> take_changes() { return std::exchange(changes_, {}); }

  // Coming up: replay() every change in the journal, then wake() once. `now` has to be later than
  // everything in the journal, because new ticket numbers start from it.
  void replay(Change change) { apply(std::move(change)); }
  void wake(Ms now);

  // The shortest list of changes that leads to this exact table.
  void everything(const std::function<void(const Change&)>& each) const;

  // For looking, not for deciding.
  struct Held {
    Slot slot;
    WorkerId worker;
    Ms since;
  };
  struct Worker {
    std::string name;
    Ms heard;
    bool connected = true;
  };
  std::size_t size() const { return known_.size(); }
  std::size_t waiting() const { return waiting_.size(); }  // nobody has them, due or not
  std::size_t ready(Ms now) const;                         // nobody has them, and they are due
  Ms paused_until() const { return paused_until_; }
  const Update& update(Slot slot) const { return jobs_[slot]; }
  const absl::btree_map<Ticket, Held>& held() const { return held_; }
  const absl::btree_map<WorkerId, Worker>& workers() const { return workers_; }

 private:
  struct Job : Update {
    bool again = false;
    Ms due = 0;
    Ticket ticket = 0;  // 0 while nobody has it
    bool free() const { return package.empty(); }
  };

  // Finds a job by package and revision without storing either a second time.
  using Key = std::pair<std::string_view, std::int64_t>;
  struct Hash {
    using is_transparent = void;
    const std::deque<Job>* jobs;
    std::size_t operator()(const Key& key) const { return absl::HashOf(key.first, key.second); }
    std::size_t operator()(Slot slot) const { return (*this)(key_of((*jobs)[slot])); }
  };
  struct Same {
    using is_transparent = void;
    const std::deque<Job>* jobs;
    bool operator()(Slot a, Slot b) const { return a == b; }
    bool operator()(Slot a, const Key& b) const { return key_of((*jobs)[a]) == b; }
  };
  static Key key_of(const Update& u) { return {u.package, u.rev}; }

  static constexpr WorkerId kBeforeRestart = 0;

  void change(Change change);
  void apply(Change change);
  void put_back(Ticket ticket, Ms due);
  Ms after(Ms wait, Ms now) const;

  const Rules rules_;
  std::deque<Job> jobs_;  // grows in small blocks, so growing never copies the whole table
  std::vector<Slot> free_;
  absl::btree_set<std::pair<Ms, Slot>> waiting_;  // jobs nobody has, by when they are due
  absl::flat_hash_set<Slot, Hash, Same> known_;
  absl::btree_map<Ticket, Held> held_;
  absl::btree_map<WorkerId, Worker> workers_;
  std::deque<WorkerId> asking_;  // one entry per free hand, longest-waiting first

  WorkerId last_worker_ = kBeforeRestart;
  Ticket last_ticket_ = 0;
  Ms paused_until_ = 0;
  Ms free_at_ = 0;    // the next hand-out may not be earlier than this
  Ms last_tick_ = 0;  // when we last looked
  std::vector<Change> changes_;
};

}  // namespace feedlag
