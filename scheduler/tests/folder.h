// A folder of its own for each test, gone afterwards.
#pragma once

#include <gtest/gtest.h>
#include <unistd.h>

#include <cstdlib>
#include <filesystem>
#include <string>

namespace feedlag {

struct Folder {
  Folder() {
    if (mkdtemp(name.data()) == nullptr) std::abort();
  }
  ~Folder() { std::filesystem::remove_all(name); }
  Folder(const Folder&) = delete;
  Folder& operator=(const Folder&) = delete;

  std::string journal() const { return name + "/journal"; }

  std::string name = testing::TempDir() + "scheduler-XXXXXX";
};

}  // namespace feedlag
