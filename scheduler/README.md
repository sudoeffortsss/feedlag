# The scheduler

npm says "left-pad has changed" seconds or minutes before the details can be fetched. So every
update has to be asked about again later. This program remembers what to ask about and when, and
hands each job to a worker at the right moment. If that worker goes quiet, someone else gets the job.

An example. At 15:30:01 feedlag hears about left-pad and plans to ask at 15:30:21. At that moment
worker A gets the job, and its machine loses power. Ten seconds after A's last sign of life the job
goes to worker B. If A was only frozen and now says "done", nobody listens: its ticket is an old
one.

It is about 1,200 lines of C++ and talks gRPC. The pipeline uses it through
[`adapters/scheduler.py`](../src/feedlag/adapters/scheduler.py), which does everything the SQS queue
does, so nothing else had to change.

## Run it

On a Mac: `brew install cmake ninja grpc`. The tests that start real processes also need
`pip install '.[scheduler,dev]'` in the repository's `.venv`; without it they are left out, and it says
so. Where `CI` is set, as on GitHub, that is an error.

```sh
scheduler/check.sh plain
scheduler/build/plain/scheduler --journal=/tmp/jobs --listen=127.0.0.1:7070 --per_second=2
```

The first line builds it and runs every test, the second one starts it.

Then start the pipeline with `FEEDLAG_QUEUE_URL=scheduler://127.0.0.1:7070`.

`check.sh address`, `undefined` and `thread` do the same in builds that watch for memory mistakes,
undefined behaviour and unsafe use of threads. On a laptop the first two leave out the tests with real
processes, which take a minute each time. The thread checker leaves out what gRPC's own code does,
because the installed gRPC was built without it ([`thread_checker.cc`](tests/thread_checker.cc)).
`scheduler --help` lists the settings.

To watch a worker die and its job move on: `PYTHONPATH=src:. python -m scheduler.demo`.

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
| The disk damages the very last record, after it was promised | It is dropped. It looks exactly like a write that the power cut off, and the two cannot be told apart. The first line it prints says how many bytes were cut |
| The disk is full | It stops. It never goes on without the journal |
| The disk is slow | Everybody waits for it. Above a second, a line in the log says how long it took |
| The computer's clock is set back | No job waits an hour longer. It reads the clock once, at the start, and never starts earlier than the last record in the journal. On a Mac the wait that is going on at that moment lasts until the next message, so one job can be three seconds late |
| The scheduler itself is frozen | The time it slept counts against nobody, because the beats are still waiting to be read |
| npm says "wait 60 seconds" to one worker | Nobody gets a job for 60 seconds, and workers that already have one do not ask |

## Decisions, and what they cost

- **One thread owns the table.** No locks, and every run can be replayed. It also means one core.
- **Everything is in memory, and every change is in a file.** Quick to decide, slow to start: the
  file has to be read first.
- **An answer goes out only when the disk has the change.** So an answer is a promise. On Linux that
  means `fsync`. On a Mac it means `fcntl(F_FULLFSYNC)`, because plain `fsync` stops at the drive's
  own memory there; only a disk that does not know that command gets the plain one. If a flush fails,
  the program stops. Trying again could report a success that is not one. The price is one trip to
  the disk, shared by all requests that came in during the last one.
- **Jobs are pushed over an open connection.** A job arrives when it is due and not at the next time
  of asking. The price is a connection to look after on both sides.
- **A new number for every hand-out.** That is what makes a late answer harmless here. It does not
  stop a late worker from writing to the database. The database does that itself: it only takes a
  revision newer than the one it has.
- **At least once, not exactly once.** A worker can die after saving the result and before saying
  "done". Then the job is done again, so doing it twice has to be harmless. In the pipeline it is.
  And if the scheduler dies between writing "done" and answering, the worker only hears that the job
  is no longer its own. It cannot tell that from losing the job, and it does not have to.
- **The journal is written anew when more than half of it is history.** That needs room for a second
  copy, and everybody waits while it happens: two seconds with all of npm in it.
