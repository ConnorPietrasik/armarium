# Armarium DESIGN.md

## What it is

Self-hosted novel scraping and translation site. Give it a novel URL and it scrapes the novel slowly on purpose to avoid being blocked.

It then translates the novel chapter-by-chapter, reviews the translation and keeps the names, places, concepts and terms consistent from chapter to chapter (the cast files). Then you read it there.

The app doesn’t require any authentication - it’s fronted with authelia.

## Shape

The key decision here is to separate it into a scraper VM and the app process doing everything else. The agents run in the VM - the app dispatches work to it and ingests what comes back.

The app is three compose services from one image (`compose.yaml` at the repository root: `armarium-ui`, `armarium-submit`, `armarium-worker`, each `python -m app.main --role`), on the Portcullis stack's external `edge` network.

```

browser
  |
traefik :443 (auth-chain + armarium-edge)
  |
armarium-app
  |  :8790 UI          :8791 submit endpoint (unrouted)
  |        edge network
  +--------+
  |        |
  v        v dispatch jobs
panel-api LLM router    armarium-scraper VM
172.17.0.1:8010/v1      <VM_IP>:8790
 (host bind, edge segment)
                       ^|
 submit raw chapters   | (through FORWARD/masquerade)
                       v
                   internet
(ufw route allow from <VM_IP>)

(panel-do -> /opt/armarium-repo/deploy/*.sh, root-owned deploy key)

```

This is the same way of integrating as Servitor is. The only new host firewall rule will be the egress rule for the VM NIC.

The app will dispatch scrape jobs to a port on the VM ingress interface - a plain HTTP port on the edge bridge network.

No Traefik route and no subdomain for it. The agent posts the results back to the app. These requests pass the VM firewall only from the edge subnet and then are verified on the app side with a key too - reachability from edge segment is not a gate.

Note that “submit to app” endpoint will be a second listener on a port in the app which the Traefik service URL never points at (panel-api /machine path only exists on the router-less host bind and portcullis doctor fails on any Traefik rule which would claim it)

The three keys:

