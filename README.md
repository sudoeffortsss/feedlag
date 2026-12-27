# feedlag

Writes down every update to the public npm registry, and checks against npm that none is missing.
When a version is removed, npm deletes its details. What was recorded here before that stays.

npm says that a package has changed before the details can be fetched. Ask right away and you get
the copy from before the update, with a friendly 200, or a 404 for a package that was just born. One
night we asked about 1,014 updates the moment we heard of them: 373 times it was the older copy, 47
times a 404. feedlag knows which revision it is waiting for, asks again until it has that one, and
never writes down an older copy.

![The status page: none lost, how many are not finished yet, and two graphs](docs/status-page.png)

The status page at 07:16 that morning. The night below was two runs, and this is the second one, a
little later.

## One night on the real feed

December 26, 2026, on a laptop, with at most two requests to npm a second.

| | From 00:19 to 05:37, New York time |
|---|---|
| Updates heard | 20,418, of 12,979 packages |
| Lost, compared with npm afterwards | **0** |
| Recorded | 20,336 |
| Taken down | 71 |
| Replaced by a newer update before we had asked, and that one is recorded | 11 |
| Kept copies of the 20,407 recorded or taken down, each one opened afterwards | all there |
| Asked about more than once, because the first answer was no use | 31 |
| From hearing of an update to having it | half of them in 26 s, 99% in 90 s, the slowest 215 s |
| The same for a new package, which we leave alone for 400 s | half of them in 402 s, the slowest 496 s |

In the busiest minute 217 updates came in, and with two requests a second they had to stand in line.

At two we stopped it and went on with a newer version. For 2 min 51 s nobody listened. The new one
began at the old place, so what happened in between is here too. The 871 updates heard around that
time had to wait longer than the table says, one of them for 16 minutes.

## What it saw that night

Counted again with today's rules, 123 of the 12,979 packages did one of the things it looks for. The
same account had published every version of 25 of them. Within six minutes it was no longer an owner
of any, and the only owner remaining had published none of them. npm lists today's owners and those
on the day of each version, but not when they changed. We had also recorded 59 versions, of 29
packages, that were removed that night, 30 of them less than two days old. npm no longer says who
published those or whether they run a script on install. We still have it, the publisher as a mark.

## Run it

You need Python 3.13 and MongoDB (`brew tap mongodb/brew && brew install mongodb-community`).

```sh
python3.13 -m venv .venv && .venv/bin/pip install .
.venv/bin/feedlag local
```

It starts at the newest update and shows how it is going on http://127.0.0.1:8080. It asks the real
npm, at most twice a second. Ctrl-C stops it, and the next start goes on from the same place.

```sh
source ~/.feedlag/env
.venv/bin/feedlag check
.venv/bin/feedlag story left-pad
.venv/bin/feedlag kept left-pad
.venv/bin/feedlag --help
```

`check` asks npm again, compares, and exits with 1 if something is lost. `story` prints every step of
every update of one package, and `kept` what the package looked like each time we asked.

## How it works

```mermaid
flowchart LR
  feed["npm's feed<br>left-pad is now at revision 195"] --> poller
  poller --> queue --> workers
  documents["npm's documents<br>may still say 194"] --> workers
  workers --> records[("records")]
  poller --> ledger[("ledger")]
  workers --> ledger
  ledger --> page["status page"]
  records --> check["check"]
  ledger --> check
  feed --> check
```

- **The poller saves its place last.** First it keeps the raw lines, then it queues them, then it
  opens a line for each in the ledger. Whenever the machine dies, some lines are read twice and none
  is skipped.
- **An answer is judged by its revision, not by its status.** An older one is put back for a few
  seconds, a 404 for a few minutes. Every update ends in one of three ways: recorded, taken down, or
  set aside with the reason.
- **A record is replaced only if it is still the one we compared with.** So two workers with the same
  package cannot undo each other's work, and every message may come twice, in any order.
- **The check does not trust any of this.** It reads the same stretch of the feed again and compares
  every package in it with what is stored.

What gets recorded: a package that was quiet for a year and publishes again, a new version that runs
a script on install, somebody who never published there before, a version without the proof of origin
that the one before had, changed owners, and versions that disappear.

## How do you know nothing is lost?

The commands need the development tools: `make env && . .venv/bin/activate`.

| What was tried | Result | Try it yourself |
|---|---|---|
| Half a minute of real traffic, in which many packages that belong together came out at once: each update handled the moment it is heard | 29 of 74 wrong | `python -m tools.right_away release/tapes/2026-12-25-74-updates.jsonl.gz` |
| The same traffic through the pipeline | 0 of 74 wrong | the same command |
| Each message three times, in any order | the records are the same, byte for byte | `pytest tests/unit/test_whole_run.py` |
| `kill -9` on a worker with an update in its hands, 20 times, against a simulated npm | 0 of 759 updates lost. Those in its hands were done 181 s later, at most 362 s | `python -m drills kill-worker --times 20` |
| The same, with workers that take each message off the queue before the work is done | 28 of 759 lost, so the count does notice | add `--careless` |
| The same, with our own scheduler as the queue | 0 of 760 lost, done 11 s later, at most 34 s. 3 were set aside, because we had killed three workers in a row over each of them | add `--scheduler scheduler/build/plain/scheduler` |

The poller, the scheduler, the database, the disk and everything at once got the same treatment. The
numbers are in [`drills`](drills/).

## What the real feed taught

The tests were green, and then it ran on the real feed. After an hour we went through the changes it
had named, and two kinds were wrong every time:

