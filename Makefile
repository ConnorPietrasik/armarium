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
ENV_LOAD := if [ -f .env ]; then while IFS= read -r line; do case "$$line" in [A-Za-z_]*) n=$${line%%=*}; v=$$(printf '%s' "$$line" | cut -s -d= -f2-); export "$$n=$$v" ;; esac; done < ./.env; fi

.PHONY: venv check test test-live lint format guest sync update doctor doctor-local deploy

$(VENV_STAMP): pyproject.toml
	$(PY_BOOT) -m venv .venv
	$(PIP) install --upgrade pip
	$(PIP) install -e '.[dev]'
	@true > $(VENV_STAMP)

venv: $(VENV_STAMP)

## contract gates: env names, no hardcoded addresses/ports/paths, adapter
## contract completeness, languages/ prompt files, fixture inventory
check: venv
	$(PY) test/check_contract.py

## stub-only suite: unit + pipeline + mocks (no network, no VM, no model)
test: venv check
	$(ENV_LOAD); $(PY) -m pytest test/unit test/pipeline test/mocks_test -v

## the same suite plus the API surface over the mock site + mock router
integration: venv
	$(ENV_LOAD); $(PY) -m pytest test/integration -v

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
	@echo "not implemented yet — run the steps in deploy/portcullis/RUNBOOK.md step 5 by hand," >&2
	@echo "then promote them into deploy/sync.sh once they have been done on the real host." >&2
	@exit 2

update:
	@echo "no update script on purpose yet — the first install is documented, not scripted."
	@echo "see deploy/portcullis/RUNBOOK.md step 7 (what 'update' is allowed to touch)."
	@exit 2

doctor:
	@echo "run it on the server, where the host checks are readable:"
	@echo "  $(PY) -m app.doctor          # host + guest: /opt/panel/.env, Traefik routes, VM firewall, allowlist"
	@echo "  make doctor-local            # the dev-box subset, everything else SKIPs"
	@echo "  $(PY) -m app.doctor --json   # for scripts"
	@echo "see deploy/portcullis/RUNBOOK.md step 8."
	@exit 2

## first install is documented, not scripted — the operator decisions (VM IP,
## image build, console watch on first boot, the portcullis merges) are load-bearing
deploy:
	@echo "no deploy script on purpose — see deploy/portcullis/RUNBOOK.md"
