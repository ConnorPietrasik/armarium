# Armarium

> `specs.md` is the owner's hand-written brief and wins any contradiction with this file.

Self-hosted web-novel scraping and translation. Runs on my home server.
The scraper VM scrapes web pages of Chinese web-novels,
then the translation pipeline turns chapters into English (via LLM API) which I can then read in the web UI.
You give it the URL of a novel and the app fetches it slowly on purpose. The site has to like my requests or my server IP will get blocked and that affects other services running on the same IP.
I’m not planning multi-user or account support, only one user: me.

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

I’m not doing authentication in the app because authelia will be fronting it but each request is supposed to have the edge key injected by the armarium-edge middleware in Traefik and verified again in the app. This is because there is no network isolation between the app and other containers on the host.

The scraper VM only has a one-way API to send data to the app. It can’t read or write any data in the novel DB nor the file store on the server.

The scraper VM never gets my panel token. The scraper VM can reach my model router at all times but it can’t access any other machine on the LAN.
The app needs no internet egress; it talks to exactly two things, the model router and the scraper VM, both reachable on the LAN; only the guest can reach a novel site.

There is only one app process, it does not need to be privileged. All cleanup is done through one release path. The job claim logic in the database prevents a crash in the middle of a chapter from breaking the novel.

No hard-coded “limits” in the app. The one exception is how often we ask a site for something: `site_request_gap_s` (default 4 minutes) is a **setting in the database**, tracked per host in the `site_contacts` ledger, plus per-site jitter, because a rate limit the guest kept would be forgotten by the next rebuild, and it is the server's IP that gets blocked, not this program's. `scrape_batch` (25 pages) and `scrape_visit_budget_s` (420 s) bound one visit to a site. Everything else - context, output length, fix rounds, concurrency - is configurable, and nothing throttles a translation.
The VM, the slot uid in it, the egress domain allowlist, and the keys are the actual limits.

The translation pipeline is a `pi` agent run in the scraper VM for each of the roles: translator, reviewer, fixer, librarian. The app is the only component that writes to the database, the store or the library files. A job is a directory and the checks on the results are bytes. There is no `runtime` setting any more and no chat/completion path: every chapter role is a `pi` run in the guest, and the adapter roles are too. `app/pipeline/` is only the deterministic anomaly scan now, and the old glossary table, pronoun checker, `languages/` prompt files and `test/golden/` are all deleted, replaced by `agent-config/roles/*.md` which are the prompt contracts.

Renaming a decided name (`app/library/rename.py`, `POST /api/novels/{id}/library/rename`) re-renders the stored chapters into new immutable objects and moves the pointer, re-queues chapters that were not final yet, and reports what it did (including annotations that couldn’t follow the rename). The editing of the library entry via the card route refuses to change the `target` once the book has stored text.

Status: Local development (code, UI, tests, doctor) is done. `python -m app.main` (default role: `all`) runs the UI/API listener, the machine submit listener and the queue loop (worker) in a thread (previously it would only start the two listeners). The loop writes a heartbeat to the DB which it reports in `/healthz`. `deploy/update.sh` won’t call an update finished until that heartbeat is fresh.
The app has not been run behind Traefik or Authelia (the scripts in `deploy/portcullis/` need to be merged into the panel - it’s not done), but the loop has been closed through a real booted scraper VM and the real router (including a run of a real site’s adapter drafting pipeline).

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

`deploy/systemd/armarium.service` runs `python -m app.main --role all`.

The app will listen on two ports: the UI and API (that’s the only one Traefik will route), and a machine submit listener, which is never routed and requires machine token in both directions.

Without setting ARMARIUM_EDGE_KEY, it will refuse to listen on anything but loopback. Behind Traefik the app re-checks the key injected by the middleware and checks the admins group on every route, including SSE streams; /healthz is the one route that answers without the edge credential because the service healthcheck needs it.

## Operators

```
python -m app.library.migrate              # one-way bridge out of the old glossary table to cast/*.md (and then drop the retired tables with --retire)
python -m app.library.reconcile --all      # rebuild the library index cache from cast/*.md (they are the truth)
python -m app.doctor --host                # check the unit, libvirt domain and network, the address the image bakes vs the one .env names, host firewall rules, state dir ownership
python -m app.adapters_runtime install|list|quarantine
```

## What is not done

- Nothing is routed through Traefik until the `deploy/portcullis/` artifacts are merged into the panel.
- The Portcullis, Authelia and Traefik pieces have not been run anywhere.
- `deploy/setup.sh`, `deploy/doctor.sh` and `deploy/update.sh` have been written and run against the booted guest on the dev box but not against the real server’s systemd unit.