- **"Somebody new published this."** The packages had moved to publishing from GitHub Actions, and
  npm shows that as the publisher.
- **"This version now runs a script on install."** Since October 2026 npm puts an empty version
  `0.0.0-stage` into a new package while the first real one waits for approval. Compared with that,
  every first version has added everything.

The made-up packages in the tests had neither, because whoever made them up did not know. With the
rules corrected, the 4,397 versions of the first run give 1 new publisher where there were 143, and
1 added script where there were 6. Of the 18,370 versions that came out in the whole night, it named
20 for a new publisher, a new script or a missing proof of origin. We looked up every one of them in
npm's own documents, and all 20 are as it says. That is a fact and not a verdict: people do hand
packages over.

## What it does not do

- npm's feed shows only the last change of each package. If one changes twice before we have looked,
  nobody sees the revision in between. We look every 15 seconds, and still 173 revisions went by
  that way that night, next to 20,418 that we heard. What they changed is in the next one, unless
  that took it back. A line that npm writes down late is seen when we look back, within five
  minutes. "None is missing" means every update the feed has shown us.
- A new package takes minutes to appear among npm's documents, so we ask after 400 seconds. By then
  2 of the 1,050 new ones of that night had been taken down again. What was in them is not known
  here.
- Who published a version, and who owns a package, is stored as a mark made with a secret key and not
  as a name. The name of a package is kept as it is, and in `@ann/tool` the first half can be a
  person's account.
- npm calls every project that publishes from GitHub "GitHub Actions". Which repository a version was
  built from is not stored here, so a package that is suddenly published from somebody else's
  repository looks the same as before.
- It compares a version with the ones before it. A new package has none, so one that is bad from its
  first version looks like any other new one until it is taken down.
- Owners and removals only show if there is a copy from before. That night 2,350 packages had one.
- It does not tell good from bad. Six of the packages have an advisory for malicious code, but none
  of the six names a version that came out that night, so this night cannot say if it would help.
- There is one poller. If its machine dies, nothing is lost, but nothing new is heard until another
  one starts.
- On a working day npm is faster than we are. With two requests a second we fetch at most 1.75
  documents in that time. On Tuesday, December 22, from four in the morning to five in the afternoon
  in New York, 2.1 updates a second came in, worked out from the numbers in the feed. Then they pile
  up until the evening. None is lost, but the alarm for overdue ones rings. `--per-second 3` would be
  enough for such a day. npm draws the line at five million requests a month, 1.9 a second on
  average.
- Catching up takes long. The feed names a package only once, so after a missed day 52,000 packages
  wait to be fetched. Meanwhile new updates keep coming, 1.5 a second on average. That makes two days
  of catching up for one day missed. We have worked that out and not tried it.
- `feedlag local` never throws anything away. That night its folder grew by 43 MB an hour.
- It has run on a laptop, not on AWS yet. The files for it are here and have been tried against a
  stand-in.

## Who else does this

- [npm-follower](https://arxiv.org/abs/2308.12545) from Northeastern University kept the metadata and
  the code of every version, and counted 335,325 versions that were deleted between July 2022 and
  May 2023. npm's feed carried the whole document then. npm
  [took that out](https://github.com/orgs/community/discussions/152515) with its new interface, the
  [only one since May 2025](https://github.blog/changelog/2025-02-27-changes-and-deprecation-notice-for-npm-replication-apis/).
  Now the details have to be fetched from another place, and that place runs behind.
- [package-feeds](https://github.com/ossf/package-feeds) of the OpenSSF reads npm's list of the 200
  newest updates, by default every five minutes. When two of those lists do not overlap, it says that
  something may have been missed.

feedlag keeps no code, only small records. What it adds is the count at the end: every update the
feed has shown it is accounted for.

## What is where

| | |
|---|---|
| [`src/feedlag/core`](src/feedlag/core) | The decisions, as plain functions: what an answer means, how long to wait, what has changed |
| [`src/feedlag`](src/feedlag) | The poller, the workers, the check and the status page. [`ports.py`](src/feedlag/ports.py) says what they need from the outside |
| [`src/feedlag/adapters`](src/feedlag/adapters) | SQS, DynamoDB, S3 and MongoDB, and the same things in one folder or in memory. All of them pass the same tests |
| [`scheduler`](scheduler/) | Our own queue in C++, in place of SQS |
| [`drills`](drills/) | Breaking it on purpose, and counting |
| [`analysis`](analysis/) | The night above as three small tables, and six questions to them in SQL |
| [`tools`](tools/) | Recording real traffic and playing it back. `tools.first_answer` counts how often npm's first answer is the wrong one |
| [`monitor/alarms.yml`](monitor/alarms.yml) | When somebody should look |
| [`release`](release/) | How a new version goes out, and comes back by itself |
| [`k8s`](k8s/), [`infra`](infra/) | Where it runs |

On December 26, 2026 that was 7,213 lines of programs, 11,291 of tests and drills, and 2,147 of
configuration. Generated files, recordings and the ten schemas from Kubernetes are not counted.

`make env` and `make ci` run every check but two: `make cluster` needs kwok and kubectl, and
`make image` needs Docker. GitHub runs those as well.

## License

Copyright 2026 Cheng (Allen) Cai. All rights reserved. You may read this code and run it on your own computer. You may not use, copy, change, or redistribute it, or present it as your own work. See [LICENSE](LICENSE).

The ten files in [`k8s/schemas`](k8s/schemas/) come from Kubernetes and stay under the Apache
License 2.0.
