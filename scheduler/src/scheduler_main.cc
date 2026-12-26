// The scheduler: knows when each package should be asked about, and hands the job to a worker.
//
// It can be killed at any moment. There is no other way to stop it, so there is no second way that
// could go wrong: a start always reads the journal.
#include <grpcpp/grpcpp.h>

#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <string>

#include "absl/flags/flag.h"
#include "absl/flags/parse.h"
#include "absl/flags/usage.h"
#include "server.h"

ABSL_FLAG(std::string, listen, "127.0.0.1:50051", "address to listen on, port 0 picks a free one");
ABSL_FLAG(std::string, journal, "scheduler.journal", "the file that remembers everything");
ABSL_FLAG(double, per_second, 0, "most jobs handed out per second, all workers together. 0: any");
ABSL_FLAG(int64_t, silence_ms, 10'000, "a worker this quiet has lost its jobs");
ABSL_FLAG(int64_t, hold_ms, 180'000, "no worker keeps one job longer than this");
ABSL_FLAG(uint64_t, slack, 1'000'000, "useless changes in the journal before it is written anew");

int main(int argc, char** argv) {
  using namespace feedlag;
  using std::chrono::duration_cast, std::chrono::milliseconds, std::chrono::system_clock;

  absl::SetProgramUsageMessage("hands each job to a worker when it is due, and never forgets one");
  absl::ParseCommandLine(argc, argv);
  Rules rules;
  rules.silence = absl::GetFlag(FLAGS_silence_ms);
  rules.hold = absl::GetFlag(FLAGS_hold_ms);
  if (const double limit = absl::GetFlag(FLAGS_per_second); limit > 0) {
    rules.gap = static_cast<Ms>(std::ceil(1'000 / limit));
  }

  const auto started = std::chrono::steady_clock::now();
  Table table(rules);
  Journal journal(absl::GetFlag(FLAGS_journal), [&](Change c) { table.replay(std::move(c)); });
  // Later than everything in the journal, even if somebody has set the computer's clock back.
  const Ms now =
      std::max<Ms>(duration_cast<milliseconds>(system_clock::now().time_since_epoch()).count(),
                   journal.last() + 1);
  const std::size_t changes = journal.changes();
  table.wake(now);

  Loop loop(table, journal, now, absl::GetFlag(FLAGS_slack));
  Service service(loop, rules);
  int port = 0;
  grpc::ServerBuilder builder;
  builder.AddListeningPort(absl::GetFlag(FLAGS_listen), grpc::InsecureServerCredentials(), &port);
  builder.AddChannelArgument(GRPC_ARG_ALLOW_REUSEPORT, 0);  // or two could share one port
  builder.RegisterService(&service);
  const auto server = builder.BuildAndStart();
  if (server == nullptr) give_up("cannot listen on " + absl::GetFlag(FLAGS_listen));

  const auto took = duration_cast<milliseconds>(std::chrono::steady_clock::now() - started);
  std::printf("port %d, %zu jobs from %zu changes in %lld ms, %zu bytes cut off\n", port,
              table.size(), changes, static_cast<long long>(took.count()), journal.cut_off());
  std::fflush(stdout);
  loop.run([&](const Table::Turn& turn) { service.deliver(turn); });
}
