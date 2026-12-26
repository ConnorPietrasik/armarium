PY := .venv/bin/python
PIP := .venv/bin/pip
VENV_STAMP := .venv/.stamp
PY_BOOT := python3

# Deps age floor (Servitor's IMAGE_MAX_AGE_DAYS shape): the deps layer re-resolves at most once
# per this many days. `image` resolves ARMARIUM_DEPS_MAX_AGE_DAYS — command line > .env > shell
# environment > 7 — and `update` forwards a command-line value to deploy/update.sh as
# --deps-max-age; both pass the current epoch bucket (deploy/deps_bucket.sh, the one place
# the value is validated and the bucket computed) as a build arg. `make -e` does not change
# this: it only overrides makefile assignments, of which there are none for this variable, so
# $(origin) reports "environment" either way and .env still beats the shell.

ENV_FILE := $(if $(ARMARIUM_ENV_FILE),$(ARMARIUM_ENV_FILE),.env)
ENV_LOAD := if [ -f $(ENV_FILE) ]; then while IFS= read -r line; do case "$$line" in [A-Za-z_]*) n=$${line%%=*}; v=$$(printf '%s' "$$line" | cut -s -d= -f2-); export "$$n=$$v" ;; esac; done < $(ENV_FILE); fi

# REPLACE=1 forwards --replace to build.sh and register.sh from the guest target: build.sh
# destroys a live guest once the replacement image is proven, register.sh then repoints it.
# Exported so the recipe reads it from the environment instead of embedding the value in shell quoting.
REPLACE ?=
export REPLACE

.PHONY: venv check test test-live lint format openapi guest sync update doctor doctor-local deploy compose image up down ps logs blocklist

# Wipe first: a reused venv keeps whatever satisfies the ranges, so a pyproject edit would
# otherwise leave the old releases in place and the "float" would never happen.
$(VENV_STAMP): pyproject.toml
	rm -rf .venv
	$(PY_BOOT) -m venv .venv
	$(PIP) install --upgrade pip
	$(PIP) install -e '.[dev]'
	@true > $(VENV_STAMP)

venv: $(VENV_STAMP)

blocklist:
	./deploy/guest/blocklist.py --guest

check: venv
	$(PY) test/check_contract.py
	$(PY) test/export_openapi.py --check

## the HTTP contract for client codegen: the app built over an in-memory DB, so the
## schema comes from the route annotations with no guest, no state and no .env.
## Committed — the diff of this file is the review surface for an API change, and
## `make check` fails while it is stale.
openapi: venv
	$(PY) test/export_openapi.py

## -n auto: the suites are process-local (tmp_path DBs, ephemeral ports, per-worker globals), so
## they split across cores; test-live stays serial, it drives one real guest and one real router.
test: venv check
	$(PY) -m pytest test/unit test/mocks_test -v -n auto

integration: venv check
	$(PY) -m pytest test/integration -v -n auto

test-live: venv
	$(ENV_LOAD); ARMARIUM_LIVE=1 $(PY) -m pytest test/live -v -s

lint: venv
	.venv/bin/ruff check app adapters test deploy
	.venv/bin/ruff format --check app adapters test deploy

format: venv
	.venv/bin/ruff check --fix app adapters test deploy
	.venv/bin/ruff format app adapters test deploy

doctor-local: venv
	$(ENV_LOAD); $(PY) -m app.doctor --local

guest:
	@if [ "$$(id -u)" != 0 ]; then echo "needs root: sudo make guest (it builds a disk image and defines the domain)" >&2; exit 2; fi
	@replace_flag=""; case "$$(printf '%s' "$${REPLACE:-}" | tr '[:upper:]' '[:lower:]')" in \
	    ""|0|no|false|off) ;; \
	    1|yes|true|on) replace_flag=--replace ;; \
	    *) echo "unknown REPLACE value: '$${REPLACE:-}' (use 1/yes/true/on, or 0/no/false/off)" >&2; exit 2 ;; \
	  esac; \
	  ./deploy/guest/build.sh $$replace_flag && ./deploy/guest/register.sh $$replace_flag && echo "then: ./deploy/guest/local-loop.sh   # closes the loop against the booted guest" >&2

