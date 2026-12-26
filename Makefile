# Every check but two, in one command: make ci
#
# GitHub runs these same targets, and `cluster` and `image` as well. There is no second list of steps
# to keep in step.
# First time on a new machine: make env

VENV  ?= .venv
PY    := $(VENV)/bin/python
CACHE ?= $(HOME)/.cache/feedlag

TAPES := cases $(wildcard release/tapes/*.jsonl.gz)
KINDS ?= plain address undefined thread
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

# Form and plan, without an account. Then all of it is built for real, on a stand-in for AWS.
infra: export TF_DATA_DIR := $(CACHE)/tofu/aws
infra:
	@mkdir -p $(TF_PLUGIN_CACHE_DIR)
	tofu fmt -check -recursive infra
	PYTHON="$(abspath $(PY))" infra/aws/pack-outside.sh
	tofu -chdir=infra/aws init -backend=false -input=false -no-color >/dev/null
	tofu -chdir=infra/aws validate -no-color
	tofu -chdir=infra/aws test -no-color
	$(PY) -m pytest infra

workflows:
	actionlint

# Releases on the real control plane of Kubernetes. Needs kwok, kubectl and six minutes, so it is not
# part of `ci`. GitHub does this one and the next with every push. It ends with the first failure: the
# rest would wait for a cluster that is broken, and pytest gives its reasons only at the end.
cluster:
	$(PY) -m pytest -x release/try_on_kubernetes.py

# Needs Docker.
image:
	docker build --tag $(IMAGE) .
	docker run --rm --read-only $(IMAGE) --help

# Pin every package, with the fingerprint of every file, after changing pyproject.toml.
lock:
	$(VENV)/bin/pip-compile --quiet --generate-hashes --strip-extras --no-emit-index-url \
	  --no-header -o release/requirements.txt pyproject.toml
	$(VENV)/bin/pip-compile --quiet --generate-hashes --strip-extras --no-emit-index-url \
	  --no-header --extra dev --extra scheduler -c release/requirements.txt \
	  -o release/requirements-dev.txt \
	  pyproject.toml
