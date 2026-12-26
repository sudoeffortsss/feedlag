// The thread that owns the table, with real threads around it and a real file under it.
#include "loop.h"

#include <gtest/gtest.h>
#include <unistd.h>

#include <atomic>
#include <filesystem>
#include <fstream>
#include <future>
#include <iterator>
#include <string>
#include <thread>
#include <vector>

namespace feedlag {
namespace {

struct Running {
  explicit Running(std::size_t slack = 1'000'000, const Rules& rules = {})
      : folder([] {
          std::string name = testing::TempDir() + "loop-XXXXXX";
          return std::string(mkdtemp(name.data()));
        }()),
        table(rules),
        journal(folder + "/journal", [](const Change&) {}),
        loop(table, journal, 1'000'000, slack) {
    table.wake(1'000'000);
    thread = std::thread(
        [this] { loop.run([this](const Table::Turn& turn) { handed_out += turn.out.size(); }); });
  }
  ~Running() {
    stop();
    std::filesystem::remove_all(folder);
  }
  void stop() {
    if (!thread.joinable()) return;
    loop.stop();
    thread.join();
  }
  // Runs on the loop's thread. Comes back when the answer has gone out.
  void ask(const std::function<void(Table&, Ms)>& what) {
    std::promise<void> answered;
    loop.post([&](Table& t, Ms now) -> Loop::Answer {
      what(t, now);
      return [&] { answered.set_value(); };
    });
    answered.get_future().wait();
  }
  std::vector<Change> on_disk() const {
    std::ifstream in(folder + "/journal", std::ios::binary);
    const std::string bytes{std::istreambuf_iterator<char>(in), {}};
    std::vector<Change> changes;
    read_back(bytes, [&](Change c) { changes.push_back(std::move(c)); });
    return changes;
  }

  const std::string folder;
  Table table;
  Journal journal;
  Loop loop;
  std::atomic<std::size_t> handed_out = 0;
  std::thread thread;
};

TEST(Loop, NobodyIsAnsweredBeforeItIsOnDisk) {
  Running running;
  for (int n = 0; n < 20; ++n) {
    std::promise<std::vector<Change>> seen;
    running.loop.post([&](Table& table, Ms now) -> Loop::Answer {
      table.put({.package = "p" + std::to_string(n), .rev = 1}, 0, now);
      return [&] { seen.set_value(running.on_disk()); };
    });
    const std::vector<Change> changes = seen.get_future().get();
    ASSERT_EQ(changes.size(), static_cast<std::size_t>(n) + 1);
    EXPECT_EQ(changes.back().update.package, "p" + std::to_string(n));
  }
}

TEST(Loop, ManyThreadsAtOnce) {
  Running running;
  running.ask([](Table& table, Ms now) { table.want(table.arrive("w", {}, now).id, 1'000); });
  std::vector<std::thread> threads;
  for (int t = 0; t < 8; ++t) {
    threads.emplace_back([&, t] {
      for (int n = 0; n < 50; ++n) {
        running.ask([&](Table& table, Ms now) {
          table.put({.package = std::to_string(t) + "/" + std::to_string(n), .rev = 1}, 0, now);
        });
      }
    });
  }
  for (std::thread& thread : threads) thread.join();
  running.stop();
  EXPECT_EQ(running.handed_out, 400U);
  EXPECT_EQ(running.table.held().size(), 400U);
}

TEST(Loop, WakesUpByItselfWhenSomethingIsDue) {
  Running running;
  running.ask([](Table& table, Ms now) {
    table.want(table.arrive("w", {}, now).id, 1);
    table.put({.package = "a", .rev = 1}, 50, now);
  });
  EXPECT_EQ(running.handed_out, 0U);
  while (running.handed_out == 0) std::this_thread::sleep_for(std::chrono::milliseconds(1));
}

TEST(Loop, TheJournalDoesNotGrowForever) {
  Running running(/*slack=*/50);
  for (int n = 0; n < 300; ++n) {
    running.ask([&](Table& table, Ms now) {
      table.want(table.arrive("w", {}, now).id, 1);
      table.put({.package = "a", .rev = n}, 0, now);
    });
    running.ask([&](Table& table, Ms now) { table.done(table.held().begin()->first, now); });
  }
  running.ask([](Table& table, Ms now) { table.put({.package = "last", .rev = 1}, 0, now); });
  running.stop();
  EXPECT_LE(running.journal.changes(), 60U) << "300 jobs came and went, that is 900 changes";
  EXPECT_EQ(running.on_disk().size(), running.journal.changes());
  EXPECT_EQ(running.on_disk().back().update.package, "last");
}

}  // namespace
}  // namespace feedlag
