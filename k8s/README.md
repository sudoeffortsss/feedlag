# On Kubernetes

Three small machines do not need Kubernetes. It is here for one thing: when a machine is gone, its
worker starts again on another one, and nobody has to be awake for that. The worker machines are
spare ones that AWS may take back at any moment, so this happens.

| File | What it runs | The decision in it |
|---|---|---|
| `poller.yaml` | one poller | `Recreate`: the old one is gone before the new one starts, so there are never two |
| `worker.yaml` | three workers | a Deployment, because a StatefulSet does not replace a pod whose machine has vanished |
| `check.yaml` | once a day, both books against npm | no second attempt: it would find the repaired state and hide the failure |
| `status.yaml` | the page that shows how it is going, and the numbers for the alarms | the work goes on without it, so its absence is an alarm of its own |
| `prometheus.yaml` | the numbers and the alarms | it asks Kubernetes which pods exist, so a replaced worker needs no new settings |
| `put.sh` | puts all of it on a cluster | never changes which version runs; `release/roll.py` does that for all programs together, one worker first |

When a machine is gone, its worker starts somewhere else after one and a half to two minutes: 50
seconds until Kubernetes calls the machine unreachable (its default), the 30 in these files, where the
default is 300, and then the start. The updates the worker had in its hands come back from the queue
after three minutes at the latest. These are the settings added up, not measured yet. AWS announces two
minutes ahead that it wants a spare machine back, but no worker hears of it. Only the group of machines
reacts, and starts another one.

## Putting it on a cluster

```bash
kubectl create namespace feedlag
kubectl -n feedlag create configmap feedlag --from-env-file=settings.env   # the four below
kubectl -n feedlag create secret generic feedlag --from-env-file=secrets.env
k8s/put.sh ghcr.io/OWNER/feedlag@sha256:...
```

`settings.env` has `FEEDLAG_QUEUE_URL`, `FEEDLAG_TABLE`, `FEEDLAG_BUCKET` and `AWS_DEFAULT_REGION`.
`secrets.env` has `FEEDLAG_MONGO_URI` and `FEEDLAG_PEOPLE_KEY`. On AWS, `infra/aws` creates both.

## Checked how

`pytest k8s` holds the files against the schemas of Kubernetes 1.37 and against each other: the
settings are ones the programs read, the workers can ask twice as often as updates come in, a worker
that is told to stop can finish what it has, every program gets five minutes to start, and nothing
runs as root. `put.sh` is tested with a stand-in for `kubectl`.

Kubernetes 1.37.4 itself has taken all of these files, started the pods and rolled versions out and
back. That was with [kwok](https://kwok.sigs.k8s.io), where the control plane is real and the machines
are not. So the files are right, and no program of ours has run on a cluster yet.
