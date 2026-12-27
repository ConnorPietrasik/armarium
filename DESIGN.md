# Armarium DESIGN.md

## What it is

Self-hosted novel scraping and translation site. Give it a novel URL and it
scrapes the novel slowly on purpose to avoid being blocked, translates it
chapter by chapter, reviews the translation, and keeps the names, places,
concepts, and terms consistent from chapter to chapter (the cast files).
Then you read it there.

The app does no authentication of its own — Authelia fronts it, and a
Traefik middleware injects an edge credential the app re-checks on every
route.

## Shape

The key decision is to separate a scraper VM from the app. The agents run
in the VM; the app dispatches work to it and ingests what comes back. The
app is the only component that writes the database, the file store, and
the library files.

The app is three compose services from one image (`compose.yaml` at the
repository root: `armarium-ui`, `armarium-submit`, `armarium-worker`, each
`python -m app.main --role`). Only `armarium-ui` is on the Portcullis
stack's external `edge` network; `submit` and `worker` are on the compose
project's default network.

```
browser
  |
traefik :443 (auth-chain + armarium-edge)
  |
armarium-ui :8790 (UI + API, on `edge`)
armarium-submit :8791 (machine listener, published to ARMARIUM_SUBMIT_HOST only)
armarium-worker (queue loops, no listener)
  | dispatch (machine token)        ^ submit (machine token)
  v                                  |
armarium-scraper VM (KVM guest) <---+
  pi agents, site adapters, headless chromium
  guest proxy -> internet (only egress path)
  |
model router (LAN) — guest agents call it; the app resolves its
addresses and pushes them to the guest, and probes it for preflight
```

The app dispatches scrape and agent jobs to a plain-HTTP port on the
guest's ingress interface. There is no Traefik route and no subdomain for
the guest: results come back over the unrouted submit listener, verified
with a machine token in both directions. Reachability from the guest's
segment is not a gate.

The three keys:

* `ARMARIUM_EDGE_KEY` — browser-facing UI endpoints. Traefik injects it
  as `X-Armarium-Edge-Key` via the `armarium-edge` middleware; the app
  re-verifies it on every route, including SSE streams.
* `ARMARIUM_SUBMIT_TOKEN` — both machine directions: the guest verifies
  it on its dispatch endpoint (app → guest), the app verifies it on its
  submit endpoint (guest → app), constant-time compare. It grants neither
  model nor panel access.
