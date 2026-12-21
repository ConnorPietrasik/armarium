# Armarium

Self-hosted web-novel scraping and translation. Runs on my home server.
The scraper VM scrapes web pages of Chinese web-novels,
then the translation pipeline turns chapters into English (via LLM API) which I can then read in the web UI.
You give it the URL of a novel and the app fetches it slowly to avoid IP bans.

## Architecture

```
+----------------+       +---------------------------------------+
| browser        |       | armarium (3 compose services, 1 image)|
|                |       +---------------------------------------+
+----------------+       :8790 UI + API  (armarium-ui, on `edge`)
      |               :8791 scrape submit endpoint (published to virbr0 only, never routed)
      v                      ^
  traefik :443 --------------+
  (auth-chain + armarium-edge)      +-----------------------------+
                                    |  SQLite DB (job queue)      |
                                    |  /models/armarium/store     |
                                    |                             |
                                    |  dispatch jobs -------------+-->
                                    +-----------------------------+      private HTTP edge bridge
                                                                            +--------------------------------------+
                                                                            | armarium-scraper VM (KVM guest)      |
                                                                            |  headless pi agents                  |
                                                                            |  proxy: only novel-site domains       |
                                                                            +--------------------------------------+
```

All text entering the system (scraped web pages and input from the UI) is data and never code. The only possible XSS vector is the “view raw text” screen which escapes everything.

No authentication in the app because authelia will be fronting it, but each request has the edge key injected by the armarium-edge middleware in Traefik and verified again in the app. This is because there is no network isolation between the app and other containers on the host.

The scraper VM only has a one-way API to send data to the app. It can’t read or write any data in the novel DB nor the file store on the server.

The scraper VM never gets a panel token. The scraper VM can reach the model router at all times but it can’t access any other machine on the LAN.
The app needs no internet egress; it talks to exactly two things, the model router and the scraper VM, both reachable on the LAN; only the guest can reach a novel site.

There are three app processes — `ui`, `submit` and `worker` — and none of them is privileged. All cleanup is done through one release path. The job claim logic in the database prevents a crash in the middle of a chapter from breaking the novel.

No hard-coded “limits” in the app. The one exception is how often we ask a site for something: `site_request_gap_s` (default 4 minutes) is a **setting in the database**, tracked per host in the `site_contacts` ledger, plus per-site jitter, because a rate limit the guest kept would be forgotten by the next rebuild, and it is the server's IP that gets blocked, not this program's. `quiet_window` is the same idea over a whole day: eight to ten hours round a nine-hour mean, opening near 9am Pacific, drawn per host per day so the opening is not a schedule either. `scrape_batch` (25 pages) and `scrape_visit_budget_s` (420 s) bound one visit to a site. Everything else - context, output length, fix rounds, concurrency - is configurable, and nothing throttles a translation.
The VM, the slot uid in it, the guest's egress ruleset, and the keys are the actual limits.

The translation pipeline is a `pi` agent run in the scraper VM for each of the roles: translator, reviewer, fixer, librarian. The app is the only component that writes to the database, the store or the library files. A job is a directory and the checks on the results are bytes.

## Local development

```
make venv        # creates .venv
make check       # check that no contract is violated
make test        # unit and mock tests - no VM, model or network
make test-live   # needs ARMARIUM_LIVE=1 plus a booted guest and a real router; never part of `make test`
make integration # integration tests - mock site, mock router, mock VM
make lint        # python lint
make openapi     # writes openapi.json - the HTTP contract of the UI listener (make check fails while it is stale)
make doctor-local  # checks things locally that don’t require server/VM/model access
```

`make guest` builds the scraper VM image with `sudo ./deploy/guest/build.sh` and then defines and starts the domain on it (`deploy/guest/register.sh`). `make sync` will push new site domains to the guest. `make doctor` will check the host and the guest health (`sudo` and `virsh` required), `make update` updates the server from git. Dependencies float within the `>=x,<MAJOR` ranges in `pyproject.toml` — `deploy/update.sh` gates the rebuild on the doctor before and after, and rolls back to the previous sha's image if the new one does not verify.

## Running the app

```
sudo deploy/setup.sh --dry-run   # review
sudo deploy/setup.sh             # one-time server prep: packages, the state dirs and the uid the containers run as, secrets, the libvirt network, its firewall rules and the guest image (--no-image to skip that last one)
sudo deploy/doctor.sh            # green = ready to start the stack (also runs the host checks in `app/doctor_host.py`)
sudo make up                     # builds the image, then docker compose up -d (.env is root 0600 after setup.sh)
```

That is the app running, not yet a site: the panel-side half is `deploy/portcullis/fragments.md`, and `ARMARIUM_EDGE_KEY` has to be the same string on both sides.

`compose.yaml` at the repository root runs one `python -m app.main --role` per service: `armarium-ui`,
`armarium-submit` and `armarium-worker`, all from one image built by `deploy/docker/Dockerfile`. It
sits at the root because compose resolves `env_file`, the build context and the interpolation `.env`
relative to the directory holding it. `deploy/update.sh` rebuilds and recreates, keeping the guard
that refuses to restart while an agent run is in flight.

The app will listen on two ports: the UI and API (that’s the only one Traefik will route), and a machine submit listener, which is never routed and requires machine token in both directions.

Two ports are published, and both are bound to one host address each on purpose: the UI to
`127.0.0.1:8790` (the host-side doctor's probe — Traefik reaches it over `edge` by service name and
needs no published port) and the submit listener to `ARMARIUM_SUBMIT_HOST:8791`, the virbr0 address
the guest posts back to. A bare `8791:8791` would bind every interface including the public one.
Docker DNATs a published port before ufw's INPUT chain sees the packet, so neither port has a
firewall rule and neither needs one.

Without setting ARMARIUM_EDGE_KEY, it will refuse to listen on anything but loopback. Behind Traefik the app re-checks the key injected by the middleware and checks the admins group on every route, including SSE streams; /healthz is the one route that answers without the edge credential because the service healthcheck needs it.

## The API contract

`openapi.json` at the repository root describes the UI listener: every API route (the SPA fallback serves a file), the keys its request body takes, the shape of every 2xx, and the refusals it can answer — one tag per surface. `make openapi` writes it and `make check` fails while it is stale, so a client generated from it cannot quietly drift from the app; the diff of that file is the review surface for a change to the API.

The shapes live in `app/api/models.py` (what a route answers) and `app/api/bodies.py` (what it takes), and both describe the payloads the producers build by hand — a `dict(row)` over the sqlite tables, `purge.space`, a listing — without ever running on one: a route documents with `responses` and never `response_model`, and a body rides in `openapi_extra` and never in a parameter, so a model can neither drop a key nor turn a producer slip into a 500. The tests are where the two halves meet: `test/unit/test_openapi.py` holds every route to describing its body and every refusal to naming one, and `test/integration/test_api_models.py` validates the bodies real routes answer against the model the committed document names for them.

The machine submit listener is not in the document. That port is the scraper VM's — never routed, a machine token in both directions — and its payload contracts are `app/ingest.py` and `app/agent_result.py`.

## License

GPL-3.0-or-later. See `LICENSE`.
