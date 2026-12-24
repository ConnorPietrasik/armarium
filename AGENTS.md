# Definition of done
Before you claim that a change is "done", make sure it works. `make check` `make test` `make integration` `make lint`. All of them must pass. `make test-live` is separate and does a real run (needs a booted guest and a real router); use it to verify after major changes.

# Commands
`make venv` - create .venv virtual env and install Armarium + dev dependencies
`make check` - run contract gates, including `openapi.json` staleness
`make openapi` - write `openapi.json`, the HTTP contract of the UI listener for client codegen; `make check` fails while it is stale
`make test` - run unit and mock tests - no network, VM, model or server needed
`make integration` - run integration tests - no network, VM, model or server needed
`make lint` - lint the code
`make format` - autoformat the code
`make doctor-local` - run doctor in local mode (the dev-box subset: no containers, no libvirt, no firewall)
`python -m app.main --role ui|submit|worker` - one process per role; the worker runs the queue loops (`--purpose scrape|agent` narrows it to one half; `ARMARIUM_SCRAPE_LOOPS` says how many scrape loops, and agent loops are one per run the box may hold — the `agent_concurrency` setting, read at worker start).
`python -m app.doctor [--local] [--host] [--domain armarium-guest]` - the doctor. Without `--local` it also runs `app/doctor_host.py`: the three containers, the libvirt domain and network, the host firewall and guest egress rule, whether every container reaches the guest (`vm_dispatch`), what the two ports are actually published to, container mounts, the boot unit, and who owns the state directories. (The guest's own nftables is checked by `app/doctor.py` itself.) `--host` forces the host checks on a dev box.
`python -m app.library.reconcile --all | --novel N` - rebuild `library_index` from the cast files.
`python -m app.retranslate --novel N` - retranslate a novel from its scraped source: wipe its translations, agent runs, jobs, stored metadata translations and the whole library (style.md re-seeded), put every chapter with stored source back to `extracted` and queue a translate job per chapter, and re-queue the metadata job. The novel starts fresh: its state, error, progress and last poll are cleared (a poll is due at once for chapters with no stored source yet), and any scrape/adapter work the old queue owed is re-queued fresh, ready. The raw/extracted bytes, revisions, the site's adapter and the event log are kept; nothing stored is scraped again. A held state also holds the novel's chapter work (not just its polls), so pause is the quiet window the act's in-flight refusal points at.
`python -m app.adapters_runtime install --site <id> --source <file> | list | quarantine --site <id>` - the operator's door to the run-time adapter registry: an adapter is stored, checked against the safety rules, materialised, or taken out of service (the Adapters screen is the same act). A site carries one adapter; installing replaces the version it had. It is the door the agent pipeline uses too, so there is no way in that skips the checks.
`sudo make guest` `make sync` `make update` `sudo make doctor` - server-side deployment, thin wrappers over `deploy/*.sh`. `sudo deploy/setup.sh [--dry-run]` is the one-time prep: packages, the state directories and the uid the containers run as, the secrets, the libvirt network, its firewall rules and the route the containers need to reach the guest, and the guest image by default (`--no-image` to skip it). The app itself is three compose services (`compose.yaml`); `make image` `make up` `make down` `make ps` `make logs` drive them.
Dependencies float within the `>=x,<MAJOR` ranges in `pyproject.toml` (the Portcullis/Servitor line model), re-resolved when `pyproject.toml` changes or the `ARMARIUM_DEPS_MAX_AGE_DAYS` age floor (default 7) rolls over — a code-only rebuild downloads nothing. `deploy/update.sh` gates the build on doctor before (run from the running image's code) and after and rolls back to the previous sha's image if the new one does not verify — a rollback to the running or an older sha skips the precondition, since the final doctor still gates it. A new major is a deliberate edit to `pyproject.toml`.

# Rules that are not enforced by tools
1. Armarium does not do any authentication by itself: in production an Authelia instance is fronting it and a Traefik middleware injects an edge credential. Any route must re-check the edge credential and that the user is in the admins group (including the SSE streaming route), with the only exception being /healthz (which is needed for docker healthcheck). Do not add a session or a login page or anything that would skip the edge credential check.
2. The app will listen on two ports: on ARMARIUM_PORT there's the UI and API (that's the only one Traefik will route), and on ARMARIUM_SUBMIT_PORT there is a machine submit listener, which is never routed and requires machine token in both directions and which does not allow accessing the model or the panel.
3. The only place in the system that has access to the internet is the scraper VM. The app must never try to scrape a novel site itself but dispatch the job to the scraper VM, and then the scraper VM sends it back to the app. The browser is never served HTML to render - raw scraped bytes and extracted text both go out as `text/plain` only.
4. A novel marked as completed by the site (for example 已完结, 完结, 完本, 已完成, completed, finished) should be scraped only once (bulk-first) and then never be polled again. A "polling" operation should consist of a single probe and then fetching any chapters which appear after the most recent chapter fetched in the database. If the site blocks a scrape operation the novel must be marked "blocked" and the job parked for human intervention.
5. All tests in this repo are offline by default: none of them except for the ones in test/live should access network (and even those will be skipped if not ARMARIUM_LIVE=1 is set). The mocks (test/mocks) are used to test both the mocks themselves and to run the app with mock data. If a mock is lying fix it (there is a test for the mocks themselves in test/mocks_test).
6. No capability caps in the translation path.

# The API contract
The models in `app/api/models.py` (what a route answers) and `app/api/bodies.py` (what it takes) describe and never enforce: a route documents its body through `responds()` and its request through `json_body()`, and never through `response_model` or a model-typed parameter. A model on either path would drop a key nobody enumerated and turn an odd reading into a 500 on a novel that did nothing wrong.

# Comments / Docs 
- Comments / docs must be brief and only where necessary. 
- Never write history / restating code / non-essential decisions.

# Dev
- Unparenthesised except A, B: is fine. Python 14, PEP 758.
- Always send test output to a temp file so you don't have to rerun if you need more info
