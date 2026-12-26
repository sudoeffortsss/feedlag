cmake_minimum_required(VERSION 3.24)
project(feedlag_scheduler CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
set(CMAKE_EXPORT_COMPILE_COMMANDS ON)
if(NOT CMAKE_BUILD_TYPE)
  set(CMAKE_BUILD_TYPE RelWithDebInfo)
endif()

# address, undefined or thread: build everything of ours with that checker.
set(CHECKER "" CACHE STRING "address, undefined or thread")
if(CHECKER)
  add_compile_options(-fsanitize=${CHECKER} -fno-omit-frame-pointer -fno-sanitize-recover=all)
  add_link_options(-fsanitize=${CHECKER})
  # The installed absl was built without a checker. With one, its hash table would be laid out
  # differently in our half of the program than in its own.
  add_compile_definitions(NDEBUG_SANITIZER)
endif()

find_package(Threads REQUIRED)
find_package(ZLIB REQUIRED)
find_package(gRPC REQUIRED CONFIG)  # brings protobuf and absl

# Our own warnings, on our own code only. Naming some fields of a struct and leaving the others at
# their defaults is what we want, so no warning about that.
add_library(strict INTERFACE)
target_compile_options(strict INTERFACE -Wall -Wextra -Wpedantic -Wshadow -Wconversion -Werror
                                        -Wno-missing-field-initializers)

# Everything except the network.
add_library(core src/change.cc src/table.cc src/journal.cc src/loop.cc)
target_include_directories(core PUBLIC src)
target_link_libraries(core PUBLIC absl::btree absl::flat_hash_set absl::hash Threads::Threads
                           PRIVATE ZLIB::ZLIB strict)

# The messages, generated from the .proto file.
find_program(PROTOC protoc REQUIRED)
find_program(GRPC_CPP_PLUGIN grpc_cpp_plugin REQUIRED)
set(API ${CMAKE_CURRENT_BINARY_DIR}/api)
file(MAKE_DIRECTORY ${API})
add_custom_command(
  OUTPUT ${API}/scheduler.pb.cc ${API}/scheduler.pb.h ${API}/scheduler.grpc.pb.cc ${API}/scheduler.grpc.pb.h
  COMMAND ${PROTOC} -I ${CMAKE_CURRENT_SOURCE_DIR}/proto --cpp_out=${API} --grpc_out=${API}
          --plugin=protoc-gen-grpc=${GRPC_CPP_PLUGIN} scheduler.proto
  DEPENDS proto/scheduler.proto)
add_library(api ${API}/scheduler.pb.cc ${API}/scheduler.grpc.pb.cc)
target_include_directories(api SYSTEM PUBLIC ${API})
target_link_libraries(api PUBLIC gRPC::grpc++)

add_library(server src/server.cc)
target_link_libraries(server PUBLIC core api PRIVATE strict)
if(CHECKER STREQUAL "thread")
  target_sources(server INTERFACE ${CMAKE_CURRENT_SOURCE_DIR}/tests/thread_checker.cc)
endif()

add_executable(scheduler src/scheduler_main.cc)
target_link_libraries(scheduler PRIVATE server absl::flags absl::flags_parse absl::flags_usage strict)

# Always this exact copy, never one that happens to be installed on the machine.
include(FetchContent)
set(FETCHCONTENT_QUIET ON)
set(FETCHCONTENT_TRY_FIND_PACKAGE_MODE NEVER)
set(INSTALL_GTEST OFF CACHE BOOL "" FORCE)
FetchContent_Declare(googletest
  URL https://github.com/google/googletest/archive/refs/tags/v1.17.0.tar.gz
  URL_HASH SHA256=65fab701d9829d38cb77c14acdc431d2108bfdbf8979e40eb8ae567edf10b27c)
FetchContent_MakeAvailable(googletest)

enable_testing()
include(GoogleTest)

function(add_checks name)
  add_executable(${name} tests/${name}.cc)
  target_link_libraries(${name} PRIVATE ${ARGN} GTest::gtest_main strict)
  # A Mac looks through a new program before its first start, and on a busy one that takes a while.
  gtest_discover_tests(${name} DISCOVERY_MODE PRE_TEST DISCOVERY_TIMEOUT 60)
endfunction()

add_checks(table_test core)
add_checks(journal_test core)
add_checks(loop_test core)
add_checks(server_test server)
add_checks(sim_test core)
