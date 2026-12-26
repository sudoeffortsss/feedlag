# Every check, in one command: make ci
#
# GitHub runs these same targets, one job each. There is no second list of steps to keep in step.
# First time on a new machine: make env

VENV  ?= .venv
PY    := $(VENV)/bin/python
CACHE ?= $(HOME)/.cache/feedlag

TAPES := cases $(wildcard release/tapes/*.jsonl.gz)
CLOUDS := $(notdir $(patsubst %/main.tf,%,$(wildcard infra/*/main.tf)))
KINDS ?= plain address undefined thread
TARGET ?= programs
IMAGE ?= feedlag

export PYTHONPATH := src:.
# Provider plugins are large. They are downloaded once and kept outside the repository.
export TF_PLUGIN_CACHE_DIR := $(CACHE)/tofu/plugins

.PHONY: ci env lock lint types test scheduler replay infra workflows cluster image

ci: lint types test scheduler replay infra workflows

env:
	python3.13 -m venv $(VENV)
	$(PY) -m pip install --quiet --require-hashes -r release/requirements-dev.txt
	$(PY) -m pip install --quiet --no-deps --editable .

lint:
	$(PY) -m ruff format --check .
	$(PY) -m ruff check .

# What these two look at is in pyproject.toml.
types:
	$(PY) -m mypy

# It says what it skipped, and why.
test:
	$(PY) -m pytest -rs

# Four builds of the C++ scheduler: plain, and one for each kind of mistake the compiler can watch
# for while the tests run.
scheduler:
	@for kind in $(KINDS); do \
	  PYTHON="$(abspath $(PY))" scheduler/check.sh $$kind || exit 1; \
	done

# The last gate before a release: the same traffic must end in exactly the same records.
replay:
	$(PY) -m release.replay check $(TAPES)

# Form and plan of every cloud, without an account. Then AWS is built for real, on a stand-in.
infra:
	@test -n "$(CLOUDS)" || { echo "infra: no cloud found"; exit 1; }
	tofu fmt -check -recursive infra
	@for pack in $(wildcard infra/*/pack-*.sh); do PYTHON="$(abspath $(PY))" bash $$pack || exit 1; done
	@mkdir -p $(TF_PLUGIN_CACHE_DIR)
	@for cloud in $(CLOUDS); do \
	  echo "infra/$$cloud"; export TF_DATA_DIR=$(CACHE)/tofu/$$cloud; \
	  tofu -chdir=infra/$$cloud init -backend=false -input=false -no-color >/dev/null \
	    && tofu -chdir=infra/$$cloud validate -no-color \
	    && tofu -chdir=infra/$$cloud test -no-color || exit 1; \
	done
	$(PY) -m pytest infra

workflows:
	actionlint

# Releases on the real control plane of Kubernetes. Needs kwok, kubectl and six minutes, so it is not
# part of `ci`. GitHub does this one and the next with every push.
cluster:
	$(PY) -m pytest release/try_on_kubernetes.py

# Needs Docker.
image:
	docker build --target $(TARGET) --tag $(IMAGE) .
	docker run --rm --read-only $(IMAGE) --help

# Pin every package, with the fingerprint of every file, after changing pyproject.toml.
lock:
	$(VENV)/bin/pip-compile --quiet --generate-hashes --strip-extras --no-emit-index-url \
	  --no-header -o release/requirements.txt pyproject.toml
	$(VENV)/bin/pip-compile --quiet --generate-hashes --strip-extras --no-emit-index-url \
	  --no-header --extra dev --extra scheduler -c release/requirements.txt \
	  -o release/requirements-dev.txt \
	  pyproject.toml
