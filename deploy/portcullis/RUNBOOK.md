# Should Armarium’s app be a Docker container or remain three host processes run by systemd?

Currently three host processes: `deploy/systemd/armarium@.service` instantiated as `ui`, `submit` and `worker`, `User=armarium`, `python -m app.main --role %i` from `/opt/armarium-repo`.

## Finding (argues against current shape)

Portcullis documents “add an app” as a container: **New app** = compose service on network “edge” + router/service in compose/traefik/dynamic/ + optional authelia rule → `make update` (Portcullis/README.md:84), and its docs/RUNBOOK.md “Add an app” demonstrates it with a jellyfin compose service.

Systemd processes are the exception there, for stated reasons: panel-api “has to be on the host (GPU metrics from /sys and `sudo -n panel-do`)” (Portcullis/docs/ARCHITECTURE.md:32), “FastAPI host service (systemd, user: panel; …)” (Portcullis/AGENTS.md:17), and panel-ddns is a systemd timer. Armarium has neither reason.

The precedent for Armarium’s shape — web app, bind-mounted `/models`, a state dir — is the “panel-web” compose service at Portcullis/compose/docker-compose.yml:85: `build: ./panel-frontend` (local build, no registry), `restart: unless-stopped`, healthcheck, `panel.manage=true` for the Services view, `networks: [edge]`, and a `/models/gen-output:/gen:ro` bind mount. panel-web needs an npm build; Armarium has no build step at all, so it is the easier container in that stack.

## Why the app doesn’t need a host process

Nothing the app runs needs the host. The host-facing calls — `ufw`, `virsh`, `systemctl`, the unit and its state paths — all live in `app/doctor_host.py`, the doctor’s host half, run by an operator from a host checkout. The app’s own children are `app/guest/agent.py`, guest-side (`pi`, `systemctl try-reload-or-restart armarium-proxy.service`), and `app/guest_evidence.py`’s adapter-check child, which a container can spawn too.

## Obsolete if we containerise

Total ~280 lines, not the whole `deploy/` directory.

- `deploy/systemd/armarium@.service` → three compose service blocks
- “the service: user, unit, and what it is allowed to write” section in `deploy/setup.sh`
- “§6 setup/08-update.sh — the tail, and the flag to turn it off” in `deploy/portcullis/fragments.md`
- `check_systemd_unit` and `check_unit_state_paths` in `app/doctor_host.py`
- “restage venv and restart unit” in `deploy/update.sh` → an image rebuild

Gains: panel Services view (a host process can’t get the `panel.manage` label); `make update` for the update lifecycle, including snapshot rollback; restart policy; healthcheck.

## Container won’t fix

`app/adapter_loop.check` runs model-written Python unconditionally in the app process — the local run always happens, the guest run is best-effort. It runs in a child with only an AST name gate (`adapters/registry.check_source`) and an env allowlist: no seccomp, netns or filesystem confinement, so it can open the DB and make outbound requests. A container does not fix that, because the app needs egress to the model router and the guest and the container inherits both. Fix it with a throwaway no-egress sandbox, or move the check into the guest.

## Container won’t change

The edge credential (`ARMARIUM_EDGE_KEY`) is still required, and a neighbouring container on the edge network can still reach the app by IP and bypass Traefik. Re-check as necessary after, not instead of, as before.

## Orthogonal (don’t touch)

`deploy/guest/` (~2,100 lines) all stays: image build (`build.sh`, `pins.json`, `domain.xml.in`), egress proxy, nftables policy, the guest’s systemd units, the VM boot unit, `local-loop.sh`, `parse_env.py`. The scraper VM stays a KVM guest whatever the app runs on: it reads hostile web content on the model’s behalf and needs kernel-enforced egress confinement. Same reason Portcullis’ `servitor` is a VM.

Also survives: `deploy/portcullis/traefik-dynamic/` (route + middleware; `__ARMARIUM_EDGE_KEY__` stays, upstream becomes the compose service name), `deploy/portcullis/authelia-rule.yml`, `fragments.md` §1-5, `deploy/doctor.sh`, `deploy/sync.sh`, `deploy/survey.sh`, `deploy/ufw_rule.sh`. Don’t wipe `deploy/`: the guest build and most host prep are unaffected.

## Recommendation

Containerise, and do it now — before the first server deploy is the cheap moment.
