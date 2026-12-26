#!/bin/bash
# Put the function of outside.tf into one file for AWS, build/outside.zip. Run this before tofu.
# The two packages are the ones in our image, checked by the same fingerprints. Lambda has boto3
# already. The database library stays out: this function has no business with the records.
set -euo pipefail
cd "$(dirname "$0")"
out=$PWD/build/outside
rm -rf build && mkdir -p "$out"/feedlag/{adapters,core}
awk '/^[a-z]/ {ours = /^(orjson|prometheus-client)==/} ours' ../../release/requirements.txt >"$out.txt"
"${PYTHON:-python3}" -m pip install --quiet --disable-pip-version-check --no-compile \
  --require-hashes --only-binary=:all: --platform manylinux2014_aarch64 --python-version 3.13 \
  --target "$out" --requirement "$out.txt"
cd ../../src/feedlag
cp ./{__init__,books,metrics,outside,ports,status}.py "$out/feedlag"
cp core/*.py "$out/feedlag/core"
cp adapters/{__init__,aws}.py "$out/feedlag/adapters"
# The same content has to give the same file, or every apply would send it again.
cd "$out"
chmod -R a+rX .
find . -exec env TZ=UTC touch -t 202601010000 {} +
find . -type f | LC_ALL=C sort | TZ=UTC zip -qX "$out.zip" -@
