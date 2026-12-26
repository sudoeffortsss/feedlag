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

# The same program as a process of its own, through the adapter the pipeline uses.
python="${PYTHON:-../.venv/bin/python}"
if "$python" -c "import grpc" 2>/dev/null; then
  SCHEDULER="$PWD/build/$kind/scheduler" PYTHONPATH=../src:.. "$python" -m pytest -q tests
else
  echo "SKIPPED the end-to-end tests: $python has no grpcio (pip install '.[scheduler]')"
fi
