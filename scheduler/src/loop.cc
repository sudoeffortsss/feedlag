#include "loop.h"

#include <algorithm>
#include <utility>

namespace feedlag {

Loop::Loop(Table& table, Journal& journal, Ms start, std::size_t slack)
    : table_(table), journal_(journal), start_(start), slack_(slack) {}

void Loop::post(Task task) {
  {
    std::lock_guard lock(mutex_);
    mailbox_.push_back(std::move(task));
  }
  mail_.notify_one();
}

void Loop::stop() {
  {
    std::lock_guard lock(mutex_);
    stopping_ = true;
  }
  mail_.notify_one();
}

Ms Loop::now() const {
  const auto passed = std::chrono::steady_clock::now() - started_;
  return start_ + std::chrono::duration_cast<std::chrono::milliseconds>(passed).count();
}

void Loop::run(const Deliver& deliver) {
  for (;;) {
    std::vector<Task> tasks;
    {
      const std::chrono::milliseconds quiet(std::max<Ms>(0, table_.next() - now()));
      std::unique_lock lock(mutex_);
      mail_.wait_for(lock, quiet, [&] { return stopping_ || !mailbox_.empty(); });
      if (stopping_ && mailbox_.empty()) return;
      tasks.swap(mailbox_);
    }
    turn(tasks, now(), deliver);
  }
}

void Loop::turn(const std::vector<Task>& tasks, Ms moment, const Deliver& deliver) {
  std::vector<Answer> answers;
  for (const Task& task : tasks) {
    if (Answer answer = task(table_, moment)) answers.push_back(std::move(answer));
  }
  const Table::Turn turn = table_.tick(moment);

  journal_.write(table_.take_changes(), moment);

  for (const Answer& answer : answers) answer();
  deliver(turn);
  if (journal_.changes() > 2 * table_.size() + slack_) journal_.start_over(table_, moment);
}

}  // namespace feedlag