sync:
	$(ENV_LOAD); ./deploy/sync.sh $(if $(DRY),--dry-run,)
	@echo "nothing new is pushed unless the guest disagrees; 'make sync DRY=1' reports the difference only"

update:
	$(ENV_LOAD); ./deploy/update.sh $(if $(REF),--ref $(REF),) $(if $(DRY),--dry-run,) $(if $(FORCE),--force,) $(if $(filter command line,$(origin ARMARIUM_DEPS_MAX_AGE_DAYS)),--deps-max-age $(ARMARIUM_DEPS_MAX_AGE_DAYS),)

doctor:
	@echo "the doctor is the deploy gate: green before a restart, and after every sync"
	@if [ "$$(id -u)" != 0 ]; then echo "     not root: on the server this is 'sudo make doctor' — libvirt,"; \
	  echo "     'ufw status' and .env itself (root 0600 after setup.sh) all need it. Those checks"; \
	  echo "     SKIP without root, and a skipped check is not a pass."; fi
	$(ENV_LOAD); ./deploy/doctor.sh $(DOCTOR_ARGS)

deploy:
	@echo "there is no deploy script on purpose: the app is three compose services, so the update path is";
	@echo "'deploy/update.sh' (build, up, wait for a heartbeat, doctor). See deploy/portcullis/RUNBOOK.md."

# The image, the stack, and the three things an operator reaches for. compose reads .env itself for
# both interpolation and env_file, so these need a configured checkout and nothing else: a .env
# copied straight from .env.example is completed here, so `make up` works on a fresh dev box.
compose:
	@test -f .env || { echo "no .env here: run sudo deploy/setup.sh first" >&2; exit 2; }
	@grep -q '^ARMARIUM_IMAGE_TAG=..' .env || { t=$$(git rev-parse --short HEAD 2>/dev/null || echo dev); \
	  sed -i "s/^ARMARIUM_IMAGE_TAG=.*/ARMARIUM_IMAGE_TAG=$$t/" .env; echo "  set ARMARIUM_IMAGE_TAG=$$t (the checkout's sha)"; }
	@grep -q '^ARMARIUM_EDGE_KEY=..' .env || { k=$$(od -An -N48 -tx1 /dev/urandom | tr -d ' \n'); \
	  sed -i "s/^ARMARIUM_EDGE_KEY=.*/ARMARIUM_EDGE_KEY=$$k/" .env; \
	  echo "  generated ARMARIUM_EDGE_KEY: the container binds 0.0.0.0 and the app refuses a wildcard bind without it"; }

image: compose
	@case "$(origin ARMARIUM_DEPS_MAX_AGE_DAYS)" in \
	  "command line") max_age="$(ARMARIUM_DEPS_MAX_AGE_DAYS)" ;; \
	  *) $(ENV_LOAD); max_age="$${ARMARIUM_DEPS_MAX_AGE_DAYS:-7}" ;; \
	esac; \
	max_age=$${max_age%\"}; max_age=$${max_age#\"}; max_age=$${max_age%\'}; max_age=$${max_age#\'}; \
	bucket=$$(./deploy/deps_bucket.sh "$$max_age") || exit 2; \
	export ARMARIUM_DEPS_BUCKET="$$bucket"; \
	echo "deps bucket $$ARMARIUM_DEPS_BUCKET (re-resolves every $$max_age days)"; \
	docker compose build

# Always builds first: the image is local-only (no registry), so an unbuilt tag cannot be pulled.
up: image
	docker compose up -d

down: compose
	docker compose down

ps: compose
	docker compose ps

logs: compose
	docker compose logs -f --tail=200
