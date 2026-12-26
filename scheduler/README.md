# The scheduler

npm says "left-pad has changed" seconds or minutes before the details can be fetched. So every
update has to be asked about again later. This program remembers what to ask about and when, and
hands each job to a worker at the right moment. If that worker goes quiet, someone else gets the job.

An example. At 15:30:01 we hear about left-pad and plan to ask at 15:30:21. At that moment worker A
gets the job, and its machine loses power. Ten seconds after A's last sign of life the job goes to
worker B. If A was only frozen and now says "done", nobody listens: its ticket is an old one.

It is about 1,000 lines of C++ and talks gRPC. The pipeline uses it through
[`adapters/scheduler.py`](../src/feedlag/adapters/scheduler.py), which does everything the SQS queue
does, so nothing else had to change.

## Run it

On a Mac: `brew install cmake ninja grpc`.

```sh
scheduler/check.sh plain                             # build it and run every test
scheduler/build/plain/scheduler --journal=/tmp/jobs --listen=127.0.0.1:7070 --per_second=2
```

Then start the pipeline with `FEEDLAG_QUEUE_URL=scheduler://127.0.0.1:7070`.

`check.sh address`, `undefined` and `thread` do the same in builds that watch for memory mistakes,
undefined behaviour and unsafe use of threads. `scheduler --help` lists the settings.

## How it works

```
 gRPC threads            one thread                                          gRPC threads
 ------------   ------------------------------------------------------------   ------------
 requests  ->   mailbox -> table decides -> journal, on disk -> answers, jobs  ->  workers
```

| File | What it does |
|---|---|
| [`proto/scheduler.proto`](proto/scheduler.proto) | The three conversations: hand in work, do work, look |
| [`src/table.cc`](src/table.cc) | Every rule. No clock, no files, no threads, so a test can run a day in a second |
| [`src/journal.cc`](src/journal.cc) | The file that survives a crash |
| [`src/loop.cc`](src/loop.cc) | The one thread that owns the table |
| [`src/server.cc`](src/server.cc) | gRPC in, gRPC out. Decides nothing |

## When something breaks

| What | What happens |
|---|---|
| A worker dies | Ten seconds after its last sign of life its jobs go to others |
| A worker is frozen and comes back | Same. Its answers carry an old ticket and are refused |
| A connection breaks | Nothing, if the worker is back within ten seconds. It says which tickets it has and keeps them |
| A worker hangs but still sends beats | It keeps a job for three minutes at most |
| The scheduler is killed | It reads the journal and goes on. Workers reconnect by themselves and keep their jobs |
| The power fails in the middle of a write | The last record is incomplete, its checksum is wrong, and it is cut off. Nobody had been told about it yet |
| The disk damages an older record | It refuses to start and says where. Jobs that were promised are behind that point |
| The disk is full | It stops. It never goes on without the journal |
| The computer's clock is set back | Nothing. It reads the clock once, at the start, never earlier than the last record in the journal |
| The scheduler itself is frozen | The time it slept counts against nobody, because the beats are still waiting to be read |
| npm says "wait 60 seconds" to one worker | Nobody gets a job for 60 seconds, and workers that already have one do not ask |

## Decisions, and what they cost

- **One thread owns the table.** No locks, and every run can be replayed. It also means one core.
- **Everything is in memory, and every change is in a file.** Quick to decide, slow to start: the
  file has to be read first.
- **An answer goes out only when the disk has the change.** So an answer is a promise. The price is
  one trip to the disk, shared by all requests that came in during the last one.
- **Jobs are pushed over an open connection.** A job arrives when it is due and not at the next time
  of asking. The price is a connection to look after on both sides.
- **A new number for every hand-out.** That is what makes a late answer harmless here. It does not
  stop a late worker from writing to the database. The database does that itself: it only takes a
  revision newer than the one it has.
- **At least once, not exactly once.** A worker can die after saving the result and before saying
  "done". Then the job is done again, so doing it twice has to be harmless. In the pipeline it is.
- **The limit counts jobs handed out, not questions asked.** One job is one question to npm. A
  worker that asked twice would not be noticed.

## What it does not do

- **There is only one.** When it is down, everybody waits until it is back. There is no second copy
  that takes over, and the journal is on one disk.
- No login and no encryption. It belongs on a private network.
- No priorities. The job that has been due the longest goes first.

For a real service I would still pick SQS. It runs on many machines and I would not have to look
after it. What SQS cannot do is keep one limit for all workers together, stop all of them at once,
and say exactly who has which job. That is why this exists.
