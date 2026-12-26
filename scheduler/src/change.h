// What can happen to a job, as it is written in the journal.
//
// The table changes only by applying one of these. Reading the journal back applies the same ones
// in the same order, so a restart cannot end up with rules of its own.
#pragma once

#include <cstdint>
#include <string>
#include <string_view>

namespace feedlag {

using Ms = std::int64_t;     // milliseconds. As a moment: since 1970, on the scheduler's own clock
using Slot = std::uint32_t;  // where a job sits in the table
using Ticket = std::uint64_t;  // one hand-out of one job. No number is ever used twice

// One line of npm's feed: this package is now at this revision.
struct Update {
  std::string package;
  std::int64_t rev = 0;
  std::int64_t seq = 0;
  double seen_at = 0;
  bool deleted = false;

  friend bool operator==(const Update&, const Update&) = default;
};

struct Change {
  enum Kind : std::uint8_t {
    kPut = 1,  // a new job in `slot`, due `at`. `ticket`: who has it, 0 for nobody
    kWait,     // nobody has it, and it is due `at`
    kOut,      // handed out under `ticket`
    kAgain,    // handed in again while a worker has it: look once more, due `at`
    kDone,     // finished, the slot is free
    kPause,    // nobody asks npm anything before `at`
  };

  Kind kind = kDone;
  Slot slot = 0;
  Ms at = 0;
  Ticket ticket = 0;
  Update update;  // only for kPut

  friend bool operator==(const Change&, const Change&) = default;
};

void encode(const Change& change, std::string& out);

// Takes one change off the front of `in`. False if the bytes make no sense.
bool decode(std::string_view& in, Change& change);

// Says why and ends the program at once. For when going on could break a promise. Dying is safe:
// the next start reads the journal.
[[noreturn]] void give_up(const std::string& why);

}  // namespace feedlag
