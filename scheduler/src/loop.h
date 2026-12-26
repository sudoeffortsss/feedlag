// The one thread that owns the table.
//
// The network side leaves tasks in a mailbox. This thread empties it, lets each task work on the
// table, hands out what is due, puts all the changes on disk in one write, and only then lets the
// answers go. New tasks pile up while it waits for the disk, so the busier it is, the more goes
// into one write.
#pragma once

#include <chrono>
#include <condition_variable>
#include <functional>
#include <mutex>
#include <vector>

#include "journal.h"
#include "table.h"

namespace feedlag {

class Loop {
 public:
  using Answer = std::function<void()>;  // called when the changes are on disk
  using Task = std::function<Answer(Table&, Ms now)>;
  using Deliver = std::function<void(const Table::Turn&)>;

  // `slack`: the journal is written anew when it holds this many changes more than it would need.
  Loop(Table& table, Journal& journal, Ms start, std::size_t slack = 1'000'000);

  void post(Task task);              // from any thread
  void run(const Deliver& deliver);  // returns after stop()
  void stop();

  // One round, at a moment the caller names. All that run() adds is the waiting and the clock, so
  // a test can go through this at whatever time it likes.
  void turn(const std::vector<Task>& tasks, Ms moment, const Deliver& deliver);

 private:
  // Starts at the time of day and from then on only counts, so setting the computer's clock back
  // changes nothing here.
  Ms now() const;

  Table& table_;
  Journal& journal_;
  const Ms start_;
  const std::size_t slack_;
  const std::chrono::steady_clock::time_point started_ = std::chrono::steady_clock::now();

  std::mutex mutex_;  // for the three below, nothing else is shared
  std::condition_variable mail_;
  std::vector<Task> mailbox_;
  bool stopping_ = false;
};

}  // namespace feedlag
