# Getting a new version out

```
you start it ─► every check, and the image ─────► one worker ─► the others ─► poller and the rest
                    │                                 │  10 min      │ one at a time      │  5 min
                    └─ stops here                     └──────────────┴── trouble: everything goes back
```

The C++ scheduler is not in the image, so a release does not wait for its checks.

**`replay.py`** is the last check. It sends recorded npm traffic through the real poller and worker
and compares the records with the ones we keep in `expected/`, byte for byte. A recording mostly
holds ordinary traffic, so `cases.py` adds a made-up stretch in which every awkward thing happens
once. If records are meant to change, `python -m release.replay accept` writes the new ones, and the
difference is in the commit for everybody to read.

**`roll.py`** runs on the main machine, not in the image it replaces. A broken version cannot take
the way back down with it.

| what goes wrong | what happens |
|---|---|
| the new version does not start, or falls over | back to the old one, only one worker ever had it |
| it runs but does nothing | the same. No alarm would tell, because the other workers do its share |
| an alarm rings, or nobody answers when we ask | back. If it was ringing before, nothing starts |
| only the new poller is bad | everything goes back, the workers too |
| one answer from Kubernetes gets lost | asked again, up to three times |
| `roll.py` itself dies | Kubernetes stays at the one new worker for a day. The next run first goes back |
| AWS takes a machine away in the last minutes | nothing. Two at once: back |
| the old version does not come up either | it stops, and the release on GitHub ends red. A person is needed |

**When the new version is there to end an alarm**, it would never get past it. So name the alarm:

```sh
gh workflow run release -f despite=WorkersFail
```

Several go in quotes, with a space between them: `-f despite="WorkersFail UpdatesOverdue"`. What is
named counts for nothing then, at the start and on the way. Any other still stops the release or
takes it back. No word stands for all of them, so each one has to be named. The alarm about too many
questions to npm never counts: another version cannot take back what we asked last week.

## How it was tried

- `test_roll.py` has a pretend cluster on a clock that jumps, and kills the script at every single
  command of a release. The pretend cluster follows the rules in Kubernetes' own source.
- `try_on_kubernetes.py` checks that we read those rules right. It does releases on the real control
  plane of Kubernetes 1.37.4, with pretended machines (`make cluster`).
- It has not been on AWS yet.
