// Nights full of trouble on a made-up clock. Workers freeze, die and come back, connections break,
// npm wants a break, the power fails in the middle of a write, somebody sets the computer's clock
// back. After every step the scheduler is compared with a naive copy of its rules, and in the
// morning everything that was promised has to be done.
//
//   sim_test                                               a few seconds
//   SIM_NIGHTS=500000 sim_test                             a long one
//   SIM_FIRST=123 SIM_NIGHTS=1 SIM_SHOW=1 sim_test         night 123 again, step by step
#include <gtest/gtest.h>

#include <algorithm>
#include <cstdlib>
#include <fstream>
#include <initializer_list>
#include <iostream>
#include <iterator>
#include <map>
#include <memory>
#include <optional>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

#include "folder.h"
#include "journal.h"
#include "loop.h"
#include "sim_naive.h"
#include "table.h"

namespace feedlag {
namespace {

void must(bool ok, const char* otherwise) {
  if (!ok) throw std::runtime_error(otherwise);
}

// Gives the same numbers on every machine, so a bad night can be replayed anywhere.
class Dice {
 public:
  explicit Dice(std::uint64_t seed) : state_(seed) {}

  std::size_t below(std::size_t n) {
    std::uint64_t z = (state_ += 0x9e3779b97f4a7c15);
    z = (z ^ (z >> 30)) * 0xbf58476d1ce4e5b9;
    z = (z ^ (z >> 27)) * 0x94d049bb133111eb;
    return (z ^ (z >> 31)) % n;
  }
  bool one_in(std::size_t n) { return below(n) == 0; }
  auto one_of(const auto& list) { return list[below(list.size())]; }
  template <typename T>
  T one_of(std::initializer_list<T> list) {
    return std::data(list)[below(list.size())];
  }

 private:
  std::uint64_t state_;
};

// How often each kind of trouble came up. If one never did, the test has proved nothing about it.
struct Tally {
  std::size_t nights = 0, turns = 0, handed_out = 0, finished = 0;
  std::map<std::string, std::size_t> trouble = {
      {"a worker was given up", 0},
      {"a job was kept for too long", 0},
      {"an answer came too late", 0},
      {"a job was handed in again while somebody had it", 0},
      {"npm wanted a break", 0},
      {"a job had to wait for the limit", 0},
      {"the scheduler was asleep", 0},
      {"a job was lost on its way to the worker", 0},
      {"the scheduler was killed between two writes", 0},
      {"the last record was cut short", 0},
      {"the last record had holes", 0},
      {"the last record was whole but nobody was told", 0},
      {"the clock was set back", 0},
      {"somebody deleted the journal", 0},
  };
};

// A scheduler whose disk is a string. The same steps in the same order as Loop::turn.
class InMemory {
 public:
  InMemory(const Rules& rules, std::string disk, Ms wall) : table(rules), disk_(std::move(disk)) {
    const Found found = read_back(disk_, [&](Change c) { table.replay(std::move(c)); });
    must(!found.damaged, "a crash was taken for a damaged disk");
    disk_.resize(found.good);
    changes_ = found.changes;
    started = std::max(wall, found.last + 1);
    table.wake(started);
  }

  void turn(const std::vector<Loop::Task>& tasks, Ms now, const Loop::Deliver& deliver) {
    std::vector<Loop::Answer> answers;
    for (const Loop::Task& task : tasks) answers.push_back(task(table, now));
    const Table::Turn turn = table.tick(now);
    write(table.take_changes(), now);
    for (const Loop::Answer& answer : answers) {
      if (answer) answer();
    }
    deliver(turn);
    if (changes_ <= 2 * table.size() + kSlack) return;
    std::vector<Change> all;
    table.everything([&](const Change& c) { all.push_back(c); });
    disk_.clear();
    changes_ = 0;
    write(all, now);
  }

  std::string disk() const { return disk_; }
  std::string_view records() const { return disk_; }

  static constexpr std::size_t kSlack = 60;
  Table table;
  Ms started = 0;

