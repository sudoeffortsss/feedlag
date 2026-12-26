// Each rule of the table on its own. random_run_test.cc then mixes them all.
#include "table.h"

#include <gtest/gtest.h>

#include <algorithm>
#include <limits>
#include <numeric>
#include <string>
#include <vector>

namespace feedlag {
namespace {

using Names = std::vector<std::string>;

Update up(std::string package, std::int64_t rev = 5) {
  return {.package = std::move(package), .rev = rev, .seq = 1'000 + rev, .seen_at = 1.8e9};
}

// A table with a clock that only moves when told to.
struct Desk {
  explicit Desk(const Rules& rules = {}) : table(rules) { table.wake(now); }

  WorkerId hire(int hands, const std::vector<Ticket>& holding = {}) {
    const WorkerId id = table.arrive("w", holding, now).id;
    table.want(id, hands);
    return id;
  }
  // Time passes and everybody named here keeps saying they are fine.
  Table::Turn pass(Ms ms, const std::vector<WorkerId>& alive = {}) {
    Table::Turn all;
    for (const Ms end = now + ms; now < end;) {
      now = std::min(end, now + 100);
      for (WorkerId id : alive) table.beat(id, now);
      Table::Turn turn = table.tick(now);
      std::ranges::move(turn.out, std::back_inserter(all.out));
      std::ranges::move(turn.gone, std::back_inserter(all.gone));
    }
    return all;
  }
  Table::Turn look() { return table.tick(now); }

  Ms now = 1'800'000'000'000;
  Table table;
};

Names names(const Table::Turn& turn) {
  Names out;
  for (const auto& h : turn.out) out.push_back(h.update.package);
  return out;
}

TEST(Table, AJobIsHandedOutWhenItIsDueAndNotBefore) {
  Desk desk;
  const WorkerId w = desk.hire(8);
  desk.table.put(up("left-pad"), 20'000, desk.now);
  EXPECT_TRUE(desk.pass(19'999, {w}).out.empty());
  const auto turn = desk.pass(1, {w});
  ASSERT_EQ(turn.out.size(), 1U);
  EXPECT_EQ(turn.out[0].worker, w);
  EXPECT_EQ(turn.out[0].update, up("left-pad"));
}

TEST(Table, TheEarliestGoesFirstWhateverOrderTheyCameIn) {
  Desk desk;
  desk.table.put(up("c"), 3'000, desk.now);
  desk.table.put(up("a"), 1'000, desk.now);
  desk.table.put(up("b"), 2'000, desk.now);
  const WorkerId w = desk.hire(8);
  EXPECT_EQ(names(desk.pass(5'000, {w})), (Names{"a", "b", "c"}));
}

TEST(Table, NobodyGetsMoreThanTheyAskedFor) {
  Desk desk;
  for (int n = 0; n < 5; ++n) desk.table.put(up("p" + std::to_string(n)), 0, desk.now);
  const WorkerId w = desk.hire(2);
  EXPECT_EQ(desk.look().out.size(), 2U);
  EXPECT_TRUE(desk.look().out.empty());
  desk.table.want(w, 1);
  EXPECT_EQ(desk.look().out.size(), 1U);
}

TEST(Table, WhoeverAskedFirstIsServedFirst) {
  Desk desk;
  const WorkerId a = desk.hire(1), b = desk.hire(2);
  desk.table.want(a, 1);
  for (int n = 0; n < 4; ++n) desk.table.put(up("p" + std::to_string(n)), 0, desk.now);
  std::vector<WorkerId> got;
  for (const auto& h : desk.look().out) got.push_back(h.worker);
  EXPECT_EQ(got, (std::vector<WorkerId>{a, b, b, a}));
}

TEST(Table, AFinishedJobIsForgotten) {
  Desk desk;
  desk.hire(1);
  desk.table.put(up("a"), 0, desk.now);
  const Ticket ticket = desk.look().out.at(0).ticket;
  EXPECT_TRUE(desk.table.done(ticket, desk.now));
  EXPECT_EQ(desk.table.size(), 0U);
  EXPECT_FALSE(desk.table.done(ticket, desk.now));
}

TEST(Table, AJobPutBackComesAgainWhenItsWaitIsOver) {
  Desk desk;
  const WorkerId w = desk.hire(2);
  desk.table.put(up("a"), 0, desk.now);
  const Ticket first = desk.look().out.at(0).ticket;
  EXPECT_TRUE(desk.table.later(first, 5'000, desk.now));
  EXPECT_TRUE(desk.pass(4'900, {w}).out.empty());
  const auto turn = desk.pass(100, {w});
  ASSERT_EQ(turn.out.size(), 1U);
  EXPECT_NE(turn.out[0].ticket, first);
}

TEST(Table, AQuietWorkerLosesItsJobAndItsLateAnswerDoesNotCount) {
  Desk desk;
  const WorkerId a = desk.hire(1), b = desk.hire(1);
  desk.table.put(up("a"), 0, desk.now);
  const auto first = desk.look().out.at(0);
  ASSERT_EQ(first.worker, a);

  EXPECT_TRUE(desk.pass(9'900, {b}).out.empty());
  const auto turn = desk.pass(100, {b});
  EXPECT_EQ(turn.gone, std::vector{a});
  ASSERT_EQ(turn.out.size(), 1U);
  EXPECT_EQ(turn.out[0].worker, b);

  // a wakes up and says it is finished.
  EXPECT_FALSE(desk.table.done(first.ticket, desk.now));
  EXPECT_FALSE(desk.table.later(first.ticket, 0, desk.now));
  EXPECT_EQ(desk.table.size(), 1U);
  EXPECT_TRUE(desk.table.done(turn.out[0].ticket, desk.now));
}

TEST(Table, AWorkerThatIsAliveCannotKeepAJobForeverEither) {
  Desk desk;
  const WorkerId w = desk.hire(2);
  desk.table.put(up("a"), 0, desk.now);
  const Ticket first = desk.look().out.at(0).ticket;
  EXPECT_TRUE(desk.pass(179'900, {w}).out.empty());
  EXPECT_EQ(desk.pass(100, {w}).out.size(), 1U);
  EXPECT_FALSE(desk.table.done(first, desk.now));
}

TEST(Table, ABrokenConnectionIsNotADeath) {
  Desk desk;
  const WorkerId a = desk.hire(3);
  desk.table.put(up("a"), 0, desk.now);
  const Ticket ticket = desk.look().out.at(0).ticket;
  desk.table.hang_up(a);
  desk.table.put(up("b"), 0, desk.now);
  EXPECT_TRUE(desk.look().out.empty()) << "there is nobody left to hand it to";
  desk.pass(5'000);

  const auto back = desk.table.arrive("w", {ticket}, desk.now);
  EXPECT_TRUE(back.lost.empty());
  desk.pass(60'000, {back.id});
  EXPECT_TRUE(desk.table.done(ticket, desk.now)) << "it was never taken away";
}

TEST(Table, AWorkerIsToldWhichTicketsAreNoLongerItsOwn) {
  Desk desk;
  const WorkerId a = desk.hire(2);
  desk.table.put(up("a"), 0, desk.now);
  const Ticket ticket = desk.look().out.at(0).ticket;
  desk.table.hang_up(a);
  desk.pass(10'000);
  EXPECT_EQ(desk.table.arrive("w", {ticket, 77}, desk.now).lost, (std::vector<Ticket>{ticket, 77}));
}

// The job was sent, the connection broke, and the job never arrived. The worker cannot know about
// it, and its new connection must not keep it alive.
TEST(Table, AJobLostOnTheWayComesBack) {
  Desk desk;
  const WorkerId a = desk.hire(1);
  desk.table.put(up("a"), 0, desk.now);
  ASSERT_EQ(desk.look().out.size(), 1U);
  desk.table.hang_up(a);
  const WorkerId again = desk.hire(1);
  EXPECT_EQ(names(desk.pass(10'000, {again})), Names{"a"});
}

TEST(Table, HandingInTheSameUpdateTwiceMakesOneJob) {
  Desk desk;
  desk.hire(8);
  EXPECT_TRUE(desk.table.put(up("a"), 0, desk.now));
  EXPECT_FALSE(desk.table.put(up("a"), 0, desk.now));
  EXPECT_TRUE(desk.table.put(up("a", 6), 0, desk.now)) << "another revision is another job";
  EXPECT_EQ(desk.look().out.size(), 2U);
}

TEST(Table, HandedInAgainTheEarlierTimeCounts) {
  Desk desk;
  const WorkerId w = desk.hire(8);
  desk.table.put(up("a"), 9'000, desk.now);
  desk.table.put(up("a"), 2'000, desk.now);
  desk.table.put(up("a"), 5'000, desk.now);
  EXPECT_TRUE(desk.pass(1'900, {w}).out.empty());
  EXPECT_EQ(names(desk.pass(100, {w})), Names{"a"});
  EXPECT_TRUE(desk.pass(9'000, {w}).out.empty()) << "it is still only one job";
}

// A person puts a parked update back at the very moment a worker is about to call it finished.
TEST(Table, HandedInAgainWhileSomeoneHasItMeansOneMoreLook) {
  Desk desk;
  const WorkerId w = desk.hire(8);
  desk.table.put(up("a"), 0, desk.now);
  const Ticket first = desk.look().out.at(0).ticket;
  EXPECT_FALSE(desk.table.put(up("a"), 2'000, desk.now));
  EXPECT_TRUE(desk.look().out.empty());
  EXPECT_TRUE(desk.table.done(first, desk.now));
  EXPECT_TRUE(desk.pass(1'900, {w}).out.empty());
  const auto turn = desk.pass(100, {w});
  ASSERT_EQ(names(turn), Names{"a"});
  EXPECT_TRUE(desk.table.done(turn.out[0].ticket, desk.now));
  EXPECT_EQ(desk.table.size(), 0U) << "once more, not forever";
}

TEST(Table, WhenNpmWantsABreakNobodyGetsAnything) {
  Desk desk;
  const WorkerId w = desk.hire(8);
  desk.table.put(up("a"), 0, desk.now);
  desk.table.pause(60'000, desk.now);
  EXPECT_TRUE(desk.pass(59'900, {w}).out.empty());
  desk.table.pause(1'000, desk.now);  // a shorter one does not cut the longer one short
  EXPECT_TRUE(desk.pass(900, {w}).out.empty());
  EXPECT_EQ(desk.pass(100, {w}).out.size(), 1U);
}

TEST(Table, NpmCannotStopUsForAYear) {
  Desk desk;
  const WorkerId w = desk.hire(8);
  desk.table.put(up("a"), 0, desk.now);
  desk.table.pause(365LL * 86'400'000, desk.now);
  EXPECT_EQ(desk.pass(900'000, {w}).out.size(), 1U);
}

TEST(Table, NeverMoreThanSoManyASecond) {
  Desk desk({.gap = 200});  // five a second
  const WorkerId w = desk.hire(1'000);
  for (int n = 0; n < 500; ++n) desk.table.put(up("p" + std::to_string(n)), 0, desk.now);
  std::vector<std::size_t> ticks;  // how many went out in each tenth of a second
  const auto watch = [&](Ms ms) {
    for (const Ms end = desk.now + ms; desk.now < end;) {
      ticks.push_back(desk.pass(100, {w}).out.size());
    }
    return std::accumulate(ticks.begin(), ticks.end(), std::size_t{0});
  };
  const std::size_t before = watch(10'000);
  EXPECT_TRUE(before == 50 || before == 51) << before;
  desk.table.pause(30'000, desk.now);
  EXPECT_EQ(watch(29'900), before);
  const std::size_t after = watch(10'100) - before;
  EXPECT_TRUE(after == 50 || after == 51) << after;
  for (auto second = ticks.begin(); second + 10 <= ticks.end(); ++second) {
    ASSERT_LE(std::accumulate(second, second + 10, std::size_t{0}), 6U)
        << "neither a full table nor the end of a break is a reason for a burst";
  }
}

TEST(Table, AnAbsurdWaitIsCutToAYear) {
  Desk desk;
  desk.table.put(up("a"), std::numeric_limits<Ms>::max(), desk.now);
  desk.hire(1);
  desk.now += 365LL * 86'400'000;
  EXPECT_EQ(names(desk.look()), Names{"a"});
  desk.table.put(up("b"), std::numeric_limits<Ms>::min(), desk.now);
  desk.hire(1);
  EXPECT_EQ(names(desk.look()), Names{"b"});
}

// The scheduler itself was frozen. When it wakes up everybody seems to have been quiet for a
// minute, but their messages are only waiting to be read.
TEST(Table, OurOwnSleepIsNotHeldAgainstTheWorkers) {
  Desk desk;
  const WorkerId w = desk.hire(1);
  desk.table.put(up("a"), 0, desk.now);
  const Ticket ticket = desk.look().out.at(0).ticket;
  desk.now += 60'000;
  EXPECT_TRUE(desk.look().gone.empty());
  desk.now += 100;
  desk.table.beat(w, desk.now);
  EXPECT_TRUE(desk.look().gone.empty());
  EXPECT_TRUE(desk.table.done(ticket, desk.now));
  EXPECT_EQ(desk.pass(10'000).gone, std::vector{w}) << "but it still has to say something";
}

TEST(Table, NextSaysWhenToLookAgain) {
  Desk desk;
  const Ms start = desk.now;
  EXPECT_EQ(desk.table.next(), start + 1'250) << "often enough to notice when we were asleep";
  desk.table.put(up("a"), 400, desk.now);
  EXPECT_EQ(desk.table.next(), start + 1'250) << "due sooner, but there is nobody to give it to";
  const WorkerId w = desk.hire(1);
  EXPECT_EQ(desk.table.next(), start + 400);
  desk.table.pause(600, desk.now);
  EXPECT_EQ(desk.table.next(), start + 600);
  EXPECT_EQ(desk.pass(600, {w}).out.size(), 1U);
  desk.pass(8'800);
  EXPECT_EQ(desk.table.next(), start + 600 + 10'000) << "when the worker will have been quiet";
}

TEST(Table, TheCountsAreExact) {
  Desk desk;
  desk.table.put(up("a"), 0, desk.now);
  desk.table.put(up("b"), 0, desk.now);
  desk.table.put(up("c"), 5'000, desk.now);
  desk.hire(1);
  desk.look();
  EXPECT_EQ(desk.table.ready(desk.now), 1U);
  EXPECT_EQ(desk.table.waiting(), 2U);
  EXPECT_EQ(desk.table.held().size(), 1U);
  EXPECT_EQ(desk.table.size(), 3U);
}

// Restarts

// Everything a table did, read back by a new one, gives the same table.
std::vector<Change> all_of(const Table& table) {
  std::vector<Change> out;
  table.everything([&](const Change& c) { out.push_back(c); });
  return out;
}

TEST(Table, ReadingTheChangesBackGivesTheSameTable) {
  Desk desk;
  std::vector<Change> log;
  const auto keep = [&] { std::ranges::move(desk.table.take_changes(), std::back_inserter(log)); };
  const WorkerId w = desk.hire(3);
  for (int n = 0; n < 6; ++n) desk.table.put(up("p" + std::to_string(n), n + 1), n * 100, desk.now);
  const auto turn = desk.pass(300, {w});
  desk.table.done(turn.out.at(0).ticket, desk.now);
  desk.table.later(turn.out.at(1).ticket, 9'000, desk.now);
  desk.table.put(up("p2", 3), 50, desk.now);
  desk.table.pause(1'000, desk.now);
  desk.table.put(up("new"), 0, desk.now);
  keep();

  Table again{Rules{}};
  for (const Change& c : log) again.replay(c);
  EXPECT_EQ(all_of(again), all_of(desk.table));

  Table shorter{Rules{}};
  for (const Change& c : all_of(desk.table)) shorter.replay(c);
  EXPECT_EQ(all_of(shorter), all_of(desk.table));
}

TEST(Table, AfterARestartAWorkerCanKeepWhatItHad) {
  Desk before;
  const WorkerId a = before.hire(2);
  before.table.put(up("a"), 0, before.now);
  before.table.put(up("b"), 0, before.now);
  const auto turn = before.pass(100, {a});
  ASSERT_EQ(turn.out.size(), 2U);

  Table after{Rules{}};
  for (const Change& c : before.table.take_changes()) after.replay(c);
  Ms now = before.now + 2'000;
  after.wake(now);
  const auto back = after.arrive("w", {turn.out[0].ticket}, now);  // it never got the other one
  EXPECT_TRUE(back.lost.empty());
  after.want(back.id, 1);
  Names handed;
  for (const Ms end = now + 30'000; now < end; now += 100) {
    after.beat(back.id, now);
    for (const auto& h : after.tick(now).out) {
      handed.push_back(h.update.package);
      EXPECT_GT(h.ticket, turn.out[1].ticket);
    }
  }
  EXPECT_EQ(handed, Names{"b"}) << "the one nobody claimed, and only that one";
  EXPECT_TRUE(after.done(turn.out[0].ticket, now));
}

TEST(Table, NoTicketIsEverUsedTwice) {
  Desk first;
  first.hire(1'000);
  for (int n = 0; n < 1'000; ++n) first.table.put(up("p" + std::to_string(n)), 0, first.now);
  const Ticket last = first.look().out.back().ticket;

  // Even one that has lost its journal, a millisecond later, starts beyond all of them. Otherwise
  // an old worker could finish a job that was never its own.
  Table second{Rules{}};
  second.wake(first.now + 1);
  second.put(up("a"), 0, first.now + 1);
  second.want(second.arrive("w", {}, first.now + 1).id, 1);
  EXPECT_GT(second.tick(first.now + 1).out.at(0).ticket, last);
  EXPECT_FALSE(second.done(last, first.now + 1));
}

TEST(Table, ARestartIsNoReasonForABurst) {
  Desk first;
  for (int n = 0; n < 50; ++n) first.table.put(up("p" + std::to_string(n)), 0, first.now);
  Table second{{.gap = 200}};
  for (const Change& c : first.table.take_changes()) second.replay(c);
  second.wake(first.now);
  second.want(second.arrive("w", {}, first.now).id, 50);
  EXPECT_EQ(second.tick(first.now).out.size(), 1U);
}

TEST(Change, GoesThroughBytesUnharmed) {
  const std::vector<Change> all = {
      {.kind = Change::kPut, .slot = 9, .at = -1, .ticket = 3, .update = up("@scope/name", 7)},
      {.kind = Change::kWait, .slot = 9, .at = 5},
      {.kind = Change::kOut, .slot = 9, .ticket = ~0ULL},
      {.kind = Change::kAgain, .slot = 9, .at = 6},
      {.kind = Change::kDone, .slot = 9},
      {.kind = Change::kPause, .at = 1LL << 60},
  };
  std::string bytes;
  for (const Change& c : all) encode(c, bytes);
  std::string_view in = bytes;
  for (const Change& c : all) {
    Change got;
    ASSERT_TRUE(decode(in, got));
    EXPECT_EQ(got, c);
  }
  EXPECT_TRUE(in.empty());
}

TEST(Change, CutOffAnywhereIsNoticed) {
  std::string bytes;
  encode({.kind = Change::kPut, .slot = 1, .at = 2, .update = up("left-pad")}, bytes);
  for (std::size_t n = 0; n < bytes.size(); ++n) {
    std::string_view in(bytes.data(), n);
    Change got;
    EXPECT_FALSE(decode(in, got)) << n << " bytes";
  }
  const std::string unknown_kind(bytes.size(), '\x63');
  std::string_view in = unknown_kind;
  Change got;
  EXPECT_FALSE(decode(in, got));
}

}  // namespace
}  // namespace feedlag
