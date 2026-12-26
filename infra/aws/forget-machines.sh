#!/bin/bash
# Run every ten minutes on the main machine. A machine that AWS took back stays on the cluster's list
# for good, and so does every program that was on it. This takes a machine off the list that was
# silent at this look and also at the last one. Kubernetes then clears away what was on it.
#
# It is out here and not in the cluster, where some program would need the right to delete machines.
set -euo pipefail
last=${1:-/run/feedlag-silent}
touch "$last"

silent=$(kubectl get nodes --no-headers --selector '!node-role.kubernetes.io/control-plane' |
  awk '$2 ~ /^NotReady/ {print $1}' | sort)
comm -12 "$last" <(echo "$silent") | awk NF | xargs -r kubectl delete node
echo "$silent" > "$last"
