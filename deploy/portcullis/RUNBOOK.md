This file used to be a deploy runbook; it is now a decision note about whether to containerise Armarium.

Armarium is a self-hosted Chinese→English novel scraper/translator. App = FastAPI + SQLite + object store + queue loop in a process. Scraper VM = KVM guest, only egress, runs translation agents. Deploys to Portcullis home-server fleet (panel repo `~/Desktop/AgentStuff/portcullis`).

Previous file: 492-line deploy runbook. Deleted — never run against a server, duplicated `deploy/setup.sh`, described a deploy shape now in question.

Whether the app should be a container is open. Next agent session (human or AI) should pick up the question and the investigation below.

## Open question

Is Armarium’s app a container? Undecided. Nothing changed. Current state: host process — `deploy/systemd/armarium.service`, `User=armarium`, `python -m app.main --role all` from `/opt/armarium-repo`.

## Finding (argues against current shape)

Portcullis documents “add an app” as a container: `README.md:84` (new app = compose service on network “edge” + router/service in `compose/traefik/dynamic/` + optional Authelia rule → `make update`), `docs/RUNBOOK.md` “Add an app” (demonstrated with `jellyfin` compose service).

Host processes are exceptions with stated reasons: `panel-api` (`docs/ARCHITECTURE.md:32`: “has to be on the host (GPU metrics from `/sys` and `sudo -n panel-do`)”; `AGENTS.md:17`: “FastAPI host service (systemd, user: panel)”), `panel-ddns` (systemd timer). Armarium has neither reason.

Precedent for Armarium’s shape (web app, `/models` bind mount, state dir) in `compose/docker-compose.yml:85` (`panel-web`): `build: ./panel-frontend` (local build, no registry), `restart: unless-stopped`, healthcheck, `panel.manage=true` label, `networks: [edge]`, bind mount `- /models/gen-output:/gen:ro`. Armarium differs only in npm build. Python web app with SQLite = easiest container in stack.

## Why app doesn’t need host process

Verified by inspection: app needs nothing from host. `app/main.py`, `app/api/ui.py`, `app/worker.py` import FastAPI, uvicorn, sqlite3, threading, `socket` (for `gethostname()`). Only `subprocess` call in app: adapter check (see below). All `ufw`, `virsh`, `systemctl`, `docker network inspect` calls in codebase are in `app/doctor_host.py` (doctor’s host half, run from host checkout).

## Obsolete if we containerise

~300 lines (not whole `deploy/`):

- `deploy/systemd/armarium.service` (37 lines) → compose block
- `deploy/setup.sh` “the service: user, unit, and what it is allowed to write” (~68/470 lines; other 5 sections survive: packages, state dirs, secrets, libvirt network, 2× firewall rules)
- `deploy/portcullis/fragments.md` §6 “update flow’s `08-update.sh` tail” (~55/268 lines; `make update` does it)
- `app/doctor_host.py` `systemd_unit` + `unit_state_paths` checks (~90 lines)
- `deploy/update.sh` “restage venv and restart unit” → rebuild

Gains: panel Services view (`panel.manage` label, host process can’t get), `make update` lifecycle + snapshot rollback, restart policy, healthcheck.

## Container won’t fix

`app/adapter_loop.py:309` runs model-written Python unconditionally in app process (local run always happens; guest run best-effort). Runs in child with only AST name gate (`adapters/registry.check_source`) + env allowlist. No seccomp/netns/fs confinement. Can open DB, make outbound requests. Container won’t fix: app needs egress to model router and guest → container inherits both. Fix: separate throwaway no-egress sandbox, or move check to guest.

## Container won’t change

Edge credential still required (`ARMARIUM_EDGE_KEY`). Neighbouring container on `edge` network can reach app by IP, bypass Traefik. Re-check as necessary after as before.

## Orthogonal (don’t touch)

`deploy/guest/` (~1,770 lines): image build (`build.sh`, `pins.json`, `domain.xml.in`), egress proxy, nftables policy, 5 guest systemd units, boot unit, `local-loop.sh` (only e2e harness), `parse_env.py`. Scraper VM stays KVM guest whatever app runs on: reads hostile HTML on model’s behalf, needs kernel-enforced egress confinement. Same reason Portcullis’ `servitor` is a VM. Container question doesn’t touch this.

Also survives: `deploy/portcullis/traefik-dynamic/` (route + middleware; upstream → compose service name, `__ARMARIUM_EDGE_KEY__` stays), `deploy/portcullis/authelia-rule.yml`, `fragments.md` §1-5, `deploy/doctor.sh`, `sync.sh`, `survey.sh`, `ufw_rule.sh`. Don’t wipe `deploy/`: guest build + most host prep unaffected.

## Stranded refs to fix deliberately

Deleting the runbook left 22 code refs to a file with no steps:

- `deploy/setup.sh` ×11 (“RUNBOOK step 3”, “RUNBOOK steps 1-2”, “RUNBOOK step 6”)
- `app/doctor_host.py` ×5 (“RUNBOOK step 3; prove it from inside the guest”, “RUNBOOK step 6”)
- `app/doctor.py` ×2
- `app/env.py` ×1
- `Makefile` ×1 (`deploy/portcullis/RUNBOOK.md`)
- `test/unit/test_doctor_host.py` ×1 (a failure-message string)
- `deploy/portcullis/panel-do/armarium_actions.go` ×1 (“the way the RUNBOOK’s step 7 says”)

Most → “run `deploy/doctor.sh`” (prints the fix). Step numbering load-bearing only in these strings.

Deleted `test_every_check_the_runbook_table_promises_exists` (`test/unit/test_doctor_host.py`): parsed runbook Step 8 table to cross-check doctor check names. Bad idea: unit test parsing prose when doctor knows its own check names.

## Also worth knowing

`TODO.txt`: 5 open items, all translation pipeline, none deploy: word-count politeness budget, immutability, deterministic checks (raw char can be correct for some shapes), remove tool-call budget, remove `thinking: auto` behaviour.

`AGENTS.md`: binding rules — no capability caps in translation path; app does no auth (Traefik injects edge credential, app re-checks on all routes except `/healthz`); 2 ports, only UI port routed; scraper VM only thing with internet.

## Recommendation

The finding argues for containerising; the cheap moment to change is now, before first server deploy.
