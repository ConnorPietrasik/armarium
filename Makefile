# Armarium. Dev box runs: venv, check, test, test-live, lint, doctor-local.
# The server-only targets (guest, sync, doctor, update) need root + libvirt and
# are documented in deploy/portcullis/RUNBOOK.md — they are thin wrappers here.

PY := .venv/bin/python
PIP := .venv/bin/pip
VENV_STAMP := .venv/.stamp
PY_BOOT := python3

# Same literal-env loader discipline as Servitor: `source` can execute a value that
# contains $(...), so each line is split on the first = and exported as one quoted word.
# The file stays optional on a dev box, and docker compose / systemd read the same bytes.
#
# The file is `$(ENV_FILE)`, not `.env`, because `deploy/setup.sh --env PATH` writes PATH into the unit's
# `EnvironmentFile=` and every script under deploy/ reads `$ARMARIUM_ENV_FILE`: make is one of the readers
# of the same fact, and a `make doctor` that opened `.env` while the service reads `/etc/armarium/
# armarium.env` reports about a deployment that is not running.
ENV_FILE := $(if $(ARMARIUM_ENV_FILE),$(ARMARIUM_ENV_FILE),.env)
ENV_LOAD := if [ -f $(ENV_FILE) ]; then while IFS= read -r line; do case "$$line" in [A-Za-z_]*) n=$${line%%=*}; v=$$(printf '%s' "$$line" | cut -s -d= -f2-); export "$$n=$$v" ;; esac; done < $(ENV_FILE); fi

# `test` and `integration` deliberately do NOT load the env file at all. AGENTS rule 18 is that a test
# must never see a developer's `.env`; exporting it is precisely that, one level above the cwd trick the
# subprocess tests use to dodge it, and `test/conftest.py` now refuses to run with ARMARIUM_* in the
# environment so the rule is enforced rather than remembered.

.PHONY: venv check test test-live lint format guest sync update doctor doctor-local deploy

$(VENV_STAMP): pyproject.toml
	$(PY_BOOT) -m venv .venv
	$(PIP) install --upgrade pip
	$(PIP) install -c constraints.txt -e '.[dev]'
	@true > $(VENV_STAMP)

# The stamp deliberately does not depend on constraints.txt: a fresh pin should be installed when the
# operator chooses (`rm -rf .venv` or `make update`), not silently in the middle of a `make check` that
# is supposed to be offline and take ten seconds.
venv: $(VENV_STAMP)

## re-pin constraints.txt from this venv, then run the gates and commit it with whatever the new
## versions needed. Deliberate, and it prints that it is deliberate.
lock: venv
	@{ echo "# The versions this suite passes on, pinned so a deploy cannot drift into a version nobody tested."; \
	   echo "#"; \
	   echo "# Refreshed by \`make lock\` on $$(date -u '+%Y-%m-%d %H:%M UTC') from $$(python3 -V)."; \
	   echo "# Run \`make check test integration lint\` before committing this file."; \
	   $(PIP) freeze | grep -E '^[A-Za-z0-9]' | grep -viE '^(armarium|pip|setuptools|wheel)([= ]|$)'; \
	 } > constraints.txt
	@echo "constraints.txt re-pinned from the current venv: run the four gates, then commit it"

## contract gates: env names and literal env loading, no hardcoded addresses/ports/paths, adapter
## contract completeness and inventory, role briefs, no chat path, pinned dependencies
check: venv
	$(PY) test/check_contract.py

## stub-only suite: unit + pipeline + mocks (no network, no VM, no model)
test: venv check
	$(PY) -m pytest test/unit test/pipeline test/mocks_test -v

## the same suite plus the API surface over the mock site + mock router
integration: venv
	$(PY) -m pytest test/integration -v

## the last mile: one real chapter translated + reviewed + fixed against the
## configured router (https://llm.pietrasik.top/v1). Never part of `make test`.
test-live: venv
	$(ENV_LOAD); ARMARIUM_LIVE=1 $(PY) -m pytest test/live -v -s

lint: venv
	.venv/bin/ruff check app adapters test deploy
	.venv/bin/python test/lint_python.py

format: venv
	.venv/bin/ruff check --fix app adapters test deploy
	.venv/bin/ruff format app adapters test

## local doctor: everything that is checkable without the server
doctor-local: venv
	$(ENV_LOAD); $(PY) -m app.doctor --local

## guest image build — SERVER ONLY (root, qemu, loop mounts, Arch bootstrap).
## See deploy/portcullis/RUNBOOK.md step 1; runs in a private mount namespace.
guest:
	@if [ "$$(id -u)" != 0 ]; then echo "needs root: sudo make guest (it builds a disk image)" >&2; exit 2; fi
	./deploy/guest/build.sh
	@echo "then: virsh define deploy/guest/domain.xml && virsh start armarium-guest" >&2
	@echo "      ./deploy/guest/local-loop.sh   # closes the loop against the booted guest" >&2

## one-way config sync to the VM (host side, server only)
sync:
	$(ENV_LOAD); ./deploy/sync.sh $(if $(DRY),--dry-run,)
	@echo "nothing new is pushed unless the guest disagrees; 'make sync DRY=1' reports the difference only"

update:
	$(ENV_LOAD); ./deploy/update.sh $(if $(REF),--ref $(REF),)$(if $(UNIT),--unit $(UNIT),)$(if $(DRY),--dry-run,)

doctor:
	@echo "the doctor is the deploy gate: green before a restart, and after every sync (step 8)"
	@if [ "$$(id -u)" != 0 ]; then echo "     not root: on the server this is 'sudo make doctor' — the unit, libvirt,"; \
	  echo "     'ufw status' and .env itself (root:armarium 0640 after setup.sh) all need it. Those checks"; \
	  echo "     SKIP without root, and a skipped check is not a pass."; fi
	$(ENV_LOAD); ./deploy/doctor.sh $(DOCTOR_ARGS)

## first install is documented, not scripted — the operator decisions (VM IP,
## image build, console watch on first boot, the portcullis merges) are load-bearing
deploy:
	@echo "no deploy script on purpose — see deploy/portcullis/RUNBOOK.md"
