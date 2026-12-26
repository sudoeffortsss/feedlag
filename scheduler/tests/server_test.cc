// The network side, with workers written by hand so that they can also behave badly.
#include "server.h"

#include <grpcpp/grpcpp.h>
#include <gtest/gtest.h>

#include <atomic>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

#include "folder.h"

namespace feedlag {
namespace {

struct Running {
  explicit Running(const Rules& rules = {}, const std::vector<Change>& before = {})
      : table(rules),
        journal(folder.journal(), [](const Change&) {}),
        loop(table, journal, 1'000'000),
        service(loop, rules) {
    for (const Change& change : before) table.replay(change);
    table.wake(1'000'000);
    int port = 0;
    grpc::ServerBuilder builder;
    builder.AddListeningPort("127.0.0.1:0", grpc::InsecureServerCredentials(), &port);
    builder.RegisterService(&service);
    server = builder.BuildAndStart();
    thread = std::thread(
        [this] { loop.run([this](const Table::Turn& turn) { service.deliver(turn); }); });
    stub = api::Scheduler::NewStub(grpc::CreateChannel("127.0.0.1:" + std::to_string(port),
                                                       grpc::InsecureChannelCredentials()));
  }
  ~Running() {
    server->Shutdown(std::chrono::system_clock::now());
    server->Wait();  // the loop has to be there until the last call has ended
    loop.stop();
    thread.join();
  }

  grpc::Status submit(const std::vector<std::string>& packages, Ms wait = 0) const {
    api::SubmitRequest request;
    request.set_wait_ms(wait);
    for (const std::string& package : packages) request.add_updates()->set_package(package);
    api::SubmitReply reply;
    grpc::ClientContext context;
    return stub->Submit(&context, request, &reply);
  }
  api::LookReply look() const {
    api::LookReply reply;
    grpc::ClientContext context;
    EXPECT_TRUE(stub->Look(&context, {}, &reply).ok());
    return reply;
  }

  const Folder folder;
  Table table;
  Journal journal;
  Loop loop;
  Service service;
  std::unique_ptr<grpc::Server> server;
  std::thread thread;
  std::unique_ptr<api::Scheduler::Stub> stub;
};

struct Worker {
  explicit Worker(const Running& running) : call(running.stub->Work(&context)) {}
  Worker(const Running& running, const std::string& name, const std::vector<Ticket>& holding = {})
      : Worker(running) {
    api::FromWorker message;
    message.mutable_hello()->set_name(name);
    for (Ticket ticket : holding) message.mutable_hello()->add_holding(ticket);
    say(message);
    EXPECT_TRUE(call->Read(&heard)) << name;
    EXPECT_TRUE(heard.has_welcome());
  }
  ~Worker() {
    leaving = true;
    if (heart.joinable()) heart.join();
    context.TryCancel();
    while (call->Read(&heard)) {
    }
    call->Finish().IgnoreError();
  }

  void say(const api::FromWorker& message) {
    std::lock_guard lock(mutex);  // gRPC takes one message at a time
    call->Write(message);
  }
  // From now on it says every now and then that it is alive. A new worker does not.
  void stay_alive() {
    heart = std::thread([this] {
      while (!leaving) {
        api::FromWorker message;
        message.mutable_beat();
        say(message);
        std::this_thread::sleep_for(std::chrono::milliseconds(100));
      }
    });
  }
  void want(int more) {
    api::FromWorker message;
    message.mutable_want()->set_more(more);
    say(message);
  }
  void done(Ticket ticket) {
    api::FromWorker message;
    message.mutable_done()->set_ticket(ticket);
    say(message);
  }
  // The next thing it is told, apart from beats. An empty message when the call has ended.
  api::ToWorker next() {
    do {
      if (!call->Read(&heard)) return {};
    } while (heard.has_beat());
    return heard;
  }

