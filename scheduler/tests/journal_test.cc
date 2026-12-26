// What the journal promises: everything written is there again after a crash, a half-written end is
// cut off, and anything stranger than that stops the program instead of being guessed at.
#include "journal.h"

#include <dlfcn.h>
#include <fcntl.h>
#include <gtest/gtest.h>
#include <sys/resource.h>
#include <unistd.h>

#include <cerrno>
#include <chrono>
#include <csignal>
#include <cstdarg>
#include <fstream>
#include <iterator>
#include <string>
#include <vector>

#include "folder.h"

namespace {

int flushes = 0;      // how often the disk was asked to save everything
int flush_error = 0;  // what the next ones fail with, 0 for not at all

int flush(int (*really)(int), int file) {
  ++flushes;
  if (flush_error == 0) return really(file);
  errno = flush_error;
  return -1;
}

}  // namespace

// In this program these two take the place of the system's own, so that a flush can be made to
// fail.
extern "C" int fsync(int file) {
  static const auto really = reinterpret_cast<int (*)(int)>(dlsym(RTLD_NEXT, "fsync"));
#ifdef F_FULLFSYNC
  return really(file);  // on a Mac this is only the way out, and it works
#else
  return flush(really, file);
#endif
}

#ifdef F_FULLFSYNC
extern "C" int fcntl(int file, int command, ...) {
  static const auto really = reinterpret_cast<int (*)(int, int, ...)>(dlsym(RTLD_NEXT, "fcntl"));
  if (command == F_FULLFSYNC) return flush([](int f) { return really(f, F_FULLFSYNC); }, file);
  va_list more;
  va_start(more, command);
  void* argument = va_arg(more, void*);
  va_end(more);
  return really(file, command, argument);
}
#endif

