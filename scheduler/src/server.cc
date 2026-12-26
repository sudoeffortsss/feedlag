#include "server.h"

#include <deque>
#include <map>
#include <mutex>
#include <utility>

namespace feedlag {

// One worker's open call. gRPC reports what happened to it through the On... functions, on whatever
// thread it likes, and wants one read and one write under way at a time. The lock is for everything
// in here except the number, which belongs to the loop.
class Connection final : public grpc::ServerBidiReactor<api::FromWorker, api::ToWorker> {
 public:
  Connection(Service& service, Loop& loop, grpc::CallbackServerContext* context)
      : service_(service), loop_(loop), context_(context) {}

  void open(std::shared_ptr<Connection> self) {
    std::lock_guard lock(mutex_);
    self_ = std::move(self);
    StartRead(&incoming_);
  }

  // Never waits. A worker that has stopped reading must not hold up everybody else.
  void send(api::ToWorker message) {
    std::lock_guard lock(mutex_);
    if (over_) return;
    outbox_.push_back(std::move(message));
    if (outbox_.size() == 1) StartWrite(&outbox_.front());
  }

  void cut() {
    std::lock_guard lock(mutex_);
    if (!over_) context_->TryCancel();
  }

  void OnReadDone(bool ok) override {
    std::lock_guard lock(mutex_);
    if (ok) {
      loop_.post([this, self = self_, said = std::exchange(incoming_, {})](Table& table, Ms now) {
        return service_.hear(self, said, table, now);
      });
      StartRead(&incoming_);
      return;
    }
    // Every call ends here, whoever ended it.
    loop_.post([this, self = self_](Table& table, Ms) {
      service_.hang_up(*self, table);
      return Loop::Answer{};
    });
    over_ = true;
    Finish(grpc::Status::OK);
  }

  void OnWriteDone(bool ok) override {
    std::lock_guard lock(mutex_);
    outbox_.pop_front();
    if (ok && !over_ && !outbox_.empty()) StartWrite(&outbox_.front());
  }

  // gRPC is finished with it. The loop may still have it, so this may or may not be the end of it.
  void OnDone() override {
    std::shared_ptr<Connection> self;
    std::lock_guard lock(mutex_);
    self = std::move(self_);
  }

  WorkerId id = 0;  // for the loop's thread only. 0 until it has said hello

 private:
  Service& service_;
  Loop& loop_;
  grpc::CallbackServerContext* const context_;

