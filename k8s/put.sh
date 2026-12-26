#!/bin/bash
# Put the files in this folder on the cluster, or bring a running cluster up to date with them.
#
#   k8s/put.sh ghcr.io/owner/feedlag@sha256:0123...   the first time, say which version
#   k8s/put.sh                                        later, everything gets the workers' version
#
# A new version does not go out with this. That is what release/roll.py is for: it moves one worker
# first and watches it, then everything else, and takes all of it back if something is wrong.
set -euo pipefail
cd "$(dirname "$0")"
kubectl=${KUBECTL:-kubectl}

read -r image trial <<< "$($kubectl --namespace feedlag get deployment worker --ignore-not-found \
  --output jsonpath="{.spec.template.spec.containers[0].image} {.metadata.annotations['feedlag/rolling-from']}")"
if [ -n "${trial:-}" ]; then
  echo "a new version is on trial, come back when release/roll.py is done" >&2
  exit 1
fi
image=${image:-${1:-}}
if [ -z "$image" ]; then
  echo "nothing is running yet, so say which version: put.sh IMAGE" >&2
  exit 2
fi

$kubectl apply --filename namespace.yaml
$kubectl --namespace feedlag create configmap alarms --from-file=../monitor/alarms.yml \
  --dry-run=client --output yaml | $kubectl apply --filename -
sed "s|image: feedlag\$|image: $image|" ./*.yaml | $kubectl apply --filename -
