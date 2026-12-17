PY := .venv/bin/python
PIP := .venv/bin/pip
VENV_STAMP := .venv/.stamp
PY_BOOT := python3

ENV_FILE := $(if $(ARMARIUM_ENV_FILE),$(ARMARIUM_ENV_FILE),.env)
ENV_LOAD := if [ -f $(ENV_FILE) ]; then while IFS= read -r line; do case "$$line" in [A-Za-z_]*) n=$${line%%=*}; v=$$(printf '%s' "$$line" | cut -s -d= -f2-); export "$$n=$$v" ;; esac; done < $(ENV_FILE); fi

.PHONY: venv check test test-live lint format openapi guest sync update doctor doctor-local deploy compose image up down ps logs blocklist

$(VENV_STAMP): pyproject.toml
	$(PY_BOOT) -m venv .venv
	$(PIP) install --upgrade pip
	$(PIP) install -c constraints.txt -e '.[dev]'
	@true > $(VENV_STAMP)

venv: $(VENV_STAMP)

blocklist:
	./deploy/guest/blocklist.py --guest

lock: venv
	@{ echo "# The versions this suite passes on, pinned so a deploy cannot drift into a version nobody tested."; \
	   echo "#"; \
	   echo "# Refreshed by \`make lock\` on $$(date -u '+%Y-%m-%d %H:%M UTC') from $$(python3 -V)."; \
	   echo "# Run \`make check test integration lint\` before committing this file."; \
	   $(PIP) freeze | grep -E '^[A-Za-z0-9]' | grep -viE '^(armarium|pip|setuptools|wheel)([= ]|$)'; \
	 } > constraints.txt
	@echo "constraints.txt re-pinned from the current venv: run the four gates, then commit it"

check: venv
	$(PY) test/check_contract.py
	$(PY) test/export_openapi.py --check

## the HTTP contract for client codegen: the app built over an in-memory DB, so the
## schema comes from the route annotations with no guest, no state and no .env.
## Committed — the diff of this file is the review surface for an API change, and
## `make check` fails while it is stale.
openapi: venv
	$(PY) test/export_openapi.py

test: venv check
	$(PY) -m pytest test/unit test/mocks_test -v

integration: venv check
	$(PY) -m pytest test/integration -v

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
	@if [ "$$(id -u)" != 0 ]; then echo "needs root: sudo make guest (it builds a disk image)" >&2; exit 2; fi
	./deploy/guest/build.sh
	@echo "then: virsh define deploy/guest/domain.xml && virsh start armarium-guest" >&2
	@echo "      ./deploy/guest/local-loop.sh   # closes the loop against the booted guest" >&2

sync:
	$(ENV_LOAD); ./deploy/sync.sh $(if $(DRY),--dry-run,)
	@echo "nothing new is pushed unless the guest disagrees; 'make sync DRY=1' reports the difference only"

update:
	$(ENV_LOAD); ./deploy/update.sh $(if $(REF),--ref $(REF),)$(if $(DRY),--dry-run,)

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
