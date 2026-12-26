#include "change.h"

#include <bit>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <type_traits>

namespace feedlag {
namespace {

static_assert(std::endian::native == std::endian::little, "the journal is written little-endian");

template <typename T>
void put(std::string& out, T value) {
  static_assert(std::is_trivially_copyable_v<T>);
  out.append(reinterpret_cast<const char*>(&value), sizeof value);
}

template <typename T>
bool take(std::string_view& in, T& value) {
  if (in.size() < sizeof value) return false;
  std::memcpy(&value, in.data(), sizeof value);
  in.remove_prefix(sizeof value);
  return true;
}

}  // namespace

void encode(const Change& c, std::string& out) {
  put(out, static_cast<std::uint8_t>(c.kind));
  put(out, c.slot);
  put(out, c.at);
  put(out, c.ticket);
  if (c.kind != Change::kPut) return;
  put(out, c.update.rev);
  put(out, c.update.seq);
  put(out, c.update.seen_at);
  put(out, static_cast<std::uint8_t>(c.update.deleted));
  put(out, static_cast<std::uint32_t>(c.update.package.size()));
  out += c.update.package;
}

bool decode(std::string_view& in, Change& c) {
  std::uint8_t kind = 0, deleted = 0;
  std::uint32_t length = 0;
  if (!take(in, kind) || !take(in, c.slot) || !take(in, c.at) || !take(in, c.ticket)) return false;
  if (kind < Change::kPut || kind > Change::kPause) return false;
  c.kind = static_cast<Change::Kind>(kind);
  c.update = {};
  if (c.kind != Change::kPut) return true;
  if (!take(in, c.update.rev) || !take(in, c.update.seq) || !take(in, c.update.seen_at) ||
      !take(in, deleted) || !take(in, length) || in.size() < length) {
    return false;
  }
  c.update.deleted = deleted != 0;
  c.update.package.assign(in.substr(0, length));
  in.remove_prefix(length);
  return true;
}

void give_up(const std::string& why) {
  std::fprintf(stderr, "scheduler: %s\n", why.c_str());
  std::_Exit(1);  // no clean-up: other threads are still running
}

}  // namespace feedlag
