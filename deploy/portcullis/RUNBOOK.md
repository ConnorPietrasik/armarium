# Should Armarium’s app be a Docker container or remain three host processes run by systemd?

It was three host processes: `deploy/systemd/armarium@.service` instantiated as `ui`, `submit` and `worker`, `User=armarium`, `python -m app.main --role %i` from `/opt/armarium-repo`. That template is gone; see "Landed" at the foot of this file.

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

Gains: panel Services view (a host process can’t get the `panel.manage` label); restart policy;
healthcheck.

**Not** a gain, and this list was wrong about it: `make update` for the update lifecycle, including
snapshot rollback. That is only true if the services live in the panel’s own compose file, and they
deliberately do not — the panel’s update gates on *every* service’s healthcheck and auto-rolls back
the *whole stack*, so one Armarium healthcheck would roll back Traefik, Authelia and the GPU fleet.
Blast radius, not convenience, decides it. The Services view still works from a separate project,
because `panel-do list-containers` runs `docker ps -a` and filters the `panel.manage` label rather
than reading any compose file. Rollback stays an ssh act: set `ARMARIUM_IMAGE_TAG` back to the previous sha in `.env` and run `docker compose up -d`.

## Landed: the draft check moved into the guest

The draft check used to run model-written Python on every draft in a child here, with only an AST name gate (`adapters/registry.check_source`) between it and the app’s secrets. That gate was never a sandbox, and it is trivially walkable: `e.__traceback__.tb_frame.f_globals["__builtins__"]["__import__"]("os")` uses no forbidden name, no forbidden attribute and no import statement, and it hands back the process’s real environment. A container did not fix it either, because the app needs egress to the model router and the guest. So the check moved into the guest, and the app was left unable to run a draft **by default and by gate** — not by anything an attacker could not walk around from inside its own process:

- `Registry` refuses to load unless it was built to execute (`Registry(executes=True)`). The default is refuse, so a stray `load_text` in app code raises `ExecDenied` instead of running.
- `executes` has **no default** on `accept_adapter` or `guest_evidence.run_check`, so a call that means “run this” cannot look like the call that means “don’t”. Nothing outside `app/guest/` may pass a truthy one: `test/check_contract.py` fails the build on it (gate: *only the guest executes*).
- The one registry built to execute lives in the guest’s own module (`app/guest/agent.py`), which the test stub that stands in for the guest imports too; every `Registry` built anywhere else refuses by default.
- `materialize` writes the adapters to the shelf directory and loads nothing. Nothing in the app reads that directory back; it is there so an operator on the box can read what is in service.
- The adapter check is a dispatch: `adapter_loop.check` sends the draft to the guest over `vm.check_adapter` and waits. With no guest configured the draft is *not* graded — it comes back a blocking refusal, so nothing activates unproven. A guest that is unreachable is asked a few times before that happens, and a guest that answers with a refusal is not treated as an outage.
- `check_source` survives as a lint that gives the drafting model useful errors. It is documented as not being a boundary, and there is a test pinning that it accepts the frame walk.

So the honest statement is: nothing in this repository *has* the ability to run a draft unless someone adds a call that asks for it, and the one gate that would notice is a lint. That is a great deal better than a denylist standing in for a sandbox, and it is not the same thing as a capability the process does not have.

The consequence worth knowing: **grading an adapter now requires the guest.** A draft cannot be proven on a dev box with no VM, and `make test-live` is the only way to see a real adapter go green.

What this does not cover: the guest still executes with the guest’s own privileges, which is the point — it is the box built to read hostile sites, with kernel-enforced egress. And a *quarantined* adapter is stopped by the table, not by the guest forgetting it: the box keeps the file until it is replaced or rebuilt.

## Container won’t change

The edge credential (`ARMARIUM_EDGE_KEY`) is still required, and a neighbouring container on the edge network can still reach the app by IP and bypass Traefik. Re-check as necessary after, not instead of, as before.

## Orthogonal (don’t touch)

`deploy/guest/` (~2,100 lines) all stays: image build (`build.sh`, `pins.json`, `domain.xml.in`), egress proxy, nftables policy, the guest’s systemd units, the VM boot unit, `local-loop.sh`, `parse_env.py`. The scraper VM stays a KVM guest whatever the app runs on: it reads hostile web content on the model’s behalf and needs kernel-enforced egress confinement. Same reason Portcullis’ `servitor` is a VM.

Also survives: `deploy/portcullis/traefik-dynamic/` (route + middleware; `__ARMARIUM_EDGE_KEY__` stays, upstream becomes the compose service name), `deploy/portcullis/authelia-rule.yml`, `fragments.md` §1-5, `deploy/doctor.sh`, `deploy/sync.sh`, `deploy/survey.sh`, `deploy/ufw_rule.sh`. Don’t wipe `deploy/`: the guest build and most host prep are unaffected.

