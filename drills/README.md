# Breaking it on purpose

One command starts the whole pipeline on this machine, breaks one thing for real while it is
working, waits until it has recovered, and then counts what is missing.

```bash
make env
.venv/bin/python -m drills kill-worker --speed 10
.venv/bin/python -m drills kill-worker --times 20
```

The first line is only needed once. The second takes a minute and a half and shows that it works. The
third takes 18 minutes, like the first number below.

It needs MongoDB on this machine. It prints one line: when, what was broken, how many updates were
caught in it, how many seconds until the last of those was done, and how many updates were lost.
`--speed 10` makes every wait ten times shorter. `--help` has all the options.

| Drill | What really happens |
|---|---|
| `kill-worker` | `kill -9` on a worker that has an update in its hands |
| `freeze-worker` | a worker is stopped in the middle of a step for longer than the queue waits for it. When it wakes up, somebody else should have finished its update |
| `kill-poller` | `kill -9` on the poller just after npm handed it a page, so it dies between two of its four steps |
| `stop-database` | `kill -9` on MongoDB, and nothing there for two minutes |
| `cut-network` | for two minutes the database and npm neither refuse nor answer. A program has to notice by itself that it is waiting for nothing |
| `fill-disk` | not a byte left on the disk with the queue, the ledger, the records and the logs, for two minutes. It has a small disk of its own, made from a file, so it only works on a Mac |
| `npm-busy` | npm answers 429 and "come back in 60 seconds" to every question, for five minutes |
| `kill-everything` | the poller, the workers and the database get `kill -9` in the same moment |
| `kill-scheduler` | `kill -9` on the C++ scheduler while workers have jobs from it |

`kill-everything` is not a power cut. The operating system lives on and still writes to disk what it
was given. To see what a real power cut does, the machine itself has to go.

The pipeline that gets broken is always one of its own, started for this and thrown away afterwards.
If the settings of a running one are in the environment (`source ~/.feedlag/env`), the result is also
written into its ledger, and its status page shows it.

## What came out

On 26 December 2026, on one Mac with three workers. npm is the made-up one, except in the third row.
Each row is one run. `S` stands for `scheduler/build/plain/scheduler`, the C++ scheduler, and `T`
for `release/tapes/2026-12-26-one-hour.jsonl.gz`.

| What was done to it | Caught in it | Done after, typically | At most | Lost | `python -m drills …` | Commit |
|---|---|---|---|---|---|---|
| A worker killed, 20 times | 21 | 181 s | 362 s | **0** of 759 | `kill-worker --times 20` | a586ccb |
| The same, with workers that are known to lose updates | 27 | never | never | **28** of 759 | `kill-worker --times 20 --careless` | 6cf4b35 |
| The same, with recorded npm traffic | 19 | 181 s | 360 s | **0** of 354 | `kill-worker --times 20 --tape T` | c7bf86b |
| The same, with the C++ scheduler as the queue | 30 | 10.9 s | 34 s | **0** of 760 | `kill-worker --times 20 --scheduler S` | 75ba033 |
| A worker frozen for 200 s, 20 times | 55 | 180 s | 181 s | **0** of 6,363 | `freeze-worker --times 20 --speed 4 --aws` | 22a0861 |
| A worker frozen for 30 s, 20 times, with the C++ scheduler | 90 | 11.5 s | 14.1 s | **0** of 1,588 | `freeze-worker --times 20 --scheduler S --aws` | 280139a |
| The poller killed, 20 times, each time halfway through a page | 432 | 1.3 s | 1.8 s | **0** of 759 | `kill-poller --times 20` | 88c8461 |
| The C++ scheduler killed, 20 times | 70 | 1.9 s | 5.1 s | **0** of 759 | `kill-scheduler --times 20 --scheduler S` | 57abf7c |
| Everything killed at once, 20 times | 89 | 252 s | 362 s | **0** of 1,031 | `kill-everything --times 20` | 6fb1fb6 |
| The database gone for 120 s | 96 | 146 s | 146 s | **0** of 394 | `stop-database` | 14e2426 |
| The database gone for 60 s, 20 times in a row | 722 | 828 s | 1,454 s | **0** of 2,433 | `stop-database --times 20 --seconds 60` | f16147f |
| The disk full for 120 s, 3 times | 35 | 345 s | 472 s | **0** of 730 | `fill-disk --times 3` | 237f7d8 |
| The network gone for 120 s | 38 | 180 s | 180 s | **0** of 342 | `cut-network` | 7989c2f |
| npm says 429 for 60 s, 20 times in a row | 1,815 | 1,584 s | 2,209 s | **0** of 2,430 | `npm-busy --times 20 --seconds 60 --speed 4` | 14e2426 |
| npm says 429 for 60 s, 20 times in a row, with the C++ scheduler | 264 | 856 s | 1,481 s | **0** of 2,415 | `npm-busy --times 20 --seconds 60 --speed 4 --scheduler S` | 00f0e20 |