namespace feedlag {
namespace {

using testing::ExitedWithCode;

std::string contents(const std::string& path) {
  std::ifstream in(path, std::ios::binary);
  return {std::istreambuf_iterator<char>(in), {}};
}

void overwrite(const std::string& path, const std::string& bytes) {
  std::ofstream(path, std::ios::binary | std::ios::trunc) << bytes;
}

Change put(Slot slot, const std::string& package) {
  return {.kind = Change::kPut, .slot = slot, .at = 5, .update = {.package = package, .rev = 7}};
}

struct Opened {
  explicit Opened(const std::string& path)
      : journal(path, [this](Change c) { changes.push_back(std::move(c)); }) {}
  std::vector<Change> changes;
  Journal journal;
};

TEST(Journal, WhatWasWrittenIsThereAgain) {
  Folder folder;
  const std::vector<Change> first = {put(0, "a"), put(1, "@scope/b")}, second = {put(2, "c")};
  {
    Opened fresh(folder.journal());
    EXPECT_TRUE(fresh.changes.empty());
    fresh.journal.write(first, 1'000);
    fresh.journal.write({}, 1'001);
    fresh.journal.write(second, 1'002);
  }
  Opened again(folder.journal());
  EXPECT_EQ(again.changes, (std::vector<Change>{first[0], first[1], second[0]}));
  EXPECT_EQ(again.journal.last(), 1'002);
  EXPECT_EQ(again.journal.cut_off(), 0U);
  EXPECT_EQ(again.journal.bytes(), contents(folder.journal()).size());
}

TEST(Journal, AHalfWrittenEndIsCutOffWhereverItStops) {
  const std::string whole = seal({put(0, "a")}, 1) + seal({put(1, "b")}, 2);
  const std::string last = seal({put(2, "c"), put(3, "d")}, 3);
  for (std::size_t cut = 0; cut < last.size(); ++cut) {
    std::vector<Change> got;
    const std::string bytes = whole + last.substr(0, cut);
    const Found found = read_back(bytes, [&](Change c) { got.push_back(std::move(c)); });
    EXPECT_EQ(got, (std::vector<Change>{put(0, "a"), put(1, "b")})) << cut;
    EXPECT_EQ(found.good, whole.size()) << cut;
    EXPECT_FALSE(found.damaged) << cut;
  }
}

// After a power cut the file can already be longer while some of its blocks were never written.
TEST(Journal, AnEndWithHolesIsCutOffToo) {
  const std::string whole = seal({put(0, "a")}, 1);
  std::vector<Change> many;
  for (Slot n = 1; n < 400; ++n) many.push_back(put(n, "package-" + std::to_string(n)));
  const std::string last = seal(many, 2);
  ASSERT_GT(last.size(), 5 * 4'096U);
  for (std::size_t hole = 0; hole < last.size(); hole += 4'096) {
    std::string bytes = whole + last;
    const std::size_t length = std::min<std::size_t>(4'096, last.size() - hole);
    std::fill_n(bytes.begin() + static_cast<std::ptrdiff_t>(whole.size() + hole), length, '\0');
    const Found found = read_back(bytes, [](const Change&) {});
    EXPECT_EQ(found.good, whole.size()) << hole;
    EXPECT_FALSE(found.damaged) << hole;
  }
}

TEST(Journal, GoesOnAfterACut) {
  Folder folder;
  Opened(folder.journal()).journal.write({put(0, "a")}, 1);
  const std::string good = contents(folder.journal());
  overwrite(folder.journal(), good + seal({put(1, "b")}, 2).substr(0, 30));
  {
    Opened second(folder.journal());
    EXPECT_EQ(second.journal.cut_off(), 30U);
    second.journal.write({put(1, "c")}, 3);
  }
  EXPECT_EQ(Opened(folder.journal()).changes, (std::vector<Change>{put(0, "a"), put(1, "c")}));
}

// One flipped bit, anywhere before the last record. A crash cannot do that, so the jobs after it
// were promised to somebody. Dropping them without a word would be the worst answer.
TEST(JournalDeathTest, DamageInTheMiddleStopsTheProgram) {
  const std::string first = seal({put(0, "a")}, 1), second = seal({put(1, "b")}, 2);
  for (std::size_t at = 0; at < first.size(); ++at) {
    std::string bytes = first + second;
    bytes[at] = static_cast<char>(bytes[at] ^ 0x10);
    const Found found = read_back(bytes, [](const Change&) {});
    EXPECT_TRUE(found.damaged) << at;
    EXPECT_EQ(found.good, 0U) << at;
  }
  Folder folder;
  std::string bytes = std::string(Journal::kTitle) + first + second;
  bytes[40] = static_cast<char>(bytes[40] ^ 1);
  overwrite(folder.journal(), bytes);
  EXPECT_EXIT(Opened{folder.journal()}, ExitedWithCode(1), "damaged at byte 18");
  EXPECT_EQ(contents(folder.journal()), bytes)
      << "and it is left as it was, for somebody to look at";
}

TEST(Journal, WhatFollowsADamagedRecordIsRecognisedWhateverItsClockSaid) {
  constexpr Ms kNow = 1'800'000'000'000, kFiftyYears = 50 * 365 * 86'400'000LL;
  std::string bad = seal({put(0, "a")}, kNow);
  bad.back() = static_cast<char>(bad.back() ^ 1);
  for (const Ms now : {Ms{0}, kNow - kFiftyYears, kNow, kNow + kFiftyYears}) {
    EXPECT_TRUE(read_back(bad + seal({put(1, "b")}, now), [](const Change&) {}).damaged) << now;
  }
}

// Looking for something good behind the break once took a checksum for every byte of it. With this
// many updates in one record that was a minute.
TEST(Journal, ABigHalfWrittenRecordIsNoReasonToWait) {
  std::vector<Change> many;
  for (Slot n = 0; n < 200'000; ++n) many.push_back(put(n, "package-" + std::to_string(n)));
  const std::string last = seal(many, 2);
  const auto started = std::chrono::steady_clock::now();
  const Found found = read_back(last.substr(0, last.size() - 1), [](const Change&) {});
  EXPECT_LT(std::chrono::steady_clock::now() - started, std::chrono::seconds(10));
  EXPECT_EQ(found.good, 0U);
  EXPECT_FALSE(found.damaged);
}

// Somebody gives it the wrong file. Everything in there looks like one half-written record.
TEST(JournalDeathTest, AFileOfSomebodyElseIsLeftAlone) {
  Folder folder;
  for (const std::string bytes : {"dear diary", "feedlag journal 1\n", "x"}) {
    overwrite(folder.journal(), bytes);
    EXPECT_EXIT(Opened{folder.journal()}, ExitedWithCode(1), "is not a journal");
    EXPECT_EQ(contents(folder.journal()), bytes);
  }
}

TEST(Journal, EvenTheTitleCanBeHalfWritten) {
  Folder folder;
  overwrite(folder.journal(), "feedlag jou");
  Opened(folder.journal()).journal.write({put(0, "a")}, 1);
  EXPECT_EQ(Opened(folder.journal()).changes, std::vector{put(0, "a")});
}

TEST(JournalDeathTest, OnlyOneSchedulerPerJournal) {
  Folder folder;
  const Opened first(folder.journal());
  EXPECT_EXIT(Opened{folder.journal()}, ExitedWithCode(1), "another scheduler is using");
}

TEST(JournalDeathTest, AFullDiskStopsTheProgramAndNothingWrittenBeforeIsLost) {
  Folder folder;
  const auto fill_up = [&] {
    std::signal(SIGXFSZ, SIG_IGN);
    const rlimit limit{.rlim_cur = 1'000, .rlim_max = 1'000};
    setrlimit(RLIMIT_FSIZE, &limit);  // this process may not write files longer than that
    Opened journal(folder.journal());
    for (Slot n = 0;; ++n) {
      journal.journal.write({put(n, "a")}, n + 1);
      overwrite(folder.name + "/promised", std::to_string(n + 1));
    }
  };
  EXPECT_EXIT(fill_up(), ExitedWithCode(1), "cannot write");
  const Opened after(folder.journal());
  EXPECT_EQ(std::to_string(after.changes.size()), contents(folder.name + "/promised"));
  EXPECT_GT(after.journal.cut_off(), 0U);
}

TEST(Journal, EveryWriteIsFollowedByAFlush) {
  Folder folder;
  Opened opened(folder.journal());
  for (Slot n = 0; n < 3; ++n) {
    const int before = flushes;
    opened.journal.write({put(n, "a")}, n + 1);
    EXPECT_EQ(flushes, before + 1);
  }
}

// A flush that failed cannot be made good by another one. The system may have thrown away what it
// could not save, and the second one then has nothing to complain about.
TEST(JournalDeathTest, AFailedFlushStopsTheProgram) {
  Folder folder;
  Opened opened(folder.journal());
  EXPECT_EXIT(
      {
        flush_error = EIO;
        opened.journal.write({put(0, "a")}, 1);
      },
      ExitedWithCode(1), "cannot save .*: Input/output error");
}

#ifdef F_FULLFSYNC
TEST(Journal, ADiskWithoutTheFullFlushGetsThePlainOne) {
  Folder folder;
  for (const int error : {ENOTSUP, ENOTTY}) {
    flush_error = error;
    Opened(folder.journal()).journal.write({put(static_cast<Slot>(error), "a")}, error);
    flush_error = 0;
  }
  EXPECT_EQ(Opened(folder.journal()).changes.size(), 2U);
}
#endif

TEST(Journal, StartingOverKeepsTheTableAndDropsTheHistory) {
  Folder folder;
  std::vector<Change> before, after;
  {
    Table table{Rules{}};
    table.wake(1'000);
    Opened opened(folder.journal());
    for (Ms now = 1'000; now < 1'400; ++now) {
      table.put({.package = "p" + std::to_string(now), .rev = 1}, 60'000, now);
      table.put({.package = "short-lived", .rev = now}, 0, now);
      table.want(table.arrive("w", {}, now).id, 1);
      table.done(table.tick(now).out.at(0).ticket, now);
      opened.journal.write(table.take_changes(), now);
    }
    table.everything([&](const Change& c) { before.push_back(c); });
    const std::size_t bytes = opened.journal.bytes();
    overwrite(folder.journal() + ".new", "left behind by a crash halfway through an earlier try");
    opened.journal.start_over(table, 1'500);
    EXPECT_LT(opened.journal.bytes(), bytes / 3);
    EXPECT_EQ(opened.journal.bytes(), contents(folder.journal()).size());

    table.put({.package = "afterwards", .rev = 1}, 0, 1'600);
    before.push_back(table.take_changes().at(0));
    opened.journal.write({before.back()}, 1'600);
  }
  EXPECT_EQ(Opened(folder.journal()).changes, before);
}

}  // namespace
}  // namespace feedlag