## Recommendation

Containerise, and do it now — before the first server deploy is the cheap moment.

## Landed

Containerised. What that meant in practice, beyond
the list above:

- `compose.yaml` at the **repository root**, not under `deploy/`: compose resolves `env_file`,
  `build.context` and the interpolation `.env` relative to the project directory, which defaults to
  the directory holding the file. Under `deploy/` all three would need `../../`, and `.env` for
  interpolation is not overridable by flag.
- The image carries the checkout and puts it on `sys.path` via a `.pth` (deps are installed from `pyproject.toml` first, in their own layer), because `app/api/ui.py` resolves `static/`
  and `app/agent_config.py` resolves `agent-config/roles.json` from the source tree. A plain
  `pip install .` loses both silently.
- Both host firewall rules for the app are gone. Docker DNATs a published port in `nat/PREROUTING`,
  ahead of ufw's INPUT chain, so a rule for a published port decides nothing; and the UI never
  touches INPUT at all, being container-to-container on the edge bridge. `deploy/doctor.sh`'s host
  half asserts the published *binding* instead, which is the thing that now decides exposure.
- The submit port is published to `ARMARIUM_SUBMIT_HOST` and to nothing else, and that variable is
  the same one the guest is told to post back to, so the two cannot drift. Compose refuses to start
  without it.

### Not yet verified — every line of it needs the server, or a real chapter

- **The dispatch route from inside a container.** Every app role builds a VM client (`app/main.py`'s
  `build()`), so all three containers can be the one that dispatches, and they are not all on one
  bridge: `armarium-ui` is on `edge`, `armarium-submit` and `armarium-worker` on the project default.
  `vm_dispatch` in `app/doctor_host.py` asks from inside every running container and compares against
  the host, because `deploy/doctor.sh` runs the doctor on the host, where a green `vm` says nothing
  about a container. In the app it reads as an adapter event rather than a log line — `sync skipped:
  VMError the scraper VM is not reachable at http://<guest>:8790: no connection within 10s`, the
  `CONNECT_S` of `app/vm_client.py` — and no job leaves. What refuses it is libvirt's own firewall
  table `ip libvirt_network`, which libvirt installs for the stock `default` network that
  `deploy/setup.sh` activates: one of its chains accepts established traffic to the guest's segment
  and then refuses every new connection to it. A container's packets cross the host's FORWARD path and
  meet that; the host's own connects leave by OUTPUT and never see it, and ufw sitting at
  `allow (routed)` does not clear it. Only one direction breaks — the guest still posts home, because
  libvirt accepts the segment's egress and docker's DNAT takes the post — so it is dispatch-in that
  fails, not submit-out. The fix is shipped rather than a line in a runbook:
  `deploy/dispatch-route.sh` reads the table, finds the chain that refuses (it does not assume the name
  `guest_input`) and inserts an accept for the dispatch port ahead of it;
  `deploy/guest/armarium-dispatch-route.service` re-applies it at boot (retrying while the bridge
  comes up) and its timer re-checks a minute after every run, because libvirt rewrites that table
  whenever the network restarts; `deploy/setup.sh` installs and enables both and applies the rule
  once. The guest's own nftables admits the dispatch port only from `ARMARIUM_EDGE_SUBNET` /
  `ARMARIUM_OPS_SUBNET`, and docker masquerades a container's source onto the host's address on that
  segment, which is what gets it admitted at all. Still unproven: that the rule clears a container's
  connect, and then that a scrape round trip crosses it.
- **Boot ordering against virbr0.** Docker can only program the submit port's DNAT while
  `192.168.122.1` exists, so a container that starts before libvirt's bridge has no route in.
  `restart: unless-stopped` retries with backoff, which is an assumption and not a test: reboot the
  server and confirm `published_bindings` is green with nobody touching it.
- **`read_only: true` under a real chapter.** Proven for start-up, database creation, serving the SPA
  and a SIGTERM drain of an idle worker. A write path that first fires mid-translation has not run.
- **The guest-to-container submit path.** The HTTP path is proven: a `GET /machine/healthz` from inside
  the guest answers `200` through the DNAT with the submit token. A real scrape payload has not been
  posted through it.
- **The router, from inside a container.** `model_router` runs on the *host*, so a green there says
  nothing about the container — a check that can pass for the wrong reason. On a dev box the worker
  container resolved `llm.pietrasik.top` and completed TLS (401 without a key, which is a reachable
  router); that box resolves it to a LAN address, so the server's case, where the router is on the
  same host, is still unproven. Ask the container directly:
  `docker compose exec armarium-worker python -c "import urllib.request;urllib.request.urlopen('https://llm.pietrasik.top/v1/models',timeout=8)"`

One thing containerising raised that is *not* a container risk: the store has to be on a local
filesystem. SQLite's locking over NFS is a corruption story, and that was equally true of the three
systemd processes.
