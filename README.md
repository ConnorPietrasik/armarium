# Armarium

Self-hosted web-novel scraping and translation. Runs on my home server.
The scraper VM scrapes web pages of Chinese web-novels,
then the translation pipeline turns chapters into English (via LLM API) which I can then read in the web UI.
You give it the URL of a novel and the app fetches it slowly to avoid IP bans.

## Architecture

```
+----------------+       +---------------------------------------+
| browser        |       | armarium (systemd unit)               |
|                |       +---------------------------------------+
+----------------+       :8790 UI + API
      |               :8791 scrape submit endpoint (internal only, no Traefik route)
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

There is only one app process, it does not need to be privileged. All cleanup is done through one release path. The job claim logic in the database prevents a crash in the middle of a chapter from breaking the novel.

No hard-coded “limits” in the app. The one exception is how often we ask a site for something: `site_request_gap_s` (default 4 minutes) is a **setting in the database**, tracked per host in the `site_contacts` ledger, plus per-site jitter, because a rate limit the guest kept would be forgotten by the next rebuild, and it is the server's IP that gets blocked, not this program's. `scrape_batch` (25 pages) and `scrape_visit_budget_s` (420 s) bound one visit to a site. Everything else - context, output length, fix rounds, concurrency - is configurable, and nothing throttles a translation.
The VM, the slot uid in it, the egress domain allowlist, and the keys are the actual limits.

The translation pipeline is a `pi` agent run in the scraper VM for each of the roles: translator, reviewer, fixer, librarian. The app is the only component that writes to the database, the store or the library files. A job is a directory and the checks on the results are bytes.

## Local development

```
make venv        # creates .venv
make check       # check that no contract is violated
make test        # 376 tests that don’t require VM, model or network
make test-live   # needs ARMARIUM_LIVE=1 plus a booted guest and a real router; never part of `make test`
make integration # 328 tests that don’t require VM, model or network (mock site, mock router, mock VM)
make lint        # python lint
make doctor-local  # checks things locally that don’t require server/VM/model access
```

`make guest` builds the scraper VM image with `sudo ./deploy/guest/build.sh`. `make sync` will push new site domains to the guest. `make doctor` will check the host and the guest health (`sudo` and `virsh` required), `make update` updates the server from git. `make lock` will re-pin the dependencies in `constraints.txt` (this and `make venv` and the updates install with `-c constraints.txt`, so an update can’t accidentally upgrade the web framework).

## Running the app

```
sudo deploy/setup.sh --dry-run   # review
sudo deploy/setup.sh             # one-time server prep: packages, the `armarium` user, the state dirs, the systemd unit and its ReadWritePaths drop-in (from .env), secrets, libvirt network + its firewall rules, optionally the guest image
sudo deploy/doctor.sh            # green = ready to start the unit (also runs the host checks in `app/doctor_host.py`)
```

`deploy/systemd/armarium@.service` runs one `python -m app.main --role` per instance: `ui`, `submit` and `worker`.

The app will listen on two ports: the UI and API (that’s the only one Traefik will route), and a machine submit listener, which is never routed and requires machine token in both directions.

Without setting ARMARIUM_EDGE_KEY, it will refuse to listen on anything but loopback. Behind Traefik the app re-checks the key injected by the middleware and checks the admins group on every route, including SSE streams; /healthz is the one route that answers without the edge credential because the service healthcheck needs it.