  std::mutex mutex_;                  // for all of the below
  std::shared_ptr<Connection> self_;  // keeps this alive for as long as gRPC needs it
  api::FromWorker incoming_;          // gRPC fills it between StartRead and OnReadDone
  std::deque<api::ToWorker> outbox_;  // the first one is being sent
  bool over_ = false;
};

namespace {

api::ToWorker slow_down(Ms wait) {
  api::ToWorker message;
  message.mutable_slow_down()->set_wait_ms(wait);
  return message;
}

Loop::Answer answer(const std::shared_ptr<Connection>& to, Ticket ticket, bool accepted) {
  return [=] {
    api::ToWorker message;
    message.mutable_answer()->set_ticket(ticket);
    message.mutable_answer()->set_accepted(accepted);
    to->send(std::move(message));
  };
}

}  // namespace

grpc::ServerUnaryReactor* Service::Submit(grpc::CallbackServerContext* context,
                                          const api::SubmitRequest* request,
                                          api::SubmitReply* reply) {
  grpc::ServerUnaryReactor* reactor = context->DefaultReactor();
  for (const api::Update& update : request->updates()) {
    if (update.package().empty()) {
      reactor->Finish({grpc::StatusCode::INVALID_ARGUMENT, "an update without a package"});
      return reactor;
    }
  }
  loop_.post([=](Table& table, Ms now) -> Loop::Answer {
    std::int64_t added = 0;
    for (const api::Update& u : request->updates()) {
      added += table.put({.package = u.package(),
                          .rev = u.rev(),
                          .seq = u.seq(),
                          .seen_at = u.seen_at(),
                          .deleted = u.deleted()},
                         request->wait_ms(), now);
    }
    reply->set_added(added);
    return [=] { reactor->Finish(grpc::Status::OK); };
  });
  return reactor;
}

grpc::ServerBidiReactor<api::FromWorker, api::ToWorker>* Service::Work(
    grpc::CallbackServerContext* context) {
  const auto connection = std::make_shared<Connection>(*this, loop_, context);
  connection->open(connection);
  return connection.get();
}

grpc::ServerUnaryReactor* Service::Look(grpc::CallbackServerContext* context,
                                        const api::LookRequest*, api::LookReply* reply) {
  grpc::ServerUnaryReactor* reactor = context->DefaultReactor();
  loop_.post([=](Table& table, Ms now) -> Loop::Answer {
    const auto ready = static_cast<std::int64_t>(table.ready(now));
    reply->set_ready(ready);
    reply->set_waiting(static_cast<std::int64_t>(table.waiting()) - ready);
    reply->set_paused_ms(std::max<Ms>(0, table.paused_until() - now));
    std::map<WorkerId, api::Worker*> workers;
    for (const auto& [id, worker] : table.workers()) {
      api::Worker* out = workers[id] = reply->add_workers();
      out->set_name(worker.name);
      out->set_quiet_ms(now - worker.heard);
    }
    for (const auto& [ticket, held] : table.held()) {
      api::Held* out = workers.at(held.worker)->add_holding();
      out->set_ticket(ticket);
      out->set_package(table.update(held.slot).package);
      out->set_rev(table.update(held.slot).rev);
      out->set_held_ms(now - held.since);
    }
    return [=] { reactor->Finish(grpc::Status::OK); };
  });
  return reactor;
}

void Service::deliver(const Table::Turn& turn) {
  std::map<WorkerId, api::ToWorker> letters;
  for (const Table::HandOut& handed : turn.out) {
    api::Job* job = letters[handed.worker].mutable_jobs()->add_jobs();
    job->set_ticket(handed.ticket);
    job->mutable_update()->set_package(handed.update.package);
    job->mutable_update()->set_rev(handed.update.rev);
    job->mutable_update()->set_seq(handed.update.seq);
    job->mutable_update()->set_seen_at(handed.update.seen_at);
    job->mutable_update()->set_deleted(handed.update.deleted);
  }
  for (auto& [id, letter] : letters) connections_.at(id)->send(std::move(letter));

  // Whoever was quiet for too long has to say hello again, and then hears what it has lost.
  for (WorkerId id : turn.gone) {
    if (auto it = connections_.find(id); it != connections_.end()) {
      it->second->cut();
      connections_.erase(it);
    }
  }
}

Loop::Answer Service::hear(const std::shared_ptr<Connection>& from, const api::FromWorker& said,
                           Table& table, Ms now) {
  if (said.has_hello() == (from->id != 0)) {
    from->cut();  // hello comes first, and only once
    return {};
  }
  if (said.has_hello()) return welcome(from, said.hello(), table, now);

  table.beat(from->id, now);
  switch (said.say_case()) {
    case api::FromWorker::kWant:
      table.want(from->id, said.want().more());
      return {};
    case api::FromWorker::kDone:
      return answer(from, said.done().ticket(), table.done(said.done().ticket(), now));
    case api::FromWorker::kLater:
      return answer(from, said.later().ticket(),
                    table.later(said.later().ticket(), said.later().wait_ms(), now));
    case api::FromWorker::kSlowDown: {
      table.pause(said.slow_down().wait_ms(), now);
      const api::ToWorker message = slow_down(table.paused_until() - now);
      // The one thing that does not wait for the disk. It promises nothing, and every millisecond
      // is one in which another worker may ask npm.
      for (const auto& [id, connection] : connections_) connection->send(message);
      return {};
    }
    default:
      return [=] {
        api::ToWorker beat;
        beat.mutable_beat();
        from->send(std::move(beat));
      };
  }
}

Loop::Answer Service::welcome(const std::shared_ptr<Connection>& to, const api::Hello& hello,
                              Table& table, Ms now) {
  const auto [id, lost] =
      table.arrive(hello.name(), {hello.holding().begin(), hello.holding().end()}, now);
  to->id = id;
  connections_[id] = to;
  api::ToWorker message;
  message.mutable_welcome()->set_silence_ms(rules_.silence);
  message.mutable_welcome()->mutable_lost()->Add(lost.begin(), lost.end());
  const Ms pause = table.paused_until() - now;
  return [=] {
    to->send(message);
    if (pause > 0) to->send(slow_down(pause));
  };
}

void Service::hang_up(const Connection& from, Table& table) {
  table.hang_up(from.id);
  connections_.erase(from.id);
}

}  // namespace feedlag
