# Armarium

Self-hosted web-novel scraping and translation. Paste a novel's URL, Armarium
fetches it slowly enough not to get the server's IP blocked, translates it
chapter by chapter with an LLM, and serves the result in a web UI you read
from. Chinese web novels translated to English is the case it is built for;
source and target language are stored per novel.

The design rule that shapes everything else: **only the scraper VM touches
the internet.** The app never fetches a novel site itself. It dispatches
jobs to a KVM guest, the guest fetches (plain HTTP, a headless browser, or a
whole-novel download, depending on the site), and the guest posts the
extracted text back. Translation work likewise runs as agent jobs in the
guest. The app is the only component that writes the database, the file
store, or the library.

## How it works

1. **Add a novel** by pasting its URL. The app probes it through the guest:
   title, author, status, and the chapter list in reading order.
2. **Scrape.** A site adapter (see below) extracts each chapter. Fetches are
   paced per host — see [Pacing](#pacing). A novel the site marks complete
   (完结, 已完结, `completed`, …) is scraped once and never polled again;
   ongoing novels are polled by a single probe that fetches only chapters
   newer than the last one stored. If a site blocks a scrape, the novel is
   marked `blocked` and the job parked for a human.
3. **Translate.** Each chapter goes through a convergence loop run as `pi`
   agents in the guest: translator → reviewer → fixer, repeating until the
   reviewer reports no blocking findings or the configured number of fix
   rounds (default 4) runs out. A chapter that does not converge keeps its
   best translation and its residual findings verbatim. A librarian agent
   files new names into the novel's cast files, so names, places, and
   techniques stay consistent across chapters. A novel can be retranslated
   from its scraped source at any time: the translations, the stored
   metadata and the library (style.md included) are wiped and re-seeded,
   every stored chapter is re-queued, and nothing is scraped again.
4. **Read.** The UI shows the library, each novel's chapters and their
   states, and a reader with pinned names marked up (hover for what a name
   means; a checkbox switches the chapter to literal forms).
   Raw scraped bytes are viewable as `text/plain`, never rendered as HTML.

## Architecture

```
browser
  |
traefik :443 (Authelia auth + armarium-edge middleware)
  |
armarium-ui :8790 (UI + API, on the `edge` network)   armarium-submit :8791
  |                                                  (machine listener,
  |                                                    published only to
  |                                                    ARMARIUM_SUBMIT_HOST)
armarium-worker (queue loops, no listener)
  |  dispatch (machine token)        ^ submit (machine token)
  v                                  |
armarium-scraper VM (KVM guest) <---+
  pi agents, site adapters, headless chromium
  guest proxy -> internet (only egress path)
  |
model router (LAN) — reached by the guest's agents; the app also
probes it for provider preflight
```

One image, three compose services (`compose.yaml`, at the repo root because
compose resolves `.env`, the build context, and interpolation relative to
the file's directory):

| Service | Role | Listens on |
|---|---|---|
| `armarium-ui` | UI + API | `ARMARIUM_PORT` (default 8790), published to `127.0.0.1` only; Traefik reaches it by service name over `edge` |
| `armarium-submit` | Machine submit listener for the guest | `ARMARIUM_SUBMIT_PORT` (default 8791), published to `ARMARIUM_SUBMIT_HOST` only — the guest's segment |
| `armarium-worker` | Queue loops (`--purpose scrape\|agent` narrows one process to one half) | nothing |

The worker runs `ARMARIUM_SCRAPE_LOOPS` scrape loops (2 by default) and
one agent loop per run the box may hold (`agent_concurrency`, 2 by
default), each on its own database connection. The SQLite database is the job queue: jobs are claimed
atomically, claims are renewed while a loop works, and a stale sweep hands
back jobs whose owner process is gone. State lives under
`/models/armarium/` — the SQLite DB and content-addressed store, the
markdown library, and materialised adapters.

## Trust boundaries

- **No authentication in the app.** Authelia fronts it; a Traefik
  middleware injects an edge credential (`x-armarium-edge-key`) and the app
  re-checks it, plus that `Remote-Groups` includes `admins`, on every route
  including the SSE stream. `/healthz` is the only exception (healthchecks).
  There is no session or login page. Without `ARMARIUM_EDGE_KEY` the app
  refuses to bind anything but loopback.
- **The submit port is never routed.** It is authenticated by a machine
  token in both directions (app → guest dispatch, guest → app submit) and
  grants no access to the model or the panel. The UI port is the only one
  Traefik routes.
- **The guest has no path to the database, the store, or the panel.** It
  gets the model key (it needs it) and nothing else. Its firewall drops
  direct outbound traffic to 80/443 and private/link-local ranges; all
  internet traffic goes through the guest proxy, which enforces a blocklist
  only — there is no domain allowlist. Scraped text and UI input are data,
  never code.
- **No capability caps in the translation path.** Concurrency, fix rounds,
  context, and output limits are settings (provider settings live in the
  database, edited in the UI — not in env). The real limits are the VM, the
  guest's egress ruleset, and the keys.

## Pacing

Pacing is the one place the app deliberately slows itself down, to protect
the server's residential IP. All of it is database settings, not constants:

- `site_request_gap_s` (default 240 s): minimum gap between asks of one
  host, tracked in the `site_contacts` ledger, shared by every worker.
- Per-fetch gap: most (0.8×) of the reading time of the chapter just
  fetched at 300 WPM, drawn log-normally inside a band (0.625–1.5× the
  base, i.e. half to 1.2× a reading time above the 30 s floor) — so
  spacing looks like a reader, not a metronome.
- `quiet_window`: a per-host daily dark period, 8–10 hours around a 9-hour
  mean, opening near 09:00 America/Los_Angeles, drawn from the host and
  date so no two days share a schedule.
- `scrape_batch` (50 pages) and `scrape_visit_budget_s` (3600 s) bound one
  visit to a site.

## Site adapters

An adapter is a small Python module per site: `probe` (novel metadata +
ordered chapter links), `chapter` (title, number, HTML), bulk download
where the site offers one, and a `needs_browser` flag for JS/bot walls.
Adapters **execute only inside the guest**, as the agent uid — never in
the app process — and no site adapter lives in git.

New adapters are drafted by agents: gather evidence through the guest,
draft, automated checks in the guest, review by a second agent, then
activate. The operator door is the Adapters screen or
`python -m app.adapters_runtime install --site <id> --source <file> |
list | quarantine --site <id>`. One adapter per site; quarantining stops
dispatch for that site. `adapters/examples/` holds three reference shapes
(A: index + whole-novel file; B: page-is-a-chapter; C: chapter split over
consecutive pages) tested against generated pages, no real sites.

## Development

Requires Python ≥ 3.14. Tests are offline by default; only `test/live`
touches a network, a real model, or a booted guest, and only with
`ARMARIUM_LIVE=1`.

```
make venv          # .venv + Armarium + dev dependencies
make check         # contract gates + openapi.json staleness
make test          # unit + mock tests (no network, VM, model, or server)
make integration   # integration tests (mock site, router, VM)
make lint          # ruff check + format check
make format        # autoformat
make openapi       # regenerate openapi.json
make doctor-local  # doctor checks that need no server, VM, or model
make test-live     # real run: needs ARMARIUM_LIVE=1, a booted guest, a real router
```

Run a single role directly, for example
`python -m app.main --role ui|submit|worker` (with a `.env` copied from
`.env.example`).

## Deployment

The server half assumes the Portcullis stack (Traefik + Authelia) is
already present. `deploy/portcullis/fragments.md` is the merge procedure
for the Traefik/Authelia side; `ARMARIUM_EDGE_KEY` must be the same string
on both sides.

```
sudo deploy/setup.sh --dry-run   # review first
sudo deploy/setup.sh             # one-time prep: packages, state dirs and
                                 # the container uid, secrets, libvirt
                                 # network + firewall, guest image
                                 # (--no-image skips the guest image)
sudo make doctor                 # green before starting the stack
sudo make up                     # build image, docker compose up -d
```

Day to day:

```
sudo make guest    # build the guest image and define/start the domain
make sync          # push adapter changes to the guest (DRY=1 to preview)
sudo make doctor   # host + guest health
make update        # rebuild from git, gated by the doctor before
                   # (when the stack is up) and after; a down stack
                   # skips the precondition and is gated by the final
                   # doctor only; rolls back to the previous sha's
                   # image if the new one does not verify
make image | down | ps | logs
```

Dependencies float within the `>=x,<MAJOR` ranges in `pyproject.toml`;
a new major is a deliberate edit. `make update` holds the queue (the
loop claims no new work) before it rebuilds, waits for the guest to post
back the agent runs already out, then closes and re-queues whatever the
guest never answers for; it goes on either way — a queue that will not
empty is no longer a reason to refuse the update.
`ARMARIUM_DRAIN_TIMEOUT_S` is how long it waits, not when it gives up
(default: one `agent_timeout_s`, floored at 1800s). An agent run the
guest never answers is closed by the update, which runs where you watch
— and only past the guest's own bound (`agent_timeout_s` plus a grace),
where the guest has already killed its run. A run the update abandons young is left
alone: an answer posting later is still applied, a job in hand is
reclaimed by the new worker, and a chapter whose run never answers is
waited on, re-dispatched and then parked by the loop that picks it up
again, bounded by `agent_redispatch` (the loop closes the run only when
it parks). No background timer closes a run: only the update's drain,
and the loop when it picks the chapter up again. A held queue is visible
in three places, because the loop goes on beating while the jobs go on
waiting and a drain otherwise reads as a queue that has stopped: the
update's own output, the doctor (`queue_drain`), and the Operations
screen, which says the queue is held and how much of the hold is left.
`python -m app.drain --release` clears a hold by hand; a hold from a
killed update expires on its own.

When you would rather not wait at all, `python -m app.drain --kill`
(or `sudo make update FORCE=1`) asks the guest to stop its runs and
hands the chapters back at once. The guest is the only place a run can
be stopped, so nothing is closed until the box has said the run is
gone: a run's id is a digest of its inputs, so re-dispatching a chapter
whose run is still out would send the same id twice and take the first
run's draft for the second one's answer. A box that will not answer, or
a run that will not die, is reported and left to its bound.

## The API contract

`openapi.json` at the repo root is the HTTP contract of the UI listener:
every API route, its request body, its 2xx shapes, and the refusals it can
answer. `make openapi` regenerates it and `make check` fails while it is
stale, so the diff of that file is the review surface for an API change.

The shapes live in `app/api/models.py` (responses) and `app/api/bodies.py`
(requests). They describe payloads, never enforce them: routes document
responses with `responds()` and requests with `json_body()` in
`app/api/contract.py`, never `response_model` or a model-typed parameter —
a model on either path would drop an unenumerated key or turn an odd
reading into a 500. The machine submit listener is not in the document;
its contracts are `app/ingest.py` and `app/agent_result.py`.

## Use

Armarium fetches, stores, and translates whatever URL the operator gives it,
on the operator's own instance; the project hosts and distributes no novel
content. The operator is responsible for the source site's terms and for
having the right or permission to copy and translate the work: a site
allowing scraping does not grant copyright permission.

## License

GPL-3.0-or-later. See `LICENSE`.
