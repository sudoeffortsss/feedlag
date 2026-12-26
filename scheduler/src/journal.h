// The file every change is written to before anybody hears about it.
//
// The first line says what kind of file it is. After that, each write is one record: a mark, a
// checksum, its length, the time, and the changes. The next record is written only once this one is
// safely on disk. So after a crash only the very last record can be half there, and what it said
// was never promised to anybody. It is cut off.
#pragma once

#include <cstddef>
#include <functional>
#include <string>
#include <string_view>
#include <vector>

#include "change.h"
#include "table.h"

namespace feedlag {

std::string seal(const std::vector<Change>& changes, Ms now);

struct Found {
  std::size_t good = 0;     // the records up to this byte are whole
  std::size_t changes = 0;  // how many changes they hold
  Ms last = 0;              // when the last of them was written
  bool damaged = false;     // whole records follow the bad one. A crash cannot do that
};
Found read_back(std::string_view bytes, const std::function<void(Change)>& each);

class Journal {
 public:
  static constexpr std::string_view kTitle = "feedlag journal 2\n";

  // Opens the file, or makes a new one, and hands every change in it to `each`, oldest first.
  Journal(std::string path, const std::function<void(Change)>& each);
  ~Journal();
  Journal(const Journal&) = delete;
  Journal& operator=(const Journal&) = delete;

  void write(const std::vector<Change>& changes, Ms now);  // comes back when it is on disk

  // Replaces the file by the shortest one that says the same. A crash halfway leaves the old one.
  void start_over(const Table& table, Ms now);

  std::size_t bytes() const { return bytes_; }
  std::size_t changes() const { return changes_; }
  std::size_t cut_off() const { return cut_off_; }  // bytes of a half-written record at the end
  Ms last() const { return last_; }                 // when the last record we found was written

 private:
  int open_file(const std::string& path, int flags) const;
  void append(std::string_view bytes);
  void to_disk(int file) const;
  void folder_to_disk() const;
  [[noreturn]] void trouble(const std::string& what) const;

  const std::string path_;
  int lock_ = -1, file_ = -1;
  std::size_t bytes_ = 0, changes_ = 0, cut_off_ = 0;
  Ms last_ = 0;
};

}  // namespace feedlag