* `ARMARIUM_LLM_API_KEY` (the panel's `LLM_API_KEY` value, mirrored)
  authenticates LLM calls from the app and from the guest's agents. It is
  the one model key: every provider shares it, and the key itself is never
  in the settings.

## Trust boundaries

* All text that enters the system (scraped pages and UI input) is data
  and never code. Scraping extracts text from HTML; the UI renders only
  extracted text. The "view raw" screen serves `text/plain`, never
  rendered HTML.
* The app does not authenticate the user (Authelia does), but every route
  re-checks the edge key and that `Remote-Groups` includes `admins`
  (a second, independent check). Without an edge key the app binds
  loopback only.
* The guest has no path to the novel DB, the store, or the panel. Its
  only way back is the token-authenticated submit listener.
* The guest's firewall drops all direct outbound traffic to 80/443, so
  the only way out is the guest proxy, which enforces a blocklist only.
  What bounds it further is the ruleset: a `private_drop` rule before the
  proxy's egress accept, covering RFC1918, loopback, link-local, and
  0/8, with `ARMARIUM_EGRESS_PRIVATE` as the only exception — set only by
  `deploy/guest/local-loop.sh`, never on a server. There is no domain
  allowlist: the guest may reach any novel site.
* Three app processes, none privileged (compose: `cap_drop: [ALL]`,
  read-only rootfs, numeric uid). There is no path from the app to
  panel-do; those actions are panel → host.
* Novel deletion goes through one path, `app/purge.py`, which removes
  the DB rows, the store blobs, and the library directory together.
* Job claiming in the DB — a crash during a chapter cannot corrupt a
  novel; replay is safe. Claims are renewed while a loop works, and a
  stale sweep only takes back claims whose owner process is provably
  gone.
* No capability caps in the translation path: concurrency, fix rounds,
  context, and output limits are settings, not ceilings. The only
  exception is site-politeness pacing, which exists to protect the
  server's IP from being flagged by sites we want to keep scraping.

## Components

* `app/` — unprivileged processes (`python -m app.main --role
  ui|submit|worker`): the UI/API listener, the machine submit listener,
  and the queue loops with every worker handler (scrape, poll, translate,
  review, fix, library, adapter draft/review), plus the doctor. The
  chapter roles are not code paths here — they are `pi` runs in the
  guest; what runs in the app is dispatch, byte checks on what comes
  back, and the only writer of the database, store, and library files.
* `static/` — the SPA. Vanilla JS, no build step, served by the app on
  the same port.
* `adapters/` — only the contract (`base.py`), the run-time loader
  (`registry.py`), and the checks it can make about a draft's source.
  The loader is **not** a safety boundary: `check_source` is an AST name
  gate, and an AST denylist cannot enumerate every route back to a
  builtin. What keeps an adapter away from the app is that the app does
  not load one. **No site adapter lives in git** (`app/adapters_runtime.py`):
  adapters are stored objects + table rows + a materialised directory,
  pushed to the guest by digest.
* `agent-config/` — the role table (`roles.json`) and the role briefs
  (`roles/*.md`) shipped read-only into the guest image at
  `/opt/armarium/agent-config`. The prompt contracts: translator,
  reviewer, fixer, librarian, adapter_drafter, adapter_reviewer. A
  brief change reaches a running guest only through an image rebuild.
* `app/library/` — the cast files and their code: `entries.py` (a card
  and its `locked:` fields), `index.py` (the cache rebuilt from files),
  `ledger.py` (unlocked entries from `> new:` lines), `rename.py` (a
  rename that reaches into stored chapters), `reconcile.py` (the
  operator CLI).
* Chapter-number and title parsing (including Chinese numerals — 第123章,
  第一千二百三十四章 → int) is done by code, in `app/text/numerals.py`.
* `deploy/guest/` — `build.sh`, `pins.json`, the guest's own files
  (`guest/`: proxy, nftables policy, systemd units), `local-loop.sh`.
* `deploy/portcullis/` — `RUNBOOK.md`, `traefik-dynamic/`,
  `authelia-rule.yml`, `fragments.md`.
* `test/` — tests for everything else.

The guest build writes its result (qcow2 root disk + kernel + initrd)
to `deploy/guest/images/` in the checkout and records what it installed
in `images/manifest.json`.

## Data model

SQLite (`app/db.py` `SCHEMA`). The interesting columns:

```sql
novels (id, url unique, title, author, synopsis, status, complete, state,
        progress, created_at, last_poll, error, source_lang, target_lang,
        fix_rounds, tokens_in, tokens_out, adapter_id, bulk_path, bulk_sha256,
        bulk_bytes, last_read_number, seen_chapter_id, library_path, archived)
  state: queued|probing|scraping|translating|up-to-date|paused|blocked|drafting
  complete: derived — completed novels are never re-polled

chapters (id, novel_id, number NULL for extras, kind, title, state,
          failure_reason, current_translation, current_revision, url,
          adapter_id, content_hash, word_count)
  state: discovered|fetched|extracted|queued|translating|candidate|
         reviewing|fixer|final|rejected|stalled|failed

chapter_revisions (id, chapter_id, created_at, raw_html_path,
                   extracted_text_path, content_hash, fetch_metadata_json,
                   adapter_version)

translations (id, chapter_id, revision_id, created_at, model,
              prompt_version, target_path, completeness_ratio,
              reviewer_verdict_json, fix_rounds_used, tokens_in,
              tokens_out, status)   -- candidate|final|stalled

annotations (id, translation_id, span_start, span_end, kind, note)
  kind: idiom|measure_word|cultural|wordplay|register|name

review_findings (id, translation_id, iteration, severity, kind,
                 span_start, span_end, detail, resolved)
  severity: blocking|cosmetic

jobs (id, type, novel_id, chapter_id, payload_json, priority, state,
      claimed_by, claimed_at, attempts, last_error, not_before,
      created_at, finished_at)
  type: scrape|translate|review|fix|library|poll|adapter_draft|adapter_review
  state: ready|claimed|done|failed|parked

site_contacts (host, last_at, next_at, fetches, last_job_id)
events (id, novel_id, chapter_id, type, message, created_at)
settings (key, value_json, updated_at)

adapters (id, site_id unique, adapter_version, hosts_json, state,
          source, pi_session_id, model, created_at, diff_path)
  state: active|quarantined — one adapter per site; a new version
  replaces the row

library_index (novel_id, term, target, kind, literal, aliases_json, slug,
               gender, role, locked, first_seen, last_seen, mentions,
               sha256, path, updated_at)

agent_runs (job_id, role, novel_id, chapter_id, revision_id,
            library_digest, job_path, events_path, state, queue_job_id,
            translation_id, files_json, problems_json, directives_json,
            reason, tokens_in, tokens_out, reasoning_tokens,
            dispatched_at, finished_at)
  state: dispatched|done|refused|timeout — `timeout` is a run the
  guest never answered for, past its own `agent_timeout_s` plus a
  grace; the update's drain closes it and hands the chapter back to
  the queue (the loop only closes the run when parking a chapter that
  has had `agent_redispatch` more tries; otherwise it re-dispatches)
```

The provider settings (named providers — base URL, model, extra headers,
timeouts, per-provider run windows — plus a role assignment for each of
the six roles, and the global agent bounds) are one `provider` row in
`settings`, edited through the UI Settings view — never env. There is no
per-novel provider override. All providers are local and share the one key
in `ARMARIUM_LLM_API_KEY`; they differ only by endpoint (subdomain) and
model.

On-disk blob store under `ARMARIUM_STORE` (default
`/models/armarium/store`): `raw/*.html.gz`, `txt/*.md`,
`translations/*.md`, content-addressed by digest.

### Storage

* `/models/armarium/store/` — the SQLite DB (which is also the queue),
  the content-addressed object store, and the materialised adapter
  directory. Owned by the container uid; created by the service itself,
  never by a root-run script or the doctor.
* `/models/armarium/library/` (`ARMARIUM_LIBRARY`, default beside the
  store) — the markdown cast files, one directory per novel.
* `deploy/guest/images/` — guest build output (qcow2 + kernel/initrd).

Text is small: a few thousand chapters will be a few hundred megabytes.
The fat things (the guest image, browser profiles in the guest) are not
in the store.

## Sizing

The guest is sized by `deploy/guest/pins.json`: 8 vCPU, 16 GB RAM,
32 GB root qcow2. `build.sh` writes a drop-in
`/etc/systemd/system/armarium-agent.service.d/30-memory.conf` with
`MemoryMax` = guest RAM minus 1 GB, covering the whole
`armarium-agent.service`. With `agent_concurrency` at 2 (the provider
setting default, carried on every dispatch), each `pi` run gets half of
it, and a chromium render from the browser tier shares the same
ceiling. The numbers have to move together: raising concurrency without
memory is a run the OOM killer takes.

## Pipeline

Novel states: `queued → probing → scraping → translating → up-to-date`,
with `paused`, `blocked` (needs a human), and `drafting` (no adapter
yet) off the main line. Chapter states: `discovered → fetched →
extracted → queued → translating → candidate → reviewing → fixer →
final`, with `rejected` (anomaly), `stalled` (fix rounds exhausted),
and `failed` (retryable).

The DB is the job queue: workers poll the `jobs` table and claim a row
atomically. Fetching and translating are separate *purposes*
(`--purpose scrape|agent`), because they block on different things: a
fetch waits on a novel site for the length of a visit, an agent role
waits on a `pi` run. `--role worker` runs several of each side by side
(`ARMARIUM_SCRAPE_LOOPS` scrape loops; one agent loop per run the box
may hold, `agent_concurrency`), each on its own connection. Two novels on the *same* site do not fetch at once:
the site ledger (`site_request_gap_s`) puts a job back when its site
was asked recently — in every worker, this process or another — and
within one process the loops additionally gate a site between
themselves. A loop renews its own claims while it works, so a second
loop's stale sweep cannot hand out a job that is still running. Each
worker process registers the loops it is about to run, and the doctor
expects exactly those halves — a box split into per-purpose processes
is never reported as missing the half it does not run.

Throughput target: keep ahead of the reader. A 3k-word chapter is about
10 minutes of reading at 300 WPM — roughly 6 chapters an hour — so
translation at that pace is enough, and being blocked by a site is
worse than being slow. Scraping is therefore deliberately slower than
it could be: the gap between fetches is shaped like a reader's.

There is one pace. The gap is most of the reading time of the chapter
just fetched, scaled by `WAIT_SHARE` in `adapters/base.py` (0.8) and
drawn from a log-normal with `spread` 0.45 and rejection-sampled into
`band_low`/`band_high` (0.625–1.5× the base) so, above the 30 s floor,
every gap lands between half and one and a fifth of a reading time — never a skim,
never a coffee break. A 3k chapter is read in ten minutes; the gap is
drawn around eight.

Around that gap sits a dark period: `quiet_window`, eight to ten hours
round a nine-hour mean, opening near 09:00 America/Los_Angeles. The gap
is what one ask looks like; the dark period is what a *day* looks
like. Both the opening and the length are drawn per host per day from
the host and the date, so nothing is stored and no two days share a
schedule. It bounds when a visit *starts*; a visit already under way
runs to its budget.

`scrape_batch` (50 pages) and `scrape_visit_budget_s` (3600 s) bound
one visit to a site; `site_request_gap_s` (240 s by default) is the
floor between asks of one host. Pacing is per host: different domains
are independent. A guest refusal — the site blocking us — surfaces as
409 and the novel is marked `blocked` with its job parked; resuming is
a human act.

Scrape queue ordering is in reading order: lowest unfinished chapter
number first per novel. Jobs for chapters at or ahead of
`last_read_number` get reading priority.

Chapter work is claimed in the same order, one chain at a time: a
chapter's jobs wait until every chapter before it is `final` and filed
by its librarian, because a chapter's brief is assembled at dispatch
from the library as it then stands. A chapter that stalls, fails or is
rejected — or whose text never arrived — holds the novel for a person.
The queue keeps the whole plan; only the frontier is claimable.

## Site adapter contract

"An extension for that particular site." Small Python modules
(`adapters/base.py`, a `Protocol`):

* `site_id`, `adapter_version`, `hosts`
* `matches(url)`
* `probe(fetch, url) -> ProbeResult` — `NovelMeta` + chapter refs in
  order + bulk links + warnings
* `chapter(fetch, ref) -> Chapter` — title, number, HTML
* `bulk_links(fetch, meta)`, `bulk(fetch, meta) -> BulkDownload | None`,
  `bulk_chapters(bulk) -> list[Chapter]` — the whole novel as a file,
  when the site offers one
* `needs_browser` — a JS/bot wall, so the guest renders the page with
  headless chromium through its own proxy, one profile per site
* declarative extraction config: `transforms`, `body_tag`, `body_attrs`

Three fetch shapes: plain Python HTTP, the guest's browser tier, and a
bulk file download. Extractor tests run against generated pages
(`test/mocks/synthetic_site.py`) — no site, no capture.

### Where an adapter comes from

The door is the agent pipeline: gather evidence (the pasted URL, the
directory it sits in, same-path links — fetched by the guest) → draft
the module → automated checks → **review by a second agent** →
activate, with a bounded revise loop (`adapter_rounds`, default 3) and
a park when the rounds run out. The drafter has no fetch tool: it
writes selectors against pages the pipeline brought back. When a check
says the draft needed a page the walk never found — the second piece of
a chapter a site cuts in two — the pipeline fetches exactly those URLs
and grades the same draft again.

Automated checks, all required before activation: the contract is
satisfied; the draft runs over the evidence **in the guest**; probe
finds the novel the operator named; extraction round-trips through
`app.text.split` with monotonic chapter numbers; the page path and the
bulk path, if the site has one, agree; a page that calls itself part
*i* of *N* comes back joined to the rest of its chapter; output sizes
are within bounds.

The adapter is imported and executed only inside the guest as the
agent uid — never in the app's process. Quarantine
(`state='quarantined'`) is a human act, from the Adapters screen or
`python -m app.adapters_runtime quarantine --site <id>`: it stops the
worker dispatching for that site. A site carries one adapter, so there
is nothing to step back to: the screen shows the source and the
provenance (session id, model, timestamp).

An anomaly is the chapter's and the novel's to carry, not the
adapter's: a bad chapter parks the chapter and flags the novel, and it
takes an operator to take the adapter out of service.

## Translation provider settings

Translation runs on manually configured, OpenAI-compatible
chat-completions endpoints, chosen in the Settings view at any time (no
redeploy). The `provider` settings row carries named providers
(`providers`: base URL, model, extra headers/body, timeouts, retries,
context/output limits, and an optional `run_window`) and a `roles`
assignment per role: which provider it uses, and optional model /
max-output / context overrides on top of that provider's defaults. A role
with no assignment inherits the provider named `default` (or the first
provider, when there is no `default`); a role assigned
to a provider that no longer exists is held and parked, never re-pointed.
`agent_concurrency` (default 2), `agent_timeout_s` and `agent_redispatch`
stay global. A `run_window` holds agent work only, because it says when
*that* router will serve and a novel site has no opinion about that.

Every provider is local and uses the one key in `ARMARIUM_LLM_API_KEY`
(the key itself is never in the settings, and never travels in a dispatch
payload); providers differ only by endpoint — the subdomain selects which
GPUs serve — and by model. The guest's firewall holds one exception per
distinct router, pushed by the app on dispatch.

There are no capability caps anywhere in the translation path. No
per-role output limit by default: a request asks for the model's own
context window minus its prompt estimate (naming a number is required,
because a request that omits it gets the server's tiny default).

## Convergence loop

1. Translate the chapter.
2. Run the reviewer agent. It returns findings, each one:
   `- [blocking|cosmetic] <kind> ¶<paragraph>: <detail>`, parsed by
   `app/translate_contract.parse_findings` and stored in
   `review_findings`.
3. Send the translation to the fixer, which takes those findings and
   edits the draft in place — an edit operation, not a whole
   retranslation, so the loop converges instead of thrashing.
4. Re-run the reviewer.
5. Repeat until the reviewer reports no blocking findings or the
   novel's `fix_rounds` (default 4, per novel) is used up.
6. Still blocking when the rounds run out: the chapter's `stalled`
   status. It keeps its best translation and the reviewer's residual
   findings verbatim, surfaced in the UI.

The reviewer's strictness falls as the rounds go: `_task_note` tells
each run which review of this revision it is, the first strict and
every review after it loose. The first pass is where a small true
finding is worth the tokens, because a fixer follows it; a later pass
that keeps re-finding the chapter is the chapter that never ships. Hence
the brief's *Not findings* section — a gender the English cannot mark,
a dropped tone mark, a literal rendering that costs a moment — and
`wrong_gender` scoped to a pronoun contradicting the evidence in hand.
A category whose correct resolution is reliably "leave the text alone"
does not belong in it.

Deterministic checks run before the reviewer: paragraph count against
the source, residual CJK outside kept spans, draft length ratio,
leaked prompt markers. A draft refused only for untranslated text goes
straight to the fixer as checker findings; a shape refusal
re-dispatches the translator. Names are not checked here at all —
whether one appears, and whether it appears spelled the way the library
decided, is the reviewer's.

## Name semantics (the library)

Names are `cast/*.md` files: the librarian role adds a card when a name
appears that nobody owns, the UI edits cards, and a field named in
`locked:` is off-limits to every agent (only a human, through the UI,
changes `locked:` itself). `library_index` is a cache rebuilt from the
files (`python -m app.library.reconcile`), so nothing about a decision
lives only in a row.

### CN→EN hard problem

Chinese pronouns (他/她/它) are ambiguous in context, and sometimes the
source does not decide at all. English has to pick; Chinese did not.

1. `gender` is stored on any entry, but only a `person` is rendered
   with a pronoun in the index line (every other kind gets its
   kind label); `locked: gender` is how a
   decision stops being re-litigated by the next chapter.
2. The reviewer flags a name spelled two ways or a pronoun switch with
   a citation, as a finding, and the fixer edits it.
3. A gender the chapter decides goes on the card — 她, a 少爷 or 小姐
   form of address, a kinship word. One the source never decides stays
   `gender: unknown`, with `gender` out of `locked:`: the index line
   says so, no role waits on it, and a human may settle it later or
   never.

Gender and honorific register choices that *are* made become locked
fields on the card, so every chapter after them inherits the decision.

Chinese chapters carry watermarking and advertising injected into body
text too: site names, chapter-number styles (第123章, 123., 第一千二百三十四章),
truncation markers for paywalls. The raw text is preserved as-is; the
extracted text is normalised, recorded in the chapter revision's
metadata.

## Anomaly detection

`app/pipeline/anomaly.py` checks what a fetch came back as: word-count
drift against history, injected markers, duplicate content hashes,
out-of-order chapter numbers, identity mismatch against the probed
novel, and watermark density. When something looks off
the chapter is parked (`rejected`) and the novel flagged, for a human.

## Accuracy over readability — contract

Semantic fidelity beats fluency. Idioms, proverbs and
culturally loaded terms are rendered for their meaning in context — no
fixed scheme, and not domesticated into English equivalents that carry a
different social meaning; the reviewer's side-by-side read is what catches
a wrong one. Measurements keep their own units (one li).
Familiar forms of address are rendered naturally (哥哥 → gege, Lao Zhao, Miao'er); the canonical
name is what the library pins. Ranks and
offices are translated (掌门 → sect leader), not transliterated. No smoothing,
no "naturalising" rewrites, no added explanation.

The `annotations` table and the reader's annotation display exist, and
renames re-span them. No agent step currently emits annotations: the
translator instead marks kept Chinese characters with a gloss
(`«口 → mouth»`, hovered in the reader) and leaves `> note:` / `> new:` /
`> unclear:` directives: the app keeps every one on the run and turns
the `> new:` ones into cast entries. Reviewer defect classes are the
`FINDING_KINDS` in `app/translate_contract.py` — accuracy (omission,
addition, hallucination, wrong referent/name/gender/count) and fidelity
(domestication, register, dropped cultural term, unannotated
wordplay) — severity is stated in the finding (`[blocking|cosmetic]`);
a bullet without it is not parsed. The list also carries
adapter-pipeline kinds.

## UI

* Library: novel grid, progress by stage, new-chapter badge.
* Novel page: chapters with state and failure reason, resume/retry,
  the library tab (cast cards, style).
* Chapter page: reviewer findings and fixer iteration history; stalled
  chapters show residual findings verbatim; the run record
  (`GET /api/chapters/{id}/runs`, artifacts via
  `GET /api/agent-runs/{job_id}/artifact?name=…`).
* Reader: phone-first; font size, dark; stores reading position;
  pinned names marked up (hover or tap for term, literal, role);
  annotations listed; "show scraped bytes" compares the translation
  against what the site said, as `text/plain`.
* Add novel: paste a URL. The app probes it through the guest (title,
  author, chapter list) and queues a bulk scrape; a host no adapter
  claims goes to the adapter pipeline as a draft.
* Queue: `GET /api/queue`. Status: the doctor page, `GET /api/doctor`.
* Settings: the `provider` settings row, with preflight verdict and
  probe latency.
* Adapters: one card per site, provenance (Pi session id, model,
  timestamp), the source, quarantine button.
* Per-novel token counters (input/output).

Vanilla JS SPA, no build step, served by the app on the same port.
Progress goes over SSE (`/api/stream`, `text/event-stream`).

## Portcullis integration

The merge procedure has exactly one owner:
**`deploy/portcullis/fragments.md`**, with the artifacts to merge
(`traefik-dynamic/armarium.yml`, `traefik-dynamic/armarium-edge-middleware.yml`,
`authelia-rule.yml`) beside it.

* One route, to the UI/API port only. Nothing may ever route
  `ARMARIUM_SUBMIT_PORT`.
* `ARMARIUM_EDGE_KEY` is one string held in two files; Armarium
  generates it (`deploy/setup.sh`, never overwriting an existing one)
  and the panel fills its placeholder with Armarium's value.
* The guest has no route through Traefik at all. Its only way to the
  app is the unrouted submit listener, over `virbr0`, with the machine
  token in both directions.

## Secrets and env vars

Portcullis (`/opt/panel`) is the admin and secrets source for the
server. `deploy/setup.sh` copies the model key from
`ARMARIUM_PANEL_ENV` into Armarium's own `.env` as
`ARMARIUM_LLM_API_KEY`.

| var | where | what it does |
|-----|-------|--------------|
| `ARMARIUM_EDGE_KEY` | app `.env` + panel `.env` | credential for the app (Traefik `armarium-edge` middleware); generated by `deploy/setup.sh`, copied into the panel's secrets by hand |
| `ARMARIUM_SUBMIT_TOKEN` | app env **and** the guest image (both halves verify it) | credential for the machine API in both directions; no model or panel access. Generated by `deploy/setup.sh` |
| `ARMARIUM_LLM_API_KEY` | app env **and** the guest image | the one model key, shared by every provider — Portcullis' `LLM_API_KEY`, mirrored |
| `ARMARIUM_VM_IP`, `ARMARIUM_GUEST_PORT` | app `.env` | the guest's dispatch address and port (the app's outbound target) |
| `ARMARIUM_SUBMIT_HOST`, `ARMARIUM_SUBMIT_PORT` | app `.env` | the address the guest posts back to; the only address the submit port is published to |
| `ARMARIUM_BIND`, `ARMARIUM_PORT` | app `.env` | host-process bind and UI port only — compose pins the in-container bind to `0.0.0.0` |
| `ARMARIUM_DB`, `ARMARIUM_STORE`, `ARMARIUM_LIBRARY`, `ARMARIUM_ADAPTER_DIR` | app `.env` | paths to the SQLite DB, object store, cast files, and materialised adapters |
| `ARMARIUM_PANEL_ENV`, `ARMARIUM_REPO_ENV`, `ARMARIUM_TRAEFIK_DYNAMIC` | app `.env` | read by `deploy/setup.sh` and the host doctor only — never by the running app |
| `ARMARIUM_EDGE_SUBNET`, `ARMARIUM_OPS_SUBNET` | app `.env` | guest segment wiring read by the guest build and the host doctor |

## Doctor

`python -m app.doctor` (via `deploy/doctor.sh` / `make doctor`; `--local`
for the dev-box subset). The app half checks: healthz, DB writable,
worker loops against the plans live workers registered, store location
and free disk, provider preflight (model list + one probe call),
edge-key agreement and Traefik routing (non-local runs), submit token
and submit address, guest health, guest firewall, router push and
model key, agent version, adapter registry, and what the guest holds
versus the adapter table. The host half (`app/doctor_host.py`) checks:
the three containers, the libvirt domain and network, ufw, the guest
egress rule, `vm_dispatch` (every container can reach the guest),
edge reachability, published bindings, container mounts, the boot
unit, and state-directory ownership.

Not yet proven on the server: `vm_dispatch` — a container's packets
cross the host's FORWARD path, where libvirt's firewall for the NAT
network refuses a new connection to the guest's segment, while the
host's own connects leave by OUTPUT and pass either way.
`deploy/dispatch-route.sh` opens the flow; that the rule clears a
container's connect is still unproven (see
`deploy/portcullis/RUNBOOK.md`).

## Day 2

| need | do |
|------|----|
| status | the UI's doctor page → `GET /api/doctor` |
| planned reboot of VM | `virsh reboot armarium-guest` |
| config sync | `make sync` |
| doctor | `sudo make doctor` for the host half, `GET /api/doctor` for the app half |
| add a novel | paste URL into the UI |
| retry a failed chapter | `POST /api/chapters/{id}/retry` |
| see what an agent was shown, answered and refused for | "show the runs" on the chapter page → `GET /api/chapters/{id}/runs`, then `GET /api/agent-runs/{job_id}/artifact?name=…` for the job directory it was handed (`job.json`), pi's event stream (`events.jsonl`), and any answer kept under `model_output/`. The client names an artifact, never a path: the route resolves the name against that run's own row |
| rename a name everywhere | "Rename…" on the card → `POST /api/novels/{id}/library/rename`, which re-renders stored chapters and says what it touched |
| rotate keys | app-side: edit both `.env` files and restart. `ARMARIUM_SUBMIT_TOKEN` and `ARMARIUM_LLM_API_KEY` are baked into the guest image, so those need a guest rebuild (`sudo make guest`) and `make sync` |
| rebuild the guest image | `sudo make guest` (`deploy/guest/build.sh`, then `deploy/guest/register.sh` — a guest that is up is destroyed onto the new image only on the operator's word: `sudo make guest REPLACE=1` (build.sh destroys it once the replacement image is proven, register.sh repoints it, whatever state the domain reports), or a yes at the prompt on a terminal; else the replace commands are printed and nothing is touched), then `make sync`. Any change under `app/guest/`, `adapters/`, `agent-config/`, or `deploy/guest/` needs this — `make update` rebuilds only the app image and recreates the containers; it never touches the guest |

## Tests

* Adapter tests run against **generated** pages
  (`test/mocks/synthetic_site.py`) with the three reference adapters in
  `adapters/examples/shape_a.py`, `shape_b.py`, `shape_c.py`. No site,
  no capture, nothing site-specific committed.
* `test/check_contract.py` gates the build: role briefs exist and are
  not stubs, reference adapters satisfy the contract, only the guest
  executes adapters, no site knowledge in app code.
* An adapter cannot be activated unless it satisfies the contract and
  the guest ran it over the evidence.
* `make test` (unit + mock tests), `make integration` (mock site,
  router, VM), `make lint`.
* `make test-live` is separate, needs `ARMARIUM_LIVE=1`, and is never
  in CI: `test/live/test_real_model.py` preflights the real router,
  `test/live/test_agent_loop_live.py` closes the whole loop through a
  booted guest (translate → review → final, librarian filing names),
  `test/live/test_site_live.py` drafts an adapter for an unknown site
  and takes one bounded visit, and
  `test/live/test_guest_router_push_live.py` pushes router addresses
  into the guest.

## Decisions

| decision | outcome |
|----------|---------|
| Who can access it? | Admins only |
| Hostname? | armarium.pietrasik.top |
| Reuse servitor VM vs own VM for scraping vs agents in a container | Own KVM VM for scraping |
| Does scraper VM have a model key? | Yes |
| What language are we scraping? What language do we translate to? | Chinese → English, via an OpenAI-compatible provider chosen in Settings; the role briefs are per role, not per language |
| Do we explain the language in the prompt? | No, the prompt is only the task spec. We assume the translation model is an expert in the source language |
| How do you author new site adapters? Only you or agents draft and you approve? | Agent-authored, automatically, with a second agent reviewing |
| Should scraping be allowed on any site, or only an allowlist? | Any novel site. The guest's own addresses are dropped by its ruleset; that is the boundary, not a list |
| Do you want to export novels as ePub/zip in the first version? | No |
| How do you want to configure GPU allocation for the seat which does the translation? | Out of scope (handled in panel). Armarium never touches this |
| What limits do you want on scraping/translation speed? | None in the translation path — everything that looks like a limit is a setting. The only pacing is the politeness settings per site (to not get the server IP blocked) |
| How do we configure the LLM translation API? | A configurable OpenAI-compatible base URL and model name — changeable without redeploy (Settings view) |
| Do we publish a translation right away and review it later? Or review before publishing? | Review before publishing: the convergence loop handles accuracy automatically |
| What kind of scale do you expect? How many novels? How many chapters in a novel? Updates per day? | Be faster than the reader's reading speed |
| What's the backup policy for `/models/armarium/store`? | No backup tooling (accepted risk) |
