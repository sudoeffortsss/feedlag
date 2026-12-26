#include "journal.h"

#include <fcntl.h>
#include <sys/file.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>
#include <zlib.h>

#include <cerrno>
#include <chrono>
#include <cstdio>
#include <cstring>
#include <filesystem>
#include <utility>

namespace feedlag {
namespace {

// In front of every record, so that the next one can be found behind a broken one. The first byte
// never occurs in UTF-8, so no package name can look like this.
constexpr std::string_view kMark = "\xFErecord\n";

struct Head {
  char mark[8];
  std::uint32_t sum;     // over everything after it
  std::uint32_t length;  // of the changes
  Ms now;
};
static_assert(sizeof(Head) == 24 && sizeof(Head::mark) == kMark.size());

std::uint32_t checksum(std::string_view record) {
  record.remove_prefix(offsetof(Head, length));
  const auto* bytes = reinterpret_cast<const Bytef*>(record.data());
  return static_cast<std::uint32_t>(crc32_z(0, bytes, record.size()));
}

// The whole record at the front of `in`, or nothing.
std::string_view whole(std::string_view in) {
  Head head;
  if (in.size() < sizeof head || !in.starts_with(kMark)) return {};
  std::memcpy(&head, in.data(), sizeof head);
  if (in.size() - sizeof head < head.length) return {};
  const std::string_view record = in.substr(0, sizeof head + head.length);
  return checksum(record) == head.sum ? record : std::string_view{};
}

}  // namespace

std::string seal(const std::vector<Change>& changes, Ms now) {
  std::string record(sizeof(Head), '\0');
  for (const Change& change : changes) encode(change, record);
  Head head{.length = static_cast<std::uint32_t>(record.size() - sizeof(Head)), .now = now};
  std::memcpy(head.mark, kMark.data(), kMark.size());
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
  // What is left does not check out. Is there a whole record anywhere behind it?
  for (std::size_t at = bytes.find(kMark, found.good + 1); at != bytes.npos && !found.damaged;
       at = bytes.find(kMark, at + 1)) {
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
    void* start = mmap(nullptr, size, PROT_READ, MAP_PRIVATE, file_, 0);
    if (start == MAP_FAILED) trouble("read");
    const std::string_view bytes(static_cast<const char*>(start), size);
    if (bytes.starts_with(kTitle)) {
      const Found found = read_back(bytes.substr(kTitle.size()), each);
      bytes_ = kTitle.size() + found.good;
      changes_ = found.changes;
      last_ = found.last;
      if (found.damaged) {
        give_up(path_ + " is damaged at byte " + std::to_string(bytes_) +
                ", and good records follow. A crash cannot do that. Not starting");
      }
    } else if (!kTitle.starts_with(bytes)) {  // the very first write can be cut off as well
      give_up(path_ + " is not a journal of this version. Not touching it");
    }
    munmap(start, size);
    cut_off_ = size - bytes_;
    if (cut_off_ > 0 && ftruncate(file_, static_cast<off_t>(bytes_)) != 0) trouble("shorten");
  }
  if (bytes_ == 0) append(kTitle);
  to_disk(file_);
  folder_to_disk();
}

Journal::~Journal() {
  close(file_);
  close(lock_);
}

void Journal::write(const std::vector<Change>& changes, Ms now) {
  if (changes.empty()) return;
  append(seal(changes, now));
  changes_ += changes.size();
  to_disk(file_);
}

void Journal::start_over(const Table& table, Ms now) {
  const std::string fresh = path_ + ".new";
  const int old = std::exchange(file_, open_file(fresh, O_TRUNC));
  bytes_ = changes_ = 0;
  append(kTitle);
  std::vector<Change> some;
  const auto write_some = [&] {
    append(seal(some, now));
    changes_ += some.size();
    some.clear();
  };
  table.everything([&](const Change& change) {
    some.push_back(change);
    if (some.size() == 10'000) write_some();
  });
  write_some();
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

void Journal::append(std::string_view bytes) {
  bytes_ += bytes.size();
  while (!bytes.empty()) {
    const ssize_t written = ::write(file_, bytes.data(), bytes.size());
    if (written < 0 && errno != EINTR) trouble("write");
    if (written > 0) bytes.remove_prefix(static_cast<std::size_t>(written));
  }
}

// If this fails there is no telling what is on the disk, and trying again can report a success
// that is not one. So we stop, and the next start reads what is really there.
void Journal::to_disk(int file) const {
  const auto started = std::chrono::steady_clock::now();
#ifdef F_FULLFSYNC
  // On a Mac, fsync alone stops at the drive's own memory. Only a disk that does not know this
  // command gets the plain one instead. Any other error is one.
  if (fcntl(file, F_FULLFSYNC) != 0) {
    const bool unknown = errno == ENOTSUP || errno == ENOTTY;
    if (!unknown || fsync(file) != 0) trouble("save");
  }
#else
  if (fsync(file) != 0) trouble("save");
#endif

  // Nobody gets an answer in the meantime, so whoever wonders why should find this.
  const std::chrono::duration<double> took = std::chrono::steady_clock::now() - started;
  if (took.count() > 1) std::fprintf(stderr, "scheduler: the disk took %.1f s\n", took.count());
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