 private:
  void write(const std::vector<Change>& changes, Ms now) {
    if (!changes.empty()) disk_ += seal(changes, now);
    changes_ += changes.size();
  }

  std::string disk_;
  std::size_t changes_ = 0;
};

// The real loop on the real journal. Much slower, because it really waits for the disk.
class OnDisk {
 public:
  OnDisk(const Rules& rules, const std::string& disk, Ms wall) : table(rules) {
    std::ofstream(folder_.journal(), std::ios::binary) << disk;
    // As if it had also died halfway through writing the journal anew.
    std::ofstream(folder_.journal() + ".new", std::ios::binary) << disk.substr(0, disk.size() / 2);
    journal_.emplace(folder_.journal(), [&](Change c) { table.replay(std::move(c)); });
    started = std::max(wall, journal_->last() + 1);
    table.wake(started);
    loop_.emplace(table, *journal_, started, InMemory::kSlack);
  }

  void turn(const std::vector<Loop::Task>& tasks, Ms now, const Loop::Deliver& deliver) {
    loop_->turn(tasks, now, deliver);
    must(journal_->changes() <= 2 * table.size() + InMemory::kSlack, "the journal only grows");
  }

  std::string disk() const {
    std::ifstream in(folder_.journal(), std::ios::binary);
    return {std::istreambuf_iterator<char>(in), {}};
  }
  std::string records() const { return disk().substr(Journal::kTitle.size()); }

  Table table;
  Ms started = 0;