- **The limit counts jobs handed out, not questions asked.** One job is one question to npm. A
  worker that asked twice would not be noticed.

## Broken on purpose

Real processes, twenty times each, with new jobs coming in all the time. Every job that was promised
is looked up afterwards in two places: what the workers wrote down, and the scheduler's own journal.
`python -m scheduler.drills worker 20` and so on, 2026-12-26.

| What was done | Jobs | Lost | Done twice | What else was measured |
|---|---|---|---|---|
| `kill -9` a worker that has a job | 985 | 0 | 0 | Others had the job after 9.2 to 9.6 s |
| Freeze a worker for 30 s, then let it go on | 2,912 | 0 | 0 | Its late answer was refused, 20 of 20 |
| `kill -9` the scheduler, half a record left in the journal | 228 | 0 | 0 | The next job went out after 0.2 to 1.3 s |
| npm says "wait 60 seconds" to one worker | 1,354 | 0 | 0 | Nobody asked npm anything for 60 s, 20 of 20 |

The last one runs with a limit of ten questions a second. Without any limit, four workers get a job in
the same instant, and a question that is already on its way cannot be called back.

## All of npm at once

4,773,892 jobs, one for every package there was on 2026-12-25, with names as long as the real ones.
The same scheduler, written plainly in Python in [`plain.py`](plain.py), does the same work. The two
took turns, five rounds each, on a laptop (Apple M3 Pro, 18 GB) that was busy with other things. The
middle value, and in brackets the lowest and the highest. `python -m scheduler.weigh 4773892 folder`,
2026-12-26.

| | C++ | Python |
|---|---|---|
| Time for a start, until it takes requests | 1.6 s (1.4 to 4.0) | 15.4 s (14.6 to 16.0) |
| Memory | 733 MB | 2,292 MB |
| Processor time for one job, all the way through | 72 µs (69 to 77) | 145 µs (127 to 148) |
| Jobs a second, one worker | 17,140 (14,635 to 18,476) | 11,327 (10,430 to 13,067) |

**So was C++ worth it?** For speed, no. npm changes about 1.5 packages a second, and both could do
thousands. It pays off in two places once every package is in the table: a third of the memory, and a
start that takes two seconds instead of fifteen, in which nobody gets any work. With only the updates
of the last few minutes in it, which is what the pipeline does today, the Python version would do just
as well.

## How far it is tested

Every rule of the table has a test of its own. A simulation goes through nights full of trouble, with
a clock that is only a number: workers die, answers come late, the power is cut in the middle of a
write. After every step it compares the table with a second, deliberately simple version of the same
rules: 500,000 nights, 60 million steps, no difference. The journal is cut at every single byte, given
holes of zeros, flipped bits and a full disk. The server is tested with workers that misbehave. From
outside, real processes are killed and frozen, and the pipeline's own poller and workers run on it
while it dies again and again.

That makes 57 tests in C++ and 16 with real processes. All of them pass in all four builds: the plain
one, and those that look for memory mistakes, undefined behaviour and unsafe use of threads. In the
last one, four of the sixteen failed at first. The checker asked another program for the name of every
function it had a question about, and the scheduler stood still meanwhile, for up to six seconds. On a
Mac, [`thread_checker.cc`](tests/thread_checker.cc) tells it to look for itself.

The drills and all the numbers are from a Mac. The tests have also passed on a small Linux with an ARM
processor. One of the 57 is about how a Mac saves to its disk, and is left out there.

**The power cuts are simulated. Nothing was unplugged.** The tests check that the disk is asked to save
after every write, and that the program stops when that fails. Whether the disk then really has
everything, only a real power cut could show.

## What it does not do

- **There is only one.** When it is down, everybody waits until it is back. There is no second copy
  that takes over, and the journal is on one disk.
- No login and no encryption. It belongs on a private network.
- No priorities. The job that has been due the longest goes first.

For a real service SQS is still the better choice. It runs on many machines and nobody has to look
after it. What SQS cannot do is keep one limit for all workers together, stop all of them at once,
and say exactly who has which job. That is why this exists.
