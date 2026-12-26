#!/bin/bash
# Build the scheduler and run every test: check.sh plain|address|undefined|thread
# The last three are builds in which the compiler watches for one kind of mistake while the tests run.
set -euo pipefail
cd "$(dirname "$0")"
kind="${1:-plain}"
case "$kind" in
  plain) checker="" ;;
  address | undefined | thread) checker="$kind" ;;
  *) echo "usage: check.sh plain|address|undefined|thread" >&2; exit 2 ;;
esac
cmake -S . -B "build/$kind" -G Ninja -DCHECKER="$checker" >/dev/null
cmake --build "build/$kind" -j "${JOBS:-2}"
ctest --test-dir "build/$kind" --output-on-failure -j "${JOBS:-2}"