 private:
  Folder folder_;
  std::optional<Journal> journal_;
  std::optional<Loop> loop_;
};

template <typename Machine>
class Night {
 public:
  Night(std::uint64_t number, Tally& tally, bool show) : dice_(number), tally_(tally), show_(show) {
    naive_.rules = {.hold = dice_.one_of<Ms>({12'000, 40'000}),
                    .gap = dice_.one_of<Ms>({0, 0, 300, 2'000}),
                    .catch_up = dice_.one_of<Ms>({0, 100, 900})};
    start("", kMidnight);
  }

  void trouble() {
    if (dice_.one_in(20)) {
      power_failure();
      return;
    }
    naive_.pass(some_time());
    turn(some_tasks());
    if (dice_.one_in(60)) {
      ++tally_.trouble.at("the scheduler was killed between two writes");
      start(machine_->disk(), some_wall_clock());
    } else if (dice_.one_in(500)) {
      // Everything is gone then. But a ticket from before must not be good for a new job.
      ++tally_.trouble.at("somebody deleted the journal");
      naive_.jobs.clear();
      naive_.paused_until = 0;
      owed_.clear();
      start("", naive_.now + 1);
    }
  }

  // Everybody is well again. Now everything that was promised has to come to an end.
  void morning() {
    show("it is morning");
    calm_ = true;
    for (const auto& [id, worker] : machine_->table.workers()) naive_.hang_up(id);
    for (const auto& [id, worker] : naive_.workers) machine_->table.hang_up(id);
    programs_.assign(1, {});
    Program& program = programs_[0];
    turn({hello(program)});
    for (int n = 0; n < 200 && !naive_.jobs.empty(); ++n) {
      // Slowly at first, so that everybody who has gone is noticed. Then in long steps.
      naive_.pass(n < 6 ? naive_.rules.silence / 4 : 30'000);
      std::vector<Loop::Task> tasks = {want(program.id, 3)};
      for (Ticket ticket : std::exchange(program.tickets, {})) {
        tasks.push_back(give_back(ticket, {}));
      }
      turn(tasks);
    }
    must(naive_.jobs.empty(), "some jobs never come to an end");
    must(owed_.empty(), "an update was handed in, and nobody finished it after that");
  }

 private:
  using Key = std::pair<std::string, std::int64_t>;

  static constexpr Ms kMidnight = 1'800'000'000'000;

  // A worker as it sees itself.
  struct Program {
    WorkerId id = 0;      // of its connection, 0 for none
    bool silent = false;  // frozen, dead or cut off. From here it all looks the same
    std::vector<Ticket> tickets;
  };

  template <typename... Parts>
  void show(const Parts&... parts) const {
    if (!show_) return;
    std::cout << naive_.now - kMidnight << " ";
    ((std::cout << " " << parts), ...);
    std::cout << "\n";
  }
  static std::string name(const Update& u) { return u.package + std::to_string(u.rev); }

  void start(const std::string& disk, Ms wall) {
    machine_.reset();
    machine_ = std::make_unique<Machine>(naive_.rules, disk, wall);
    naive_.restart(machine_->started);
    for (Program& program : programs_) program.id = 0;
    old_id_ = 0;
    show("the scheduler starts, with", naive_.jobs.size(), "jobs");
    compare_state();
  }

  void turn(std::vector<Loop::Task> tasks) {
    ++tally_.turns;
    if (dice_.one_in(10)) {
      tasks.push_back([this](Table&, Ms) { return [this] { compare_with_disk(); }; });
    }
    machine_->turn(tasks, naive_.now, [&](const Table::Turn& turn) {
      compare(turn);
      if (told_) deliver(turn);
    });
  }

  // It happens while this turn's record is on its way to the disk, so nobody hears of anything that
  // was decided in it. Either all of the record is there afterwards, or nothing in it has happened.
  void power_failure() {
    const std::string before = machine_->disk();
    const Naive naive = naive_;
    const std::map<Key, long> owed = owed_;
    naive_.pass(some_time());
    told_ = false;
    turn(some_tasks());
    told_ = true;
    const std::string after = machine_->disk(), left = what_is_left(before, after);
    show("the power fails,", after.size() - left.size(), "bytes are missing");
    if (left != after) {
      naive_.jobs = naive.jobs;
      naive_.paused_until = naive.paused_until;
      owed_ = owed;
    }
    start(left, some_wall_clock());
  }

  std::string what_is_left(const std::string& before, const std::string& after) {
    // If the journal was written anew in this turn, that was a rename, and there is no halfway.
    if (after.size() > before.size() && after.starts_with(before)) {
      const std::size_t from = before.size() + dice_.below(after.size() - before.size());
      if (dice_.one_in(2)) {
        ++tally_.trouble.at("the last record was cut short");
        return after.substr(0, from);
      }
      if (dice_.one_in(2)) {  // the file is as long as it should be, but some of it never arrived
        ++tally_.trouble.at("the last record had holes");
        std::string left = after;
        const std::size_t length = 1 + dice_.below(after.size() - from);
        std::fill_n(left.begin() + static_cast<std::ptrdiff_t>(from), length, '\0');
        return left;
      }
    }
    ++tally_.trouble.at("the last record was whole but nobody was told");
    return after;
  }

  Ms some_wall_clock() {
    const Ms wall = naive_.now + dice_.one_of<Ms>({1, 500, 30'000, -3'600'000});
    tally_.trouble.at("the clock was set back") += wall < naive_.now;
    return wall;
  }

  Ms some_time() {
    if (dice_.one_in(3)) return machine_->table.next() - naive_.now;  // nobody said anything
    const Ms quarter = naive_.rules.silence / 4;
    const Ms time = dice_.one_of<Ms>(
        {0, 0, 1, 40, 700, 700, 1'000, quarter, quarter, quarter, quarter + 1, 10'000, 300'000});
    tally_.trouble.at("the scheduler was asleep") += time > quarter;
    return time;
  }

  std::vector<Loop::Task> some_tasks() {
    std::vector<Loop::Task> tasks;
    for (std::size_t n = dice_.below(3); n > 0; --n) tasks.push_back(some_put());
    if (dice_.one_in(25)) tasks.push_back(some_break());
    if (dice_.one_in(10) && old_id_ != 0) tasks.push_back(want(old_id_, 1));
    for (Program& program : programs_) {
      if (dice_.one_in(12)) program.silent = !program.silent;
      if (dice_.one_in(20) && program.id != 0) {
        tasks.push_back(hang_up(program));
      } else if (program.silent) {
        continue;
      } else if (program.id == 0) {
        if (dice_.one_in(3)) tasks.push_back(hello(program));
      } else {
        if (dice_.one_in(2)) tasks.push_back(want(program.id, static_cast<int>(dice_.below(4))));
        if (dice_.one_in(2)) tasks.push_back(some_answer(program));
      }
    }
    return tasks;
  }

  Loop::Task some_put() {
    const Update update{.package = std::string(1, static_cast<char>('a' + dice_.below(7))),
                        .rev = static_cast<std::int64_t>(1 + dice_.below(2)),
                        .seq = static_cast<std::int64_t>(dice_.below(1'000)),
                        .seen_at = 0.5,
                        .deleted = dice_.one_in(5)};
    const Ms wait = dice_.one_of<Ms>({0, 0, 0, 1'000, 2'500, 20'000, 400'000, -5});
    return [=, this](Table& table, Ms now) -> Loop::Answer {
      show("put", name(update), "in", wait);
      const auto job = std::ranges::find_if(naive_.jobs, [&](const Naive::Job& j) {
        return name(j.update) == name(update) && j.ticket != 0;
      });
      const bool held = job != naive_.jobs.end();
      tally_.trouble.at("a job was handed in again while somebody had it") += held;
      const bool added = table.put(update, wait, now);
      must(added == naive_.put(update, wait), "is this update new?");
      owed_[{update.package, update.rev}] = ++count_;
      return {};
    };
  }

  Loop::Task some_break() {
    const Ms wait = dice_.one_of<Ms>({1'000, 5'000, 60'000, 5'000'000});
    return [=, this](Table& table, Ms now) -> Loop::Answer {
      show("npm wants a break of", wait);
      table.pause(wait, now);
      naive_.pause(wait);
      ++tally_.trouble.at("npm wanted a break");
      return {};
    };
  }

  Loop::Task hello(Program& program) {
    std::vector<Ticket> holding = program.tickets;
    if (!old_.empty() && dice_.one_in(4)) holding.push_back(dice_.one_of(old_));  // or so it thinks
    return [=, this, &program](Table& table, Ms now) -> Loop::Answer {
      std::vector<Ticket> lost;
      for (Ticket ticket : holding) {
        if (!naive_.find(ticket)) lost.push_back(ticket);
      }
      const Table::Arrival arrival = table.arrive("w", holding, now);
      show("hello", arrival.id, "with", holding.size(), "tickets,", lost.size(), "of them lost");
      must(!naive_.workers.contains(arrival.id), "two connections have the same number");
      must(arrival.lost == lost, "it was told the wrong thing about its tickets");
      naive_.arrive(arrival.id, holding);
      program.id = arrival.id;
      program.tickets = holding;
      for (Ticket ticket : lost) std::erase(program.tickets, ticket);
      return {};
    };
  }

  Loop::Task hang_up(Program& program) {
    old_id_ = program.id;
    return [this, id = std::exchange(program.id, 0)](Table& table, Ms) -> Loop::Answer {
      show("the connection of", id, "breaks");
      table.hang_up(id);
      naive_.hang_up(id);
      return {};
    };
  }

  // Whatever a worker says, it is alive.
  void alive(WorkerId id, Table& table, Ms now) {
    table.beat(id, now);
    naive_.beat(id);
  }

  Loop::Task want(WorkerId id, int more) {
    return [=, this](Table& table, Ms now) -> Loop::Answer {
      alive(id, table, now);
      table.want(id, more);
      naive_.want(id, more);
      return {};
    };
  }

  Loop::Task some_answer(Program& program) {
    // Mostly about a ticket it has. Sometimes about an old one, or one that never was.
    Ticket ticket = dice_.below(3);
    if (!old_.empty() && !dice_.one_in(3)) ticket = dice_.one_of(old_);
    if (!program.tickets.empty() && !dice_.one_in(6)) {
      ticket = dice_.one_of(program.tickets);
      if (!dice_.one_in(5)) std::erase(program.tickets, ticket);  // or it will say so twice
    }
    std::optional<Ms> wait;
    if (dice_.one_in(3)) wait = dice_.one_of<Ms>({0, 1'000, 5'000, 60'000});
    return [this, id = program.id, answer = give_back(ticket, wait)](Table& table, Ms now) {
      alive(id, table, now);
      return answer(table, now);
    };
  }

  Loop::Task give_back(Ticket ticket, std::optional<Ms> wait) {
    return [=, this](Table& table, Ms now) -> Loop::Answer {
      const Naive::Job* job = naive_.find(ticket);
      const Key key = job ? Key{job->update.package, job->update.rev} : Key{};
      show(wait ? "later" : "done", ticket, key.first, key.second, job ? "" : "is an old ticket");
      const bool accepted = wait ? table.later(ticket, *wait, now) : table.done(ticket, now);
      must(accepted == naive_.give_back(ticket, wait), "does this answer count?");
      tally_.trouble.at("an answer came too late") += !accepted;
      tally_.finished += accepted && !wait;

      // The promise itself, apart from all the rules: after an update has been handed in, somebody
      // is given it, and that somebody says it is done.
      if (accepted && !wait && owed_.contains(key) && owed_.at(key) < got_.at(ticket)) {
        owed_.erase(key);
      }
      return {};
    };
  }

  void compare(const Table::Turn& turn) {
    for (const Naive::Job& job : naive_.jobs) {
      tally_.trouble.at("a job was kept for too long") +=
          job.ticket != 0 && job.held >= naive_.rules.hold && naive_.workers.contains(job.who);
    }
    must(turn.gone == naive_.look(), "the wrong workers were given up");
    tally_.trouble.at("a worker was given up") += turn.gone.size();

    for (const Table::HandOut& out : turn.out) {
      const std::optional<Ms> at = naive_.next_out();
      must(at && *at <= naive_.now, "a job went out that should have waited");
      must(out.worker == naive_.hands.front(), "another worker had been waiting for longer");
      const auto job = std::ranges::find(naive_.jobs, out.update, &Naive::Job::update);
      must(job != naive_.jobs.end(), "nobody handed this job in");
      must(job->ticket == 0, "somebody has this job already");
      must(job->due == naive_.earliest(), "another job had been due for longer");
      naive_.hand_out(*job, out.worker, out.ticket);
      ++tally_.handed_out;
    }
    const std::optional<Ms> more = naive_.next_out();
    must(!more || *more > naive_.now, "one more job should have gone out");
    tally_.trouble.at("a job had to wait for the limit") +=
        more && *more > std::max({*naive_.earliest(), naive_.paused_until, naive_.now + 1});
    compare_state();

    // It has to wake up in time for whatever comes next, but not all the time either.
    const Ms next = machine_->table.next();
    must(next > naive_.now, "it would never go to sleep");
    must(!naive_.next() || next <= *naive_.next(), "it would sleep through something");
    must(next <= naive_.now + naive_.rules.silence / 4, "it would think it had been asleep");
  }

  void compare_state() const {
    const Table& table = machine_->table;
    std::size_t jobs = 0, waiting = 0, ready = 0, again = 0;
    const Naive::Job* last = nullptr;
    table.everything([&](const Change& c) {
      if (c.kind == Change::kPause) must(c.at == naive_.paused_until, "the break ends elsewhere");
      if (c.kind == Change::kPut) {
        const auto job = std::ranges::find(naive_.jobs, c.update, &Naive::Job::update);
        must(job != naive_.jobs.end(), "there is a job that should be gone");
        must(job->ticket == c.ticket, "the ticket is a different one");
        must(job->due == c.at || (job->ticket != 0 && !job->again), "it is due at another time");
        last = &*job;
        ++jobs;
      }
      if (c.kind == Change::kAgain) again += last->again;
    });
    must(jobs == naive_.jobs.size(), "a job is missing");
    for (const Naive::Job& job : naive_.jobs) {
      again -= job.again;
      waiting += job.ticket == 0;
      ready += job.ticket == 0 && job.due <= naive_.now;
      if (job.ticket == 0) continue;
      const auto held = table.held().find(job.ticket);
      must(held != table.held().end(), "nobody has a job that somebody should have");
      must(held->second.worker == job.who, "somebody else has it");
      must(naive_.now - held->second.since == job.held, "they have not had it for as long");
    }
    must(again == 0, "it forgot to look at a job again");
    must(table.size() == jobs && table.held().size() == jobs - waiting, "the counts are wrong");
    must(table.waiting() == waiting && table.ready(naive_.now) == ready, "the counts are wrong");
  }

  // By the time anybody gets an answer, a scheduler that starts from this disk knows it all too.
  void compare_with_disk() const {
    Table again(naive_.rules);
    const auto records = machine_->records();
    read_back(records, [&](Change c) { again.replay(std::move(c)); });
    std::vector<Change> here, there;
    machine_->table.everything([&](const Change& c) { here.push_back(c); });
    again.everything([&](const Change& c) { there.push_back(c); });
    must(here == there, "somebody is told before it is on disk");
  }

  // What was decided is on disk, and the workers hear of it. Mostly.
  void deliver(const Table::Turn& turn) {
    for (const Table::HandOut& out : turn.out) {
      show(name(out.update), "goes to", out.worker, "with ticket", out.ticket);
      must(got_.emplace(out.ticket, ++count_).second, "a ticket was used twice");
      old_.push_back(out.ticket);
      const auto program = std::ranges::find(programs_, out.worker, &Program::id);
      if (program == programs_.end()) continue;
      if (!calm_ && dice_.one_in(10)) {
        ++tally_.trouble.at("a job was lost on its way to the worker");
      } else {
        program->tickets.push_back(out.ticket);
      }
    }
    for (WorkerId id : turn.gone) {
      show(id, "has been quiet for too long");
      const auto program = std::ranges::find(programs_, id, &Program::id);
      if (program != programs_.end()) program->id = 0;
    }
  }

  Dice dice_;
  Tally& tally_;
  const bool show_;
  Naive naive_;
  std::unique_ptr<Machine> machine_;
  std::vector<Program> programs_{4};
  WorkerId old_id_ = 0;         // of a connection that has broken
  std::vector<Ticket> old_;     // every ticket anybody was ever given
  std::map<Ticket, long> got_;  // and when, counted in events
  std::map<Key, long> owed_;    // updates that were handed in and are not finished, and when
  long count_ = 0;
  bool told_ = true;   // false: the power fails before anybody hears
  bool calm_ = false;  // nothing goes wrong any more
};

std::uint64_t setting(const char* name, std::uint64_t otherwise) {
  const char* given = std::getenv(name);
  return given == nullptr ? otherwise : std::strtoull(given, nullptr, 10);
}

template <typename Machine>
void nights(std::uint64_t count) {
  const std::uint64_t first = setting("SIM_FIRST", 0);
  const bool show = setting("SIM_SHOW", 0) != 0;
  Tally tally;
  for (std::uint64_t number = first; number < first + count; ++number) {
    Night<Machine> night(number, tally, show);
    try {
      for (int turn = 0; turn < 100; ++turn) night.trouble();
      night.morning();
    } catch (const std::runtime_error& wrong) {
      FAIL() << "night " << number << ": " << wrong.what()
             << "\nSee it step by step with SIM_FIRST=" << number << " SIM_NIGHTS=1 SIM_SHOW=1";
    }
    ++tally.nights;
  }
  std::cout << tally.nights << " nights, " << tally.turns << " turns, " << tally.handed_out
            << " jobs handed out, " << tally.finished << " finished\n";
  for (const auto& [what, times] : tally.trouble) {
    std::cout << "  " << times << "  " << what << "\n";
    if (count >= 50) EXPECT_GT(times, 0U) << what;
  }
}

TEST(Sim, NightsFullOfTrouble) { nights<InMemory>(setting("SIM_NIGHTS", 3'000)); }

TEST(Sim, TheSameOnARealDisk) { nights<OnDisk>(setting("SIM_NIGHTS_ON_DISK", 8)); }

}  // namespace
}  // namespace feedlag