Not one record was wrong in any of them. In the fourth one 3 updates were set aside, because three workers
in a row had died on each of them.

What the C++ scheduler is good for shows in the last two rows. npm refused 74 questions in one and
73 in the other. But with the file as queue, 37 of them were asked after npm had already said
"wait", because each worker has to find that out for itself. With the C++ scheduler it was 3.

The seconds need some explaining:

- They run from the damage until the last update caught in it was done. For the poller, until it was
  reading again. For the scheduler, until it answered again.
- What a dead worker had in its hands waits until the queue gives it to somebody else. SQS and the
  file here take 180 seconds for that. The C++ scheduler expects a sign of life, and gives up on a
  worker after 10.
- "In a row" means 2 to 10 seconds between one outage and the next. That is trouble without an end,
  and what was caught early has to wait for the end of it.
- At `--speed 4`, a second on the wall counts as four. Starting a program takes as long as ever, so
  everything that gets killed was killed at the real speed.

## What runs

The programs are the real ones, each in its own process: `feedlag poll`, `feedlag work`, MongoDB.
npm is played by a small server that says what npm would say, late documents, 404s for new packages
and all, in the proportions measured on 2026-12-24. With `--tape` it plays back a recording of the
real npm instead (`tools/tape.py`). The queue and the ledger are files on this machine. With `--aws`
they are SQS and DynamoDB, on a stand-in that keeps them in memory. With
`--scheduler scheduler/build/plain/scheduler` the queue is the C++ scheduler.

A frozen worker shows where files are not the same thing as DynamoDB. If it is frozen in the middle of a
write, it still holds the lock on the ledger file, and everybody waits until it wakes up. A killed worker
lets go. So freezing is only a fair test with `--aws`.

## How to tell that nothing was lost

Three ways of looking, and none of them trusts the others:

1. Every line taken from the feed has come to an end in the ledger.
2. For every package npm lists, the stored revision is that one or a newer one.
3. Ask npm for every document again, build its record from nothing, and compare it with the stored
   one.

And one more question: for each update that is called done, was a copy of its record kept? Nothing in
the pipeline needs those copies, so nothing in it would miss them. The first run in the table was asked,
and not one was missing. The others are older than this question. In the day on the real npm it was
asked afterwards: 92,108 updates were done, and every copy was there.

A check that cannot fail proves nothing. So there is a control group: `--careless` uses a worker that
takes each message off the queue before the work is done, which is the usual mistake. The same 20
kills, the same 759 updates: it lost 28, the real worker none.

Of those 28, a drill sees only 27 in somebody's hands. The last one was taken off the queue, and its
worker died before it had written its name next to it in the ledger. So "caught in it" can be one or
two short. "Lost" never is, because it does not use what the drill saw. It goes through every update at
the end.

`--hasty` is the control group for the kept copies. That worker calls an update done and keeps the copy
five seconds later. It loses no update, but whoever kills it finds copies missing.

The tests also take one line out of the ledger, take one record out of the database, and change one
word in another, and expect to hear about it each time.
