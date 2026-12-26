#!/bin/bash
# Build the scheduler and run every test: check.sh plain|address|undefined|thread
# The last three are builds in which the compiler watches for one kind of mistake while the tests run.
set -euo pipefail
cd "$(dirname "$0")"
kind="${1:-plain}"
case "$kind" in
  plain) checker="" slower=1 ;;
  address | undefined | thread) checker="$kind" slower=2 ;;
  *) echo "usage: check.sh plain|address|undefined|thread" >&2; exit 2 ;;
esac
# On macOS 26.6 the checkers of Xcode 26.3 hang or crash before an empty program has begun. Those of
# the Command Line Tools work.
tools=/Library/Developer/CommandLineTools
if [ -n "$checker" ] && [ -z "${CXX:-}" ] && [ -x "$tools/usr/bin/c++" ]; then
  export CXX="$tools/usr/bin/c++" SDKROOT="$tools/SDKs/MacOSX.sdk"
fi
# On Linux the thread checker gets every name from llvm-symbolizer. Where this is set, as in a login
# shell on Ubuntu, that program first asks a server about each library. That can take a minute and
# more, and the scheduler stands still meanwhile.
export DEBUGINFOD_URLS=

cmake -S . -B "build/$kind" -G Ninja -DCHECKER="$checker" >/dev/null
cmake --build "build/$kind" -j "${JOBS:-2}"
# The longest one takes 16 seconds on a laptop. One that hangs should say so, and not just use up
# the time of the whole job.
ctest --test-dir "build/$kind" --output-on-failure --timeout 300 -j "${JOBS:-2}"

# The same program as a process of its own, through the adapter the pipeline uses. That takes more
# than a minute each time. On a laptop it is worth it in the plain build and under the thread checker.
# GitHub, where CI is set, does it in all four.
if [ "$kind" != plain ] && [ "$kind" != thread ] && [ -z "${CI:-}" ]; then
  echo "SKIPPED the end-to-end tests in the $kind build. CI=1 $0 $kind runs them"
  exit 0
fi
python="${PYTHON:-../.venv/bin/python}"
if "$python" -c "import grpc" 2>/dev/null; then
  # Every wait and every deadline in these tests is multiplied by SLOWER, see tests/slower.py.
  SLOWER="${SLOWER:-$slower}" SCHEDULER="$PWD/build/$kind/scheduler" PYTHONPATH=../src:.. \
    "$python" -m pytest -q tests
elif [ -n "${CI:-}" ]; then
  echo "the end-to-end tests cannot run: $python has no grpcio" >&2
  exit 1
else
  echo "SKIPPED the end-to-end tests: $python has no grpcio (pip install '.[scheduler]')"
fi