* ARMARIUM_EDGE_KEY for the browser-facing UI endpoints. Traefik-injected into the armarium-edge middleware header X-Armarium-Edge-Key and re-verified in the app on every route including SSE streams.
* ARMARIUM_SUBMIT_TOKEN authenticates both machine directions: the VM verifies it on its dispatch endpoint (app → VM), the app verifies it on its submit endpoint (VM → app), constant-time compare, and it grants neither model nor panel access.
* ARMARIUM_LLM_API_KEY (the panel's LLM_API_KEY value) authenticates LLM calls from both the app and the scraper VM, via the llm.pietrasik.top fallback router.

## Trust boundaries

* All text that enters the system (scraped pages and UI input) is data and never code. Scraping strips HTML tags and the UI will render only the extracted text. The “view raw” screen is the only XSS vector and should escape/text/plain.
* The app doesn’t authenticate the user (authelia does) but every request should carry the edge key (injected by armarium-edge middleware in Traefik and re-verified by app on every route, including SSE). Additionally, the app will re-verify that the request header Remote-Groups contains admins (as a second, independent check on every route). No authentication does not mean no credentials - any container in the same segment can address the app port. Running the app in dev mode without an edge key requires binding to loopback.
* The scraper VM has a one-way submit API and can not read/write the novel DB or store.
* The scraper agent can not see the panel token and doesn’t need it ever.
* The scraper VM can reach the model API on the router at all times (https://llm.pietrasik.top/v1). It can not address anything else on the LAN (blackholed in its guest firewall - SSRF/LAN-pivot defence). The app does not need any internet egress either (the only host-local upstream is the LLM router), deny it there as well.
* The guest firewall drops all direct outbound traffic to 80/443 entirely, so the only way out is the guest proxy - which carries no policy of its own. What bounds it is the ruleset: a `private_drop` rule before the proxy's egress accept, covering RFC1918, loopback, link-local and 0/8, with `ARMARIUM_EGRESS_PRIVATE` as the only exception and `deploy/guest/local-loop.sh` as the only thing that sets it. There is no domain allowlist: the guest may reach any novel site, and the reason to add one back is a site that needs it, not a site that was not thought about.
* Three app processes, none of them privileged. There’s no path from the app to panel-do (those actions are panel->host)
* All cleanup actions go through one release path
* Job claiming in the DB - crash during a chapter can’t corrupt a novel, replay is safe
* No caps - the same rule as Servitor’s DESIGN.md: the only real boundaries are the VM, the slot uid, the guest's egress ruleset and the keys. Anything that looks like a limit - translation concurrency, number of fix rounds, run window - is a setting you can edit, not a ceiling the app enforces against you. The counters (tokens in/out) exist to be read. Not to enforce anything. The only exception is site-politeness pacing, and it exists to protect the IP of your home server from getting flagged and blocked by sites you want to scrape, not as a cap on you.

## Components

* app/ - unprivileged processes (`python -m app.main --role ui|submit|worker`): the UI/API listener, the machine submit listener, and the queue loops with every worker handler (scrape dispatch, translate, review, fix, library, poll), the annotation store and the doctor. The chapter roles are not code paths in here - they are `pi` runs in the guest; what runs in the app is the dispatch, the byte checks on what comes back, and the only writer of the database, the store and the library files.
* static/ - the SPA. Vanilla JS, no build step, served by the app on the same port.
* adapters/ - only the contract (`base.py`), the run-time loader (`registry.py`) and the checks it can make about a draft's source. The loader is **not** a safety boundary: `check_source` is an AST name gate and an AST denylist cannot enumerate every route back to a builtin, so what keeps an adapter away from the app is that the app does not load one. **No site adapter lives in git** (`app/adapters_runtime.py`): adapters are stored objects + table rows + a materialised directory, pushed to the guest by digest.
* agent-config/ - the role table (`roles.json`) and the role briefs (`roles/*.md`) shipped read-only into the image at `/opt/armarium/agent-config`. These are the prompt contracts: translator, reviewer, fixer, librarian, adapter_drafter, adapter_reviewer. A brief change reaches a running guest only through an image rebuild.
* app/library/ - the cast files and their half of the code: `entries.py` (a card, its `locked:` fields), `index.py` (the cache rebuilt from files), `ledger.py` (the create-only librarian), `rename.py` (a rename that reaches into stored chapters), `reconcile.py` (the operator CLI).
* Chapter-number and title parsing (including Chinese numerals - 第123章, 第一千二百三十四章 -> int) is done by code, in `app/text/numerals.py`.
* deploy/guest/ - build.sh, pins.json, the guest's own files (`guest/`: proxy, nftables policy, systemd units), local-loop.sh
* deploy/portcullis/ - RUNBOOK.md (the containerisation question), traefik-dynamic/, authelia-rule.yml, fragments.md
* test/ - tests for everything else

The guest build script will output its result (root disk + kernel and initrd - GBs) to /models/armarium/images/ (an argument to the script).

## Data model

SQLite:

```sql
create table novels (id, url, title, author, synopsis, status, complete, state, progress, created_at, last_poll, error, source_lang, target_lang, fix_rounds, tokens_in, tokens_out, adapter_id, bulk_path, bulk_sha256, bulk_bytes, last_read_number, library_path, archived);
create table chapters (id, novel_id, number, kind, title, state, failure_reason, current_translation, current_revision, url, adapter_id, content_hash, word_count);
create table chapter_revisions (id, chapter_id, created_at, raw_html_path, extracted_text_path, content_hash, fetch_metadata_json, adapter_version);
create table translations (id, chapter_id, revision_id, created_at, model, prompt_version, target_path, completeness_ratio, reviewer_verdict_json, fix_rounds_used, tokens_in, tokens_out, status);
create table annotations (id, translation_id, span_start, span_end, kind, note);
create table review_findings (id, translation_id, iteration, severity, kind, span_start, span_end, detail, resolved);
create table jobs (id, type, novel_id, chapter_id, payload_json, priority, state, claimed_by, claimed_at, attempts, last_error, not_before, created_at, finished_at);
create table site_contacts (host, last_at, next_at, fetches, last_job_id);
create table events (id, novel_id, chapter_id, type, message, created_at);
create table settings (key, value_json, updated_at);
create table adapters (id, site_id, adapter_version, hosts_json, state, source, pi_session_id, model, created_at, diff_path);
create table library_index (novel_id, term, target, kind, literal, aliases_json, slug, gender, role, locked, first_seen, last_seen, mentions, sha256, path, updated_at);
create table agent_runs (job_id, role, novel_id, chapter_id, revision_id, library_digest, job_path, events_path, state, queue_job_id, translation_id, files_json, problems_json, directives_json, reason, tokens_in, tokens_out, reasoning_tokens, dispatched_at, finished_at);
-- This table is read by the chapter page (`GET /api/chapters/{id}/runs`): it is the record of what each
-- agent was shown and answered, which is what an operator looks at when a chapter will not converge.
```


The provider settings (base URL, model name, key reference, optional window, concurrency) are a set of settings rows in the app, edited through the UI Settings view (never env).

On-disk blob store in /models/armarium/store:

* raw/.html.gz, txt/.md, translations/.md

### Storage

All the big things go under /models/armarium:

* /models/armarium/images/ - guest build output (qcow2 root disk + kernel/initrd - GBs). `build.sh` writes them into `deploy/guest/images/` in the checkout and keeps the newest two plus anything a domain still names
* /models/armarium/store/ - the app's SQLite DB (which is also the queue), the content-addressed object store, the materialised adapter directory and the cast files. Owned by `armarium`; created by the service itself, never by a root-run script or the doctor

Text is small: a few thousand chapters will be a few hundred megabytes. The fat things (the guest image, the browser profiles in it) are not here.

## Sizing

Armarium's guest is sized by `deploy/guest/pins.json`. The agent's own cgroup ceiling is a
build-time drop-in, `/etc/systemd/system/armarium-agent.service.d/30-memory.conf`, sized as the guest's RAM
minus about a gigabyte. That ceiling covers the whole `armarium-agent.service`, so it is shared: with
`agent_concurrency` at 2 each `pi` run gets half of it, and a chromium render from the browser tier
shares the same ceiling. `agent_concurrency` in the UI, `ARMARIUM_GUEST_CONCURRENCY`
in the image and that ceiling are three numbers that all have to move together — raising the concurrency
without the memory is a run the OOM killer takes, which is a chapter that costs money twice.

Armarium guest sizing recommendation: 8 vCPU, 16 GB memory, 32 GB root qcow2 image and a 100 GB state disk at /models/armarium/disks/armarium-state.raw — the pins.json profile.

## Pipeline

Novel states: queued -> probing -> scraping -> translating -> up-to-date -> paused -> blocked(needs human)

Chapter states: discovered -> fetched -> extracted -> queued -> translating -> reviewing -> fixer -> final, rejected(anomaly), stalled(fixer iterations exhausted), failed(retryable)

The DB is the job queue: workers poll the jobs table and claim a row atomically. This is crash-safe.

Fetching and translating are separate *purposes* (`--purpose scrape|agent`), because they block on different things: a fetch waits on a novel site for the length of a visit, and an agent role waits on a `pi` run. `--role worker` runs several of each side by side (`ARMARIUM_SCRAPE_LOOPS`, `ARMARIUM_AGENT_LOOPS`, two apiece), each on its own connection, so a scrape no longer holds a translation and two novels on two sites are in flight at once. Two novels on the *same* site do not fetch at once: the app's site ledger (`site_request_gap_s`) puts a job back when its site was asked recently — in every worker, this process or another — and within one process the loops additionally gate a site between themselves, so a loop never waits with a job it could have put back. They are also separate processes when you want them so - one `--role worker --purpose scrape` per loop - and then the database and the site ledger are what they share; the in-process site gate does not cross processes, the ledger does. A loop renews its own claims while it works, so a second loop's stale sweep cannot hand out a job that is still running. A loop that starts only takes back the claims whose owner process is provably gone, so two worker processes on one host never hand each other's in-flight job back either. Each worker process also registers the loops it is about to run, and the doctor and the panel expect exactly those halves — a box split into per-purpose processes is never reported as missing the half it does not run.

Throughput target: Armarium must keep ahead of the reader’s consumption rate. Being blocked by a site is worse than being slow.

A 3k word chapter = 8-10 minutes of reading => 6 chapters/hour of translation throughput is enough. Scraping at 30-90 seconds per chapter serially would yield 40-120 chapters/hour per site, but the pace below is deliberately slower than that — a gap shaped like a reader's is what keeps a site from blocking us, and being blocked costs more than the hours it saves. At roughly 30 chapters/hour scraping still outruns the reader several times over. So translation will never be the bottleneck but scraping is.

There is one pace, not three to choose from. Once the gap is the reading time of the chapter that was just fetched there is nothing left to pick between, only how long someone takes over it — so `Politeness` is a single value at 300 WPM.

The gap is not a fixed timer: it is that reading time scaled and drawn from a log-normal, so a long chapter earns a longer gap and the spacing looks like a person rather than a metronome. `WAIT_SHARE` in `adapters/base.py` is how much of the reading time to wait — a fifth, because waiting the whole reading time per fetch means scraping at reading pace and the library never fills ahead of a binge. `spread` is the log-normal sigma: most gaps land near the scaled reading time and a few run two or three times longer.

The spread matters more than the average. Detection weights regularity over rate — a tight band around the same mean is the tell, and a low coefficient of variation reads as automation whatever the interval. The draw is held inside `band_low`/`band_high` times the base because an unbounded tail can outlast `scrape_visit_budget_s` on its own and end a visit after one chapter.

So a 3k chapter is read in ten minutes and the gap is drawn around two minutes. A site that refuses us (403/429) has the novel marked blocked and its job parked; resuming is a human button.

Around that gap sits a dark period: hours a site is not asked at all, `quiet_window`, eight to ten hours round a nine-hour mean opening near 9am Pacific. The gap is what one ask looks like; the dark period is what a *day* looks like, and a site asked at the same hour of every day of the year is telling on itself however well the gaps are drawn. Both the opening and the length are drawn per host per day from the host and the date, so nothing is stored and no two days share a schedule — a window that opened at a fixed hour would keep the tell while looking like it had jitter. It is per host because it is the site being asked that decides whether we look like a bot: a global blackout spends three-eighths of the day and then releases the whole backlog at once, which is the burst pattern it was meant to avoid. It bounds when a visit *starts*; a visit already under way runs to its budget.

At that gap a visit fits a couple of chapters inside the 420-second visit budget, and a site may be asked once per `site_request_gap_s`; together that is roughly 30 chapters an hour, against a reading pace of 6. Beating the reader is the only thing the rate has to do.

This is per-domain - different domains are independent and crawling 5 of them simultaneously costs nobody any reputation.

This is all important because the VM’s egress IP is the same IP as the home server, the residential one that has all the other self-hosted services too.

A 2000 chapter novel would take 17-35 hours to scrape and about 4-8 “translation windows” to translate at 2-3 chapters in parallel on a single model seat at a few minutes per chapter.

Scrape queue ordering must be in reading order: always lowest unfinished chapter number first per novel. A novel you are reading right now will get priority.

## Site adapter contract

“An extension for that particular site.” Small python modules.

* site_id
* matches(url)
* probe(first_chapter_url) -> NovelMeta + chapter links in order
* chapter(url) -> Chapter(title, number, html)
* bulk(novel) -> bytes? - the whole novel as a file when the site offers it
* needs_browser flag - JS/bot wall, so the guest renders the page with headless chromium through its own proxy, one profile per site
* extractor tests against generated pages (`test/mocks/synthetic_site.py`), no site and no capture needed

There will be three types of fetch: “plain python http”, “use the scraper VM to fetch this URL with the browser profile” and “download a bulk file of the whole novel”

### Where an adapter comes from

The door is the agent pipeline, and it has two agents in it: gather the evidence (the pasted URL, the directory it sits in, same-path links — fetched by the guest, once per novel) -> draft the module -> automated checks -> **review by a second agent** -> activate, with a bounded revise loop and a park when the rounds run out. The drafter has no fetch tool: it writes selectors against pages the pipeline brought back, which is the only version of this where step three means anything. When the check comes back saying the draft needed a page the walk never found — the second piece of a chapter a site cuts in two, which no walk of the directory can reach — the pipeline fetches exactly those urls and grades the same draft again, because a draft cannot be graded against evidence that cannot satisfy it. The reviewer is not ceremony. "The adapter ran" says nothing about whether it parsed: a scraper that quietly keeps page furniture in the body, or treats a chapter title as the first paragraph, produces *plausible text* and every downstream stage will translate it happily. The reviewer is shown the draft and the evidence (probe output, extracted chapters against the pages, the invariants) and answers for the mis-parses that look like prose.

Automated checks, all required before an adapter becomes active: the contract is satisfied; the draft runs over the evidence **in the guest**; probe finds the novel the operator named; extraction round-trips through `app.text.split` with monotonic chapter numbers; the page path and the bulk path, if the site has one, agree byte for byte; a page that calls itself part *i* of *N* comes back joined to the rest of its chapter, and a page a chapter fetched and used none of is a refusal; output sizes are within bounds.

The adapter is imported and executed only inside the scraper VM as the agent uid — never in the app's process, and it has no path to the database, the store or the panel. Quarantine (`state='quarantined'`) is a human act, from the Adapters screen or `python -m app.adapters_runtime quarantine --site <id>`: it stops the worker dispatching for that site, and the guest keeps the copy it was last pushed until a new version replaces it or the box is rebuilt — there is no "forget this adapter" message, so the app is the gate. A site carries one adapter, so there is nothing to step back to: the screen shows the source, the provenance (session id, model, timestamp) and the one act.

**Built:** both halves. The run-time half is store, table, materialise, guest push and digest report, quarantine, doctor check, CLI, and the three generated shapes plus reference adapters that prove the contract (`adapters/examples/`). The pipeline half is `app/adapter_loop.py` (evidence through the guest, the drafter's and reviewer's job directories, the check the guest runs, activation that ends in a probe of the operator's own URL) and `app/adapter_result.py` (what an answer means: review, redraft, activate or park), offline-proven end to end in `test/integration/test_adapter_pipeline.py`.

An anomaly is the chapter's and the novel's to carry, not the adapter's: a bad chapter parks the chapter and flags the novel, and it takes an operator to take the adapter out of service, because one weird chapter should not stop a scraper that was working for a whole site. What the operator gets to decide with is the screen: the source and the provenance (Pi session id, model version, timestamp) of the run that wrote it.

## Translation provider settings

Translation will happen on a manually configured model instance, chosen by you in Armarium Settings view at any time (no redeploy) and optionally overridden per novel.

The setting is an OpenAI-compatible “chat-completions” endpoint: base URL (https://llm.pietrasik.top/v1 for example), model name, API key, optional timeout and extra HTTP headers, concurrency (default 3), and a run window (say 22:00 to 08:00) - the latter is just a convenience for overnight runs, and it holds agent work only, because it says when the router will serve and a novel site has no opinion about that.

There are no capability caps anywhere in the translation path. No per-role output limit: a request asks for the model’s own context window minus its prompt (naming a number is required, because a request that omits it gets the server’s tiny default).

## Convergence loop

The convergence loop is:

1. Translate chapter
2. Run reviewer agent - it returns findings, each one: severity (blocking/cosmetic), span in the text and kind
3. Send translation to fixer which takes those findings and outputs translation with them fixed. This happens as an edit operation (not as a whole translation attempt again) to make the loop converge (not thrash).
4. Re-run reviewer
5. Repeat until reviewer reports no blocking findings or you used up the configured number of fix rounds (fix_rounds setting, default 4 - raise it as far as you want)
6. Reviewer still had findings when the number of fix rounds ran out - this is the chapter’s stalled status. It keeps its best translation AND stores the reviewer’s residual findings verbatim (surfaced in the UI, never silently dropped).

## Name semantics (the library)

Names are `cast/*.md` files: the librarian role adds a card when a name appears that nobody owns, the UI edits cards, and a field named in `locked:` is off-limits to every agent. `library_index` is a cache rebuilt from the files (`python -m app.library.reconcile`), so nothing about a decision lives only in a row.

### CN->EN hard problem

Chinese pronouns (他/她/它) are ambiguous in context, and sometimes the source does not decide at all. English has to pick; Chinese did not.

1. a card carries `gender` only while `kind` is `person`, and `locked: gender` is how a decision stops being re-litigated by the next chapter;
2. the reviewer flags a name spelled two ways or a pronoun switch with a citation, as a finding, and the fixer edits it;
3. an unresolved gender question is a line in `open-questions.md` for the human, which is a thing the reader can answer and no agent can.

Gender and honorific register choices that *are* made become locked fields on the card, so every chapter after them inherits the decision.

Chinese chapters have a lot of watermarking and advertising injected into body text too.

This may include: strings with novel site names (say “笔趣阁” or “www.***.com”), chapter number styles (第123章, 123., 第一千二百三十四章), markers where the text was truncated for paywalling etc.

Traditional Chinese vs Simplified Chinese: the raw text will be preserved as-is, the extracted text will be normalised (a preprocessing step which is recorded in chapter revision metadata).

## Anomaly detection

Detect when the site glitches, skips chapters, publishes out of order or is suddenly a different novel.

When something looks off we park the chapter and flag the novel.

## Accuracy over readability — contract

Semantic fidelity beats fluency. Idioms, proverbs, cultivation/register terms, measure words and culturally loaded terms are rendered literally (and carried with an annotation) and not replaced with English equivalents. Honorific register changes are preserved and annotated. No smoothing, no “naturalising” rewrites, no added explanation.

There is a new translator output: annotations. For any idiom, measure word, cultural term or wordplay - the translator emits a span with a note explaining the literal meaning, why it’s an idiom, cultural context, origin, wordplay etc. The reader will display those as footnotes or tooltips and the novel page will have a “cultural notes” list.

Reviewer defect classes:

* accuracy: omission, addition, hallucinated content, wrong referent, wrong name, wrong gender, wrong count/number
* fidelity/cultural: domestication of an idiom, register flattening, dropped cultural term, unannotated wordplay

Both kinds are blocking findings.

## UI

* Library: novel grid, progress (number of chapters up-to-date by stage), new-chapter badge
* Novel page: list of chapters with state and failure reason, pause/resume/retry buttons, the library tab (cast cards, style, open questions)
* Chapter page: reviewer findings + fixer iteration history; stalled chapters show residual findings verbatim
* Reader: phone-first; font size, dark; stores reading position; annotations shown as footnotes/tooltips; novel-level “cultural notes” panel. Comparing the translation against what the site said is the reader’s “show scraped bytes” view.
* Add novel: user pastes URL and clicks “start scraping”. UI will show a probe: first 5 chapters discovered then a dry-run translation of the first few paragraphs. Only then start a real run.
* Queue: list of all jobs
* Status (doctor page): app, VM, firewall state, model router connectivity
* Settings: pinned translation target (base URL, model, parallelism, run window) with preflight verdict and last probe latency visible
* Adapters: one card per site, provenance (Pi session id, model version, timestamp), the source, quarantine button
* Per-novel token counter (input/output tokens)

Vanilla JS SPA, no build step, served by the app (same port). Progress goes over SSE (requires flushInterval and no response timeout in the route file)

## Portcullis integration

The merge procedure has exactly one owner: **`deploy/portcullis/fragments.md`**, with the artifacts
to merge (`traefik-dynamic/armarium.yml`, `traefik-dynamic/armarium-edge-middleware.yml`,
`authelia-rule.yml`, `fragments.md`) beside it. 

* one route, to the UI/API port only. Nothing may ever route `ARMARIUM_SUBMIT_PORT`.
* `ARMARIUM_EDGE_KEY` is one string held in two files, and Armarium is the one that generates it. The panel fills the placeholder with Armarium's value.
* the guest has no route through Traefik at all. Its only way to the app is the unrouted submit listener, over `virbr0`, with the machine token in both directions — which needs the two DNS rules on the bridge (tcp and udp); the submit port needs no rule of its own, because docker’s DNAT precedes ufw’s INPUT chain.

## Secrets and env vars

Portcullis (`/opt/panel`) is the admin and secrets source for everything on the server, and Armarium takes
its model key from there rather than keeping its own. Armarium's copy of the value sits in its own env as `ARMARIUM_LLM_API_KEY`. `deploy/setup.sh` copies it across at install
from `ARMARIUM_PANEL_ENV`.

| var | where | what it does |
|-----|-------|--------------|
| ARMARIUM_EDGE_KEY | .env and /opt/armarium-repo/.env | credential for the app (Traefik armarium-edge middleware); generated by setup.sh, then copied into the panel's secrets by hand |
| ARMARIUM_VM_IP, ARMARIUM_PORT | /opt/armarium-repo/.env | address/port for the VM’s ingress/dispatch API (the app’s outbound target) |
| ARMARIUM_SUBMIT_PORT | portcullis .env | the app’s internal submit listener port (the port the Traefik service URL must never point at) |
| ARMARIUM_BIND, ARMARIUM_EDGE_SUBNET, ARMARIUM_OPS_SUBNET | /opt/armarium-repo/.env | guest firewall configuration |
| ARMARIUM_LLM_API_KEY | app env **and** the guest image | the model key itself - Portcullis' `LLM_API_KEY`, mirrored. |
| ARMARIUM_PANEL_ENV | /opt/armarium-repo/.env | where Portcullis keeps its env file: read by setup.sh for the key above, and by the host doctor to compare the two edge keys. Never read by the running app |
| ARMARIUM_SUBMIT_TOKEN | app env **and** the guest image (both halves verify it) | credential for the machine API in both directions (doesn’t have access to model or panel API). Generated by setup.sh |
| ARMARIUM_DB, ARMARIUM_STORE | .env | paths to SQLite DB and on-disk file store |


## Doctor — GREEN

The following checks pass:

* App responds to healthz
* SQLite DB is writable
* Blob store disk mounted - and both it and the guest state disk resolve to the /models filesystem (not to the root fs)
* Model router present; Traefik service URL for armarium router only points at the UI port (:8790); no router rule claims the internal submit port/namespace
* ARMARIUM_EDGE_KEY agrees in both .env files
* VM running
* VM firewall running (guest nftables)
* VM firewall EGRESS denies RFC1918 / edge subnet except the app / link-local (and has exactly the allowed router exception)
* VM egress rule present
* Run one scraper session for an installed adapter, against the generated shapes and then against one real page through the guest
* Call the model router end-to-end

Not yet proven on the server: the VM reachable **from the containers**, not only from the host (`vm_dispatch`) — a container's packets cross the host's FORWARD path, where libvirt's firewall for the NAT network refuses a new connection to the guest's segment, while the host's own connects leave by OUTPUT and pass either way. The doctor checks it and `deploy/dispatch-route.sh` opens the flow; that the rule clears a container's connect is still unproven (see `deploy/portcullis/RUNBOOK.md`).

## Day 2

| need | do |
|------|----|
| status | the UI’s doctor page → `GET /api/doctor` |
| planned reboot of VM | `virsh reboot armarium-guest` |
| config sync | `make sync` |
| doctor | `sudo make doctor` for the host half, `GET /api/doctor` for the app half |
| add a novel | paste URL into the UI |
| retry a failed chapter | button on chapter page |
| see what an agent was shown, answered and refused for | “show the runs” on the chapter page → `GET /api/chapters/{id}/runs` for the `agent_runs` rows themselves, then `GET /api/agent-runs/{job_id}/artifact?name=…` for the job directory it was handed (`job.json`), pi’s own event stream (`events.jsonl`) and any answer kept under `model_output/` instead of stored. The client names an artifact and never a path: the route resolves the name against that run’s own row and refuses anything outside the store |
| rename a name everywhere | “Rename…” on the card → `POST /api/novels/{id}/library/rename`, which re-renders stored chapters and says what it touched |
| rotate keys | edit both .env files, make update, then armarium-sync |
| rebuild the guest image | `sudo -E unshare -m deploy/guest/build.sh`, then `deploy/guest/register.sh` (defines and starts; a running guest is refused, with the replace commands printed), then `make sync`. Any change under `app/guest/`, `adapters/`, `agent-config/` or `deploy/guest/` needs this — `make update` restarts the guest but never rebuilds it |

The first four rows are commands because this repo ships no panel actions: the buttons (`armarium-status`, `-doctor`, `-sync`, `-update`, `-vm-restart`) are what `deploy/portcullis/fragments.md` §5 asks the panel for.

## Tests

* Adapter tests run against **generated** pages (`test/mocks/synthetic_site.py`) with the three reference adapters in `adapters/examples/shape_a.py`, `shape_b.py` and `shape_c.py`. No site, no capture, and nothing site-specific committed — which is also why the suite gives the same bytes on every machine.
    * Shape A: index page, one chapter page, the download landing page, the whole-novel TXT (GB18030, CRLF). Shape B: the page-that-is-a-chapter and its table of contents, with no list and no file. Shape C: a list of chapters where each chapter is cut over consecutive pages, the directory linking the first piece and nothing else.
* An adapter cannot be activated unless it satisfies the contract and the guest ran it over the evidence.
* Role briefs are gated, not free text: `check_role_briefs` fails the build if a dispatched role has no brief, if a brief is a stub, or if a brief belongs to no role
* Replay harness runs the whole pipeline on a fixture novel with a stub model
* Run guest conformance tests over the VM’s firewall
* New adapter can’t merge without a fixture
* `make test-live` is separate, needs `ARMARIUM_LIVE=1`, and is never in CI: `test/live/test_real_model.py` sends one chapter through the real router, `test/live/test_agent_loop_live.py` closes the whole loop through a booted guest and ends with the librarian filing its names, and `test/live/test_site_live.py` asks one real paginated site for one bounded visit and then proves the hour ledger refuses the next ask

## Decisions

| decision | outcome |
|----------|---------|
| Who can access it? | Admins only |
| Hostname? | armarium.pietrasik.top |
| Reuse servitor VM vs own VM for scraping vs agents in a container | Own KVM VM for scraping |
| Does scraper VM have a model key? | Yes |
| What language are we scraping? What language do we translate to? Is Radiance good enough or should we use an API? | Chinese->English with extensible languages and language-specific translator prompt sets. Radiance for now. |
| Do we explain the language in the prompt? | No, the prompt is only the task spec. We assume the translation model is an expert in the source language |
| How do you author new site adapters? Only you or agents draft and you approve? | Agent-authored, automatically. |
| Should scraping be allowed on any site, or only an allowlist? | Any novel site. The guest's own addresses are dropped by its ruleset; that is the boundary, not a list. |
| Do you want to export novels as ePub/zip in the first version? | No |
| How do you want to configure GPU allocation for the seat which does the translation? | Out of scope (handled in panel). Armarium never touches this |
| What limits do you want on scraping/translation speed? | None - everything that looks like a limit is a setting you can change. The only pacing is the politeness setting per site (to not get the server IP blocked) |
| How do we configure the LLM translation API? | A configurable OpenAI-compatible base URL and model name - changeable without redeploy (Settings view) |
| Do we publish a translation right away and review it later? Or review before publishing? | You are a single user. The convergence loop will handle translation accuracy automatically. |
| What kind of scale do you expect? How many novels? How many chapters in a novel? Updates per day? | Be faster than the reader’s reading speed. |
| What’s the backup policy for /models/armarium/store? | No backup tooling (accepted risk) |
