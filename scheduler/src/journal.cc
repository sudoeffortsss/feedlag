#include "journal.h"

#include <fcntl.h>
#include <sys/file.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

#include <cerrno>
#include <cstring>
#include <filesystem>
#include <utility>

#include "absl/crc/crc32c.h"

namespace feedlag {
namespace {

struct Head {
  std::uint32_t sum;     // over everything after it
  std::uint32_t length;  // of the changes
  Ms now;
};
static_assert(sizeof(Head) == 16);

std::uint32_t checksum(std::string_view record) {
  return static_cast<std::uint32_t>(absl::ComputeCrc32c(record.substr(sizeof(Head::sum))));
}

// The whole record at the front of `in`, or nothing.
std::string_view whole(std::string_view in) {
  Head head;
  if (in.size() < sizeof head) return {};
  std::memcpy(&head, in.data(), sizeof head);
  if (in.size() - sizeof head < head.length) return {};
  const std::string_view record = in.substr(0, sizeof head + head.length);
  return checksum(record) == head.sum ? record : std::string_view{};
}

}  // namespace

std::string seal(const std::vector<Change>& changes, Ms now) {
  std::string record(sizeof(Head), '\0');
  for (const Change& change : changes) encode(change, record);
  Head head{
      .sum = 0, .length = static_cast<std::uint32_t>(record.size() - sizeof(Head)), .now = now};
  std::memcpy(record.data(), &head, sizeof head);
  head.sum = checksum(record);
  std::memcpy(record.data(), &head, sizeof head);
  return record;
}

Found read_back(std::string_view bytes, const std::function<void(Change)>& each) {
  Found found;
  for (;;) {
    const std::string_view record = whole(bytes.substr(found.good));
    if (record.empty()) break;
    std::memcpy(&found.last, record.data() + offsetof(Head, now), sizeof found.last);
    for (std::string_view rest = record.substr(sizeof(Head)); !rest.empty(); ++found.changes) {
      Change change;
      if (!decode(rest, change)) give_up("the journal was written by another version");
      each(std::move(change));
    }
    found.good += record.size();
  }
  for (std::size_t at = found.good + 1; at < bytes.size() && !found.damaged; ++at) {
    found.damaged = !whole(bytes.substr(at)).empty();
  }
  return found;
}

Journal::Journal(std::string path, const std::function<void(Change)>& each)
    : path_(std::move(path)) {
  // Two schedulers on one journal would each undo what the other one promised. The lock goes away
  // with the process, however it ends.
  lock_ = open_file(path_ + ".lock", 0);
  if (flock(lock_, LOCK_EX | LOCK_NB) != 0) give_up("another scheduler is using " + path_);

  file_ = open_file(path_, 0);
  struct stat info{};
  if (fstat(file_, &info) != 0) trouble("look at");
  const auto size = static_cast<std::size_t>(info.st_size);
  if (size > 0) {
    void* bytes = mmap(nullptr, size, PROT_READ, MAP_PRIVATE, file_, 0);
    if (bytes == MAP_FAILED) trouble("read");
    const Found found = read_back({static_cast<const char*>(bytes), size}, each);
    munmap(bytes, size);
    if (found.damaged) {
      give_up(path_ + " is damaged at byte " + std::to_string(found.good) +
              ", with good records after it. A crash does not do that, so I am not guessing");
    }
    bytes_ = found.good;
    changes_ = found.changes;
    last_ = found.last;
    cut_off_ = size - found.good;
    if (cut_off_ > 0 && ftruncate(file_, static_cast<off_t>(bytes_)) != 0) trouble("shorten");
  }
  to_disk(file_);
  folder_to_disk();
}

Journal::~Journal() {
  close(file_);
  close(lock_);
}

void Journal::write(const std::vector<Change>& changes, Ms now) {
  if (changes.empty()) return;
  append(changes, now);
  to_disk(file_);
}

void Journal::start_over(const Table& table, Ms now) {
  const std::string fresh = path_ + ".new";
  const int old = std::exchange(file_, open_file(fresh, O_TRUNC));
  bytes_ = changes_ = 0;
  std::vector<Change> some;
  table.everything([&](const Change& change) {
    some.push_back(change);
    if (some.size() < 10'000) return;
    append(some, now);
    some.clear();
  });
  append(some, now);
  to_disk(file_);
  if (rename(fresh.c_str(), path_.c_str()) != 0) trouble("replace");
  folder_to_disk();
  close(old);
}

int Journal::open_file(const std::string& path, int flags) const {
  const int file = open(path.c_str(), O_RDWR | O_CREAT | O_APPEND | O_CLOEXEC | flags, 0644);
  if (file < 0) trouble("open");
  return file;
}

void Journal::append(const std::vector<Change>& changes, Ms now) {
  const std::string record = seal(changes, now);
  for (std::size_t sent = 0; sent < record.size();) {
    const ssize_t n = ::write(file_, record.data() + sent, record.size() - sent);
    if (n < 0 && errno == EINTR) continue;
    if (n < 0) trouble("write");
    sent += static_cast<std::size_t>(n);
  }
  bytes_ += record.size();
  changes_ += changes.size();
}

// If this fails there is no telling what is on the disk, and trying again can report a success
// that is not one. So we stop, and the next start reads what is really there.
void Journal::to_disk(int file) const {
#ifdef F_FULLFSYNC
  if (fcntl(file, F_FULLFSYNC) == 0) return;  // on a Mac, fsync alone stops at the drive's memory
#endif
  if (fsync(file) != 0) trouble("save");
}

// A new name in a folder is only safe once the folder itself is on disk.
void Journal::folder_to_disk() const {
  const auto folder = std::filesystem::absolute(path_).parent_path();
  const int file = open(folder.c_str(), O_RDONLY | O_CLOEXEC);
  if (file < 0) trouble("open the folder of");
  to_disk(file);
  close(file);
}

void Journal::trouble(const std::string& what) const {
  give_up("cannot " + what + " " + path_ + ": " + std::strerror(errno));
}

}  // namespace feedlag