  grpc::ClientContext context;
  std::unique_ptr<grpc::ClientReaderWriter<api::FromWorker, api::ToWorker>> call;
  api::ToWorker heard;
  std::mutex mutex;
  std::atomic<bool> leaving = false;
  std::thread heart;
};

TEST(Server, AJobGoesOutAndComesBackDone) {
  const Running running;
  Worker worker(running, "w");
  EXPECT_EQ(worker.heard.welcome().silence_ms(), 10'000);
  worker.want(2);
  EXPECT_TRUE(running.submit({"left-pad"}, 30).ok());
  const api::ToWorker message = worker.next();
  ASSERT_EQ(message.jobs().jobs_size(), 1);
  const api::Job& job = message.jobs().jobs(0);
  EXPECT_EQ(job.update().package(), "left-pad");

  const api::LookReply seen = running.look();
  ASSERT_EQ(seen.workers_size(), 1);
  EXPECT_EQ(seen.workers(0).name(), "w");
  ASSERT_EQ(seen.workers(0).holding_size(), 1);
  EXPECT_EQ(seen.workers(0).holding(0).ticket(), job.ticket());
  EXPECT_EQ(seen.workers(0).holding(0).package(), "left-pad");

  for (const bool accepted : {true, false}) {  // the second time it is an old ticket
    worker.done(job.ticket());
    const api::ToWorker answer = worker.next();
    EXPECT_EQ(answer.answer().ticket(), job.ticket());
    EXPECT_EQ(answer.answer().accepted(), accepted);
  }
  EXPECT_EQ(running.look().workers(0).holding_size(), 0);
}

TEST(Server, JobsThatAreDueTogetherTravelTogether) {
  const Running running;
  Worker worker(running, "w");
  worker.want(3);
  EXPECT_TRUE(running.submit({"a", "b", "c", "d"}).ok());
  EXPECT_EQ(worker.next().jobs().jobs_size(), 3);
  EXPECT_EQ(running.look().ready(), 1);
}

TEST(Server, HelloComesFirstAndOnlyOnce) {
  const Running running;
  Worker rude(running);
  rude.want(1);
  EXPECT_FALSE(rude.call->Read(&rude.heard));

  Worker twice(running, "w");
  api::FromWorker hello;
  hello.mutable_hello()->set_name("again");
  twice.say(hello);
  EXPECT_FALSE(twice.call->Read(&twice.heard));
}

TEST(Server, AnUpdateWithoutAPackageIsRefused) {
  const Running running;
  const grpc::Status status = running.submit({"fine", ""});
  EXPECT_EQ(status.error_code(), grpc::StatusCode::INVALID_ARGUMENT);
  EXPECT_EQ(running.look().ready(), 0) << "and none of the others was taken in";
}

TEST(Server, ASilentWorkerIsCutOffAndHearsLaterWhatItLost) {
  const Running running({.silence = 1'500});
  Worker silent(running, "silent");
  silent.want(1);
  EXPECT_TRUE(running.submit({"a"}).ok());
  const api::ToWorker first = silent.next();
  ASSERT_EQ(first.jobs().jobs_size(), 1);
  const Ticket old = first.jobs().jobs(0).ticket();

  Worker other(running, "other");
  other.stay_alive();
  other.want(1);
  const api::ToWorker second = other.next();
  ASSERT_EQ(second.jobs().jobs_size(), 1);
  EXPECT_NE(second.jobs().jobs(0).ticket(), old);
  EXPECT_FALSE(silent.call->Read(&silent.heard)) << "it has to say hello again";

  const Worker back(running, "silent", {old});
  ASSERT_EQ(back.heard.welcome().lost_size(), 1);
  EXPECT_EQ(back.heard.welcome().lost(0), old);
}

TEST(Server, ANewConnectionKeepsTheJobsOfTheOldOne) {
  const Running running;
  Ticket ticket = 0;
  {
    Worker worker(running, "w");
    worker.want(1);
    EXPECT_TRUE(running.submit({"a"}).ok());
    ticket = worker.next().jobs().jobs(0).ticket();
  }  // the connection breaks
  Worker back(running, "w", {ticket});
  EXPECT_EQ(back.heard.welcome().lost_size(), 0);
  back.done(ticket);
  EXPECT_TRUE(back.next().answer().accepted());
}

// After a restart many workers say hello. None of that is a sign of life from the one that died.
TEST(Server, TheHellosOfOthersDoNotKeepADeadWorkersJob) {
  const Change held{.kind = Change::kPut, .ticket = 5, .update = {.package = "a", .rev = 1}};
  const Running running({.silence = 1'500}, {held});
  Worker other(running, "other");
  other.stay_alive();
  other.want(1);
  const auto other_has_it = [&] {
    const api::LookReply seen = running.look();
    for (const api::Worker& worker : seen.workers()) {
      if (worker.name() == "other" && worker.holding_size() == 1) return true;
    }
    return false;
  };
  std::vector<std::unique_ptr<Worker>> crowd;  // somebody new every tenth of a second
  while (crowd.size() < 60 && !other_has_it()) {
    crowd.push_back(std::make_unique<Worker>(running, "one of many"));
    std::this_thread::sleep_for(std::chrono::milliseconds(100));
  }
  EXPECT_TRUE(other_has_it());
}

TEST(Server, ABreakReachesEverybody) {
  const Running running;
  Worker first(running, "first"), second(running, "second");
  api::FromWorker message;
  message.mutable_slow_down()->set_wait_ms(60'000);
  first.say(message);
  EXPECT_EQ(first.next().slow_down().wait_ms(), 60'000);
  EXPECT_EQ(second.next().slow_down().wait_ms(), 60'000);
  Worker late(running, "late");
  EXPECT_GT(late.next().slow_down().wait_ms(), 50'000) << "whoever comes later hears it as well";
  EXPECT_GT(running.look().paused_ms(), 50'000);
}

// It asks for far more than fits into the pipe and then does not read any of it.
TEST(Server, AWorkerThatStopsReadingHoldsNobodyUp) {
  const Running running;
  Worker stuck(running, "stuck");
  std::vector<std::string> many;
  for (int n = 0; n < 5'000; ++n) many.push_back(std::string(300, 'x') + std::to_string(n));
  for (int n = 0; n < 5; ++n) stuck.want(1'000);
  while (running.look().ready() == 0 && running.look().workers(0).holding_size() == 0) {
    EXPECT_TRUE(running.submit(many).ok());
  }
  Worker other(running, "other");
  other.want(1);
  EXPECT_TRUE(running.submit({"a"}).ok());
  EXPECT_EQ(other.next().jobs().jobs_size(), 1);
}

}  // namespace
}  // namespace feedlag
