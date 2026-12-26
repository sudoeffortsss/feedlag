// What the network sees. gRPC calls in here on threads of its own, so nothing is decided here:
// every message becomes a task for the loop, and the loop's thread sends what comes back.
#pragma once

#include <memory>
#include <unordered_map>

#include "loop.h"
#include "scheduler.grpc.pb.h"

namespace feedlag {

namespace api = scheduler::v1;

class Connection;

class Service final : public api::Scheduler::CallbackService {
 public:
  Service(Loop& loop, const Rules& rules) : loop_(loop), rules_(rules) {}

  grpc::ServerUnaryReactor* Submit(grpc::CallbackServerContext* context,
                                   const api::SubmitRequest* request,
                                   api::SubmitReply* reply) override;
  grpc::ServerBidiReactor<api::FromWorker, api::ToWorker>* Work(
      grpc::CallbackServerContext* context) override;
  grpc::ServerUnaryReactor* Look(grpc::CallbackServerContext* context, const api::LookRequest*,
                                 api::LookReply* reply) override;

  // Everything from here on happens on the loop's thread.
  void deliver(const Table::Turn& turn);
  Loop::Answer hear(const std::shared_ptr<Connection>& from, const api::FromWorker& said,
                    Table& table, Ms now);
  void hang_up(const Connection& from, Table& table);

 private:
  Loop::Answer welcome(const std::shared_ptr<Connection>& to, const api::Hello& hello, Table& table,
                       Ms now);

  Loop& loop_;
  const Rules rules_;
  std::unordered_map<WorkerId, std::shared_ptr<Connection>> connections_;
};

}  // namespace feedlag
