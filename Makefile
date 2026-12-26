# Every check, in one command: make ci
#
# GitHub runs these same targets, one job each. There is no second list of steps to keep in step.
# First time on a new machine: make env

VENV  ?= .venv
PY    := $(VENV)/bin/python
CACHE ?= $(HOME)/.cache/feedlag

# Our own code, for the tools that need to be told.
TYPED := src tools drills release
TESTS := tests release
TAPES := cases $(wildcard release/tapes/*.jsonl.gz)
CLOUDS := $(notdir $(patsubst %/main.tf,%,$(wildcard infra/*/main.tf)))

export PYTHONPATH := src:.
# Provider plugins are large. They are downloaded once and kept outside the repository.
export TF_PLUGIN_CACHE_DIR := $(CACHE)/tofu/plugins

.PHONY: ci env lock lint types test scheduler replay infra workflows

ci: lint types test scheduler replay infra workflows

env:
	python3.13 -m venv $(VENV)
	$(PY) -m pip install --quiet --require-hashes -r release/requirements-dev.txt

lint:
	$(PY) -m ruff format --check .
	$(PY) -m ruff check .

types:
	$(PY) -m mypy $(TYPED)

test:
	$(PY) -m pytest $(TESTS)

# Four builds of the C++ scheduler: plain, and one for each kind of mistake the compiler can watch
# for while the tests run.
scheduler:
	@if [ -x scheduler/check.sh ]; then \
	  for kind in plain address undefined thread; do scheduler/check.sh $$kind || exit 1; done; \
	else echo "scheduler: SKIPPED, scheduler/check.sh does not exist yet"; fi

# The last gate before a release: the same traffic must end in exactly the same records.
replay:
	$(PY) -m release.replay check $(TAPES)

infra:
	tofu fmt -check -recursive infra
	@mkdir -p $(TF_PLUGIN_CACHE_DIR)
	@for cloud in $(CLOUDS); do \
	  echo "infra/$$cloud"; export TF_DATA_DIR=$(CACHE)/tofu/$$cloud; \
	  tofu -chdir=infra/$$cloud init -backend=false -input=false -no-color >/dev/null \
	    && tofu -chdir=infra/$$cloud validate -no-color \
	    && tofu -chdir=infra/$$cloud test -no-color || exit 1; \
	done

workflows:
	actionlint

# Pin every package, with the fingerprint of every file, after changing pyproject.toml.
lock:
	$(VENV)/bin/pip-compile --quiet --generate-hashes --strip-extras --no-emit-index-url \
	  --no-header -o release/requirements.txt pyproject.toml
	$(VENV)/bin/pip-compile --quiet --generate-hashes --strip-extras --no-emit-index-url \
	  --no-header --extra dev -c release/requirements.txt -o release/requirements-dev.txt \
	  pyproject.toml
