# Armarium DESIGN.md

v0.6 — 2026-12-07

> `specs.md` is the owner's hand-written brief and it wins any contradiction. This file is
> derived elaboration: where the two disagree, `specs.md` is right and this file is the bug.

## What it is

Self-hosted novel scraping and translation site. Give it a novel URL and it scrapes the novel slowly on purpose to avoid being blocked.

It then translates the novel chapter-by-chapter, reviews the translation and keeps the names, places, concepts and terms consistent from chapter to chapter (the cast files). Then you read it there.

The app doesn’t require any authentication - it’s fronted with authelia.

## Shape

The key decision here is to separate it into a scraper VM and the app process doing everything else. The agents run in the VM (specs.md: "The agent should probably be Pi agent inside a VM") - the app dispatches work to it and ingests what comes back, and keeps only the model calls it makes about the model itself (preflight and the doctor's router probe). An earlier draft of this sentence read "including LLM calls", which contradicted everything below it; the implementation was built to the wrong half, which is how a guest with no `agent-config/` and no route to the model came to report itself healthy while every translate job was doomed. Both halves exist now: `agent-config/` ships read-only into the image, and the app pushes literal router addresses into a firewall exception the guest cannot install for itself (AGENTS rule 17).

The app is a host process under systemd (`deploy/systemd/armarium.service`, `User=armarium`, running out of `/opt/armarium-repo`), not a container — the shape Servitor deploys in. Where this document says "app container" below, read "the app's own box": the isolation it is arguing for is between the app and the VM, and it does not depend on the app being containerised.

The reason is that scraped web pages are untrusted input for the scraper agent and it’s also the only part of the system which will need to access the internet.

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
(ufw route allow from <VM_IP>/32)

(panel-do -> /opt/armarium-repo/deploy/*.sh, root-owned deploy key)

```

This is the same way of integrating as Servitor is. The only new host firewall rule will be the egress rule for the VM NIC.

The app will dispatch scrape jobs to a port on the VM ingress interface - a plain HTTP port on the edge bridge network.

No Traefik route and no subdomain for it (like the private fleet LLM instances aren’t proxied by Traefik and are addressed by panel-api by container name/IP:port). The agent posts the results back to the app. These requests pass the VM firewall only from the edge subnet and then are verified on the app side with a key too - reachability from edge segment is not a gate.

Note that “submit to app” endpoint will be a second listener on a port in the app container which the Traefik service URL never points at - that’s how the invariant that no router may claim the internal namespace is upheld (panel-api /machine path only exists on the router-less host bind and portcullis doctor fails on any Traefik rule which would claim it)

The three keys:

* ARMARIUM_EDGE_KEY for the browser-facing UI endpoints. Traefik-injected into the armarium-edge middleware header X-Armarium-Edge-Key and re-verified in the app on every route including SSE streams.
* ARMARIUM_SUBMIT_TOKEN authenticates both machine directions: the VM verifies it on its dispatch endpoint (app → VM), the app verifies it on its submit endpoint (VM → app), constant-time compare, and it grants neither model nor panel access.
* OMNISSIAH_API_KEY (== LLM_API_KEY value) authenticates LLM calls from both the app container and the scraper VM, via the llm.pietrasik.top fallback router.

## Trust boundaries

These are the invariants:

* All text that enters the system (scraped pages and UI input) is data and never code. Scraping strips HTML tags and the UI will render only the extracted text. The “view raw” screen is the only XSS vector and should escape/text/plain.
* The app doesn’t authenticate the user (authelia does) but every request should carry the edge key (injected by armarium-edge middleware in Traefik and re-verified by app on every route, including SSE). Additionally, like panel-api, the app will re-verify that the request header Remote-Groups contains admins (as a second, independent check on every route). No authentication does not mean no credentials - any container in the same segment can address the app port. Running the app in dev mode without an edge key requires binding to loopback.
* The scraper VM has a one-way submit API and can not read/write the novel DB or store.
* The scraper agent can not see the panel token and doesn’t need it ever.
* The scraper VM can reach the model API on the router at all times (https://llm.pietrasik.top/v1). It can not address anything else on the LAN (blackholed in its guest firewall - SSRF/LAN-pivot defence). The app does not need any internet egress either (the only host-local upstream is the LLM router), deny it there as well.
* The guest firewall drops all direct outbound traffic to 80/443 entirely. So there is only one way to reach a public IP from the VM - through the guest proxy, which enforces an allowlist of novel site domains (and a blanket deny of private ranges) too. This allowlist will be stored in a table in the app’s SQLite database and editable in the UI. Changes will be pushed to the guest by the app over the existing dispatch channel (already authenticated by ARMARIUM_SUBMIT_TOKEN) and the guest will rewrite its proxy’s config and reload it (not restart the VM, not re-sync anything). The seed set in the guest image will apply on first boot and then the DB will be the authority. Doctor will compare the allowlist applied in the guest to the DB row and WARN on drift. What the UI will never be able to touch is the mechanism by which the proxy is the only path to reach any public address - that is implemented by nftables rules dropping direct outbound 80/443 in the guest image and its units. So the UI can only widen the set of destinations - but it will never be able to remove the choke point. Every allowlist change will also be an events row plus a journald line in the guest.
* The scraper agent is free to try to reach whatever it likes from the code it writes. Only the proxy and the guest firewall can confine it. This is an honest limit: if an allowlisted site is hostile, we still connect to it to scrape. What this blunts is an agent pivoting to exfil to an attacker, or using attacker C2.
* One app process, nothing privileged. There’s no path from the app to panel-do (those actions are panel->host)
* All cleanup actions go through one release path
* Job claiming in the DB - crash during a chapter can’t corrupt a novel, replay is safe
* No caps - the same rule as Servitor’s DESIGN.md: the only real boundaries are the VM, the slot uid, the egress allowlist and the keys. Anything that looks like a limit - translation concurrency, number of fix rounds, run window - is a setting you can edit, not a ceiling the app enforces against you. The counters (tokens in/out) exist to be read. Not to enforce anything. The only exception is site-politeness pacing, and it exists to protect the IP of your home server from getting flagged and blocked by sites you want to scrape, not as a cap on you.

## Components

* app/ - one unprivileged process (`python -m app.main --role all`): the UI/API listener, the machine submit listener and the queue loop, plus every worker handler (scrape dispatch, translate, review, fix, library, poll), the annotation store and the doctor. The chapter roles are not code paths in here - they are `pi` runs in the guest; what runs in the app is the dispatch, the byte checks on what comes back, and the only writer of the database, the store and the library files.
* static/ - the SPA. Vanilla JS, no build step, served by the app on the same port (`/static`, sent with `cache-control: no-cache` because a stale app.js is a UI that lies about what the server can do). No bundler, no framework, deliberately.
* adapters/ - only the contract (`base.py`), the run-time loader and its safety boundary (`registry.py`), and the two reference shapes shipped to the drafter. **No site adapter lives here or anywhere in git** (`app/adapters_runtime.py`): adapters are stored objects + table rows + a materialised directory, pushed to the guest by digest.
* agent-config/ - the role table (`roles.json`) and the role briefs (`roles/*.md`) shipped read-only into the image at `/opt/armarium/agent-config`. These are the prompt contracts: translator, reviewer, fixer, librarian, adapter_drafter, adapter_reviewer. Any decent CN->EN model understands its language better than a coding agent can describe it, so a brief carries the TASK contract - output shape, annotation rules, no-domestication, what a finding is - not a style lecture. A brief change reaches a running guest only through an image rebuild.
* app/library/ - the cast files and their half of the code: `entries.py` (a card, its `locked:` fields), `index.py` (the cache rebuilt from files), `ledger.py` (the create-only librarian), `rename.py` (a rename that reaches into stored chapters), `migrate.py` and `reconcile.py` (the operator CLIs).
* Chapter-number and title parsing (including Chinese numerals - 第123章, 第一千二百三十四章 -> int) is done by code, in `app/text/numerals.py`.
* deploy/guest/ - build.sh, image.qcow2, sync.sh, doctor.sh, update.sh, nftables.conf (clone of servitor’s)
* deploy/portcullis/ - INSTALL.md, RUNBOOK.md, traefik-dynamic/armarium.yml, panel-do/armarium_actions.go
* test/ - tests for everything else

Armarium will carry its own deploy/guest/ fork. It is deliberately not coupled to Servitor’s repo (no submodules or shared code). Accept the downside: any fixes I make to Servitor’s image build machinery won’t propagate. I expect the fork to diverge (Armarium won’t need per-session slot browsers, chat UI or VNC - it needs a proxy, per-site browser profiles and a batch driver).

The guest build script will output its result (root disk + kernel and initrd - GBs) to /models/armarium/images/ (an argument to the script). This is different from Servitor whose images live inside the repo checkout at deploy/guest/images.

## Data model

SQLite:

```sql
create table novels (id, url, title, author, synopsis, status, complete, state, progress, created_at, last_poll, error, source_lang, target_lang, politeness_tier, fix_rounds, tokens_in, tokens_out, adapter_id, cover_path, bulk_path, bulk_sha256, bulk_bytes, last_read_number);
create table chapters (id, novel_id, number, kind, title, state, failure_reason, current_translation, current_revision, url, adapter_id, content_hash, word_count);
create table chapter_revisions (id, chapter_id, created_at, raw_html_path, extracted_text_path, content_hash, fetch_metadata_json, adapter_version);
create table translations (id, chapter_id, revision_id, created_at, model, prompt_version, target_path, completeness_ratio, reviewer_verdict_json, fix_rounds_used, tokens_in, tokens_out, status);
create table annotations (id, translation_id, span_start, span_end, kind, note);
create table review_findings (id, translation_id, iteration, severity, kind, span_start, span_end, detail, resolved);
create table jobs (id, type, novel_id, chapter_id, payload_json, priority, state, claimed_by, claimed_at, attempts, last_error, not_before, created_at, finished_at);
create table site_contacts (host, last_at, next_at, fetches, last_job_id);
create table sessions (id, kind, novel_id, adapter_id, pi_session_id, state, created_at, finished_at, exit_code, provenance_json);
create table events (id, novel_id, chapter_id, type, message, created_at);
create table allowlist (id, domain, note, added_at, applied_at);
create table settings (key, value_json, updated_at);
create table adapters (id, site_id, adapter_version, hosts_json, state, source, pi_session_id, model, created_at, diff_path);
create table library_index (novel_id, term, target, kind, literal, aliases_json, slug, gender, role, locked, first_seen, last_seen, mentions, sha256, path, updated_at);
create table agent_runs (job_id, role, novel_id, chapter_id, revision_id, library_digest, job_path, events_path, state, queue_job_id, translation_id, files_json, problems_json, directives_json, reason, tokens_in, tokens_out, reasoning_tokens, dispatched_at, finished_at);
-- This table is read by the chapter page (`GET /api/chapters/{id}/runs`): it is the record of what each
-- agent was shown and answered, which is what an operator looks at when a chapter will not converge.
create table meta (key, value);
```


The provider settings (base URL, model name, key reference, optional window, concurrency) are a set of settings rows in the app, edited through the UI Settings view (never env).

On-disk blob store in /models/armarium/store:

* raw/.html.gz, txt/.md, art/cover.*

Revisions and translations are immutable. “Current” is a column on the chapter row. This is how “fix a name everywhere later” will be cheap.

### Storage

The root filesystem of my server is nearly full so nothing large can go on it. All the big things go under /models/armarium:

* /models/armarium/images/ - guest build output (qcow2 root disk + kernel/initrd - GBs). `build.sh` writes them into `deploy/guest/images/` in the checkout and keeps the newest two plus anything a domain still names, because every published image is a plaintext copy of both baked secrets
* /models/armarium/store/ - the app's SQLite DB (which is also the queue), the content-addressed object store, the materialised adapter directory and the cast files. Owned by `armarium`; created by the service itself, never by a root-run script or the doctor

There is **no guest state disk** (Servitor has one, and this list used to claim one): the guest's only writable path is `/var/lib/armarium`, mounted tmpfs, and nothing in it is worth a disk — the allowlist, the router exception, the adapters and the learned pacing are all re-pushed by the app (AGENTS rule 17).

Text is small (a few thousand chapters will be a few hundred megabytes) but cover art and browser profiles are fat.

There’s no backup infrastructure on my server and I trust my drives, so no backup tooling in v1 - and that
is a decision, not a gap to close before the first deploy: `specs.md` does not ask for one and nothing in
the tree promises one. Keep in mind that raw HTML text is re-derivable at politeness cost (a full 2000
chapter recrawl is a day of requests) but the translations are irreplaceable (many LLM hours). The current
layout (one SQLite file and one directory tree) is easy to copy if I decide to back it up later - and if
that day comes, the database is in WAL mode, so it is `sqlite3 <db> '.backup <path>'` and not a `cp` of a
live file. `deploy/portcullis/RUNBOOK.md` step 10 lists what would have to be taken together and what
rebuilds itself.

## Sizing

Servitor guest default sizing: 24 vCPU, a 64 GB memory ceiling with 16 GB initial memory, and a separate 200 G state disk.

Armarium's guest is sized by `ARMARIUM_GUEST_RAM_MB` (8192 in `pins.json`, which carries the server profile;
a laptop build passes 4096 and the manifest records which was built). The agent's own cgroup ceiling is a
build-time drop-in, `/etc/systemd/system/armarium-agent.service.d/30-memory.conf`, sized as the guest's RAM
minus about a gigabyte - so `agent_concurrency` in the UI, `ARMARIUM_GUEST_CONCURRENCY` in the image, and the
memory that actually backs them are three numbers that all have to move together, and the reason the ceiling
is generated rather than a constant in the shipped unit. Ask for more sessions than the ceiling holds and the
runs die in the cgroup, which reaches the queue as a failed job that never mentions memory.

Armarium guest sizing recommendation: 8 vCPU, 8 GB initial memory with a 32 GB ceiling (as Servitor’s domain template’s <memory> and <currentMemory> elements with hotplug via balloon device), 40 GB root qcow2 image and a 100 GB state disk at /models/armarium/disks/armarium-state.raw.

Reasoning: there’s no inference in this guest (models are on the fleet). The memory will be used by headless-per-site chromium instances (about 1 GB each when there’s a live profile) and a Node Pi session per site. The CPU is going to be I/O bound waiting on HTTP responses and parsing HTML - a scraping guest should be at near-zero CPU between chapters. 100 GB is many years worth of browser profiles, fixtures and cached raw novel text (2000 chapter novel gzipped is probably 100-200 MB). Servitor’s ceiling is already 64 GB so I should be careful with the ceiling for both guests when summed against my actual host RAM (they won’t both balloon at once).

## Pipeline

Novel states: queued -> probing -> scraping -> translating -> up-to-date -> paused -> blocked(needs human)

Chapter states: discovered -> fetched -> extracted -> queued -> translating -> reviewing -> fixer -> final, rejected(anomaly), stalled(fixer iterations exhausted), failed(retryable)

The DB is the job queue: workers poll the jobs table and claim a row atomically. This is crash-safe.

Throughput target: Armarium must keep ahead of the reader’s consumption rate. Being blocked by a site is worse than being slow.

A 3k word chapter = 8-10 minutes of reading => 6 chapters/hour of translation throughput is enough. Scraping at 30-90 seconds per chapter serially will yield 40-120 chapters/hour per site. So translation will never be the bottleneck but scraping is. Never spend politeness budget, just let translation fall behind scraping a bit.

Politeness defaults per domain: serial, exactly one in-flight request at a time, one cookie jar per site, one fixed UA and headers fingerprint per site.

* safe is the default tier: 60-180 seconds between requests per domain + jitter, and the first ~20 chapters of any never-before-used domain are fetched with twice the interval; exponential backoff on 403/429/timeouts to 6 hours and then 24 hours (after which the novel is blocked); resuming is a human button.
* normal: 30-90 seconds between requests per domain
* aggressive: 10-25 seconds between requests per domain

This is per-domain - different domains on the allowlist are independent and crawling 5 of them simultaneously costs nobody any reputation.

This is all important because the VM’s egress IP is the same IP as the home server, the residential one that has all the other self-hosted services too.

A 2000 chapter novel would take 17-35 hours to scrape and about 4-8 “translation windows” to translate at 2-3 chapters in parallel on a single model seat at a few minutes per chapter.

Scrape queue ordering must be in reading order: always lowest unfinished chapter number first per novel. A novel you are reading right now will get priority.

## Site adapter contract

“An extension for that particular site.” Small python modules.

* site_id
* matches(url)
* probe(first_chapter_url) -> NovelMeta + chapter links in order
* chapter(url) -> Chapter(title, number, html|browser_flag)
* bulk(novel) -> bytes? - the whole novel as a file when the site offers it
* Politeness settings (intervals, retries)
* needs_browser flag - JS/bot wall, then the VM will drive a chromium (with uBlock Origin) with a profile which is per-SITE not per-slot
* extractor tests against generated pages (`test/mocks/synthetic_site.py`), no site and no capture needed

There will be three types of fetch: “plain python http”, “use the scraper VM to fetch this URL with the browser profile” and “download a bulk file of the whole novel”

### Where an adapter comes from

An adapter is not a file in this repository, and never was a good candidate for one: it is a claim about somebody else's server that goes stale on their schedule, and the pages it must be tested against are somebody's novel. So an adapter is data — an immutable object in the store, a row in the `adapters` table saying which version is active and where it came from (`source`, `pi_session_id`, `model`), a file materialised into `ARMARIUM_ADAPTER_DIR` on every start, and a copy the worker pushes to the guest by digest. `python -m app.adapters_runtime install|list|quarantine` is the operator's door, and it goes through the same checks as everything else, because an operator path with no checks is how the checks stop meaning anything.

The door is the agent pipeline, and it has two agents in it: gather the evidence (the pasted URL, the directory it sits in, same-path links — fetched by the guest, under a politeness tier, once per novel) -> draft the module -> automated checks -> **review by a second agent** -> activate, with a bounded revise loop and a park when the rounds run out. The drafter has no fetch tool: it writes selectors against pages the pipeline brought back, which is the only version of this where step three means anything. The reviewer is not ceremony. "The adapter ran" says nothing about whether it parsed: a scraper that quietly keeps page furniture in the body, or treats a chapter title as the first paragraph, produces *plausible text* and every downstream stage will translate it happily. The reviewer is shown the draft and the evidence (probe output, extracted chapters against the pages, the invariants) and answers for the mis-parses that look like prose — the failure shapes this project has already paid for: a page that *is* a chapter, a URL number one greater than the chapter number, a page stepper inside the element holding the text, an off-site download host.

Automated checks, all required before an adapter becomes active: the contract is satisfied; `adapters/registry.check_source` passes **in the guest as well as in the app** (a fixed import allowlist, no `open`/`eval`/`getattr`/`__globals__`; the app grading code it generated is the app marking its own homework, and the guest is the box with something to lose); probe finds the novel the operator named; extraction round-trips through `app.text.split` with monotonic chapter numbers; the page path and the bulk path, if the site has one, agree byte for byte; output sizes are within bounds; the politeness tier is declared rather than defaulted.

The adapter is imported and executed only inside the scraper VM as the agent uid — never in the app's process, and it has no path to the database, the store or the panel. When its chapters start producing anomalies the adapter is quarantined (`state='quarantined'`), which drops it from a running process and from the guest, and the UI shows the provenance (session id, model, timestamp) beside a button to go back to the last good version.

**Built:** both halves. The run-time half is store, table, materialise, guest push and digest report, quarantine, doctor check, CLI, and the two generated shapes plus reference adapters that prove the contract (`adapters/examples/`). The pipeline half is `app/adapter_loop.py` (evidence through the guest, the drafter's and reviewer's job directories, the merged both-sided check, activation that ends in a probe of the operator's own URL) and `app/adapter_result.py` (what an answer means: review, redraft, activate or park), offline-proven end to end in `test/integration/test_adapter_pipeline.py`. **Not proven:** an adapter that a model wrote and the pipeline installed. The live run happened and stopped one step short of that: the guest fetched the pages, the router exception went in, a real `pi` session read 203 560 tokens of pages and reference adapters and settled with a thinking block as its last message — 20 741 output tokens, no file — so the run was refused and the novel parked. That is the bounds working, not the drafting working — and the drafting's own cause turned out to be a number nobody chose: pi defaults a model to a 128 000 window and 16 384 output tokens, reasoning shares that limit on this API, and both runs were cut off mid-thought. The router advertises 500 000 and 250 000, so the run now asks for the model's own window (`agent-config/models.json.in`, filled from the dispatch) and thinking stays exactly as it is. The brief also tells the drafter to write the module before reading every page. The reviewer has still never seen a plausible-but-wrong selector, because nothing has gotten that far.

Adapters are versioned and read-only (the id is stored in the chapter revision)

A generated adapter is auto-flagged as bad when its chapters start producing anomalies. The UI will show the diff, provenance (Pi session id, model version, timestamp) and a button to pin to last-good.

## Shape B: the shape that disagreed with the first

The pilot site was one shape of site; a contract needs a second opinion. This second shape disagrees with the pilot on every axis that the pilot site was built around, which is why we added it:

* No chapter list, no whole novel file. The unit that the shape gives you is a *page*. Its CMS cuts up the book to a fixed length. So the author’s own chapter markers (第001章 etc) are content *within* these pages – sometimes several chapters in a page, sometimes a chapter split across a page boundary, a page may even end mid-sentence.
A chapter here is the same as one page (the adapter warns you about this in its probes). `bulk_links()` returns nothing because there’s nothing to link.
* This makes politeness a design question rather than a setting: 292 pages is 292 requests behind `site_request_gap_s` (one ask per `site_request_gap_s` per host — four minutes shipped, ±25% noise — recorded app-side in the `site_contacts` table) and the politeness tier, which paces the number of pages within one visit. The pilot’s whole book was one request; this is two hundred and ninety-two and the table is what keeps it honest, not hope.
* The identity fields are written out in prose. There are no og: meta tags and no status: the title is in `<h1 class="article-title">`, the author name after 作者： in the novel blurb paragraph, and the book is finished when there is a 【完结】 stamp in the novel blurb. `NovelMeta.complete` – our rule that finished novels are scraped once and never polled again – now hangs off a sentence.
* The navigation is inside the article element, so the selector that finds the novel text finds the site’s navigation. We strip the navigation from the HTML before extracting the text – it can’t be done in text because a text watermark can’t tell `<div class="pagination2">` from a sentence that happens to start with 目录, and if we fail we silently paste navigation links into the middle of a chapter.

### What this site shape changed in the plan

A site without a bulk file can only be had one page at a time and our app dispatched *all* the missing chapters to the guest in one scrape job. The guest would then walk them in one job, paced by the politeness tier: 292 pages is a ten hour scrape job on a disposable box that will forget everything if it dies halfway through. We learned three things.

* `scrape_batch` (25) is the max number of pages that one visit can get. This is sent as `limit` in the scrape dispatch to guests and obeyed by `scrape_contract.run_scrape`, our real guest agent and our mock guest. This limits the number of requests but NOT the number of chapters stored – the bulk path ignores this number deliberately because downloading a whole novel file is one request and then chopping its chapters up will lose the end of the novel then re-download it every time you visit the site ever again.
* `app/ingest.py` compares the site’s list of chapters to the novel’s existing chapters and enqueues an ordinary scrape job with the missing chapters. An ordinary scrape job means that the politeness tier gate applies and you won’t visit this site again until the bound is up. So a novel comes to us in twelve visible visits — about fifty minutes at the shipped bound — rather than one hidden ten-hour scrape job. If we don’t get any new chapters, we don’t enqueue a job – an hour loop is still a loop – and we have a person looking at this.
* A scrape submit that we reject now leaves an event row. The guest agent only logs the http status. A 422 with no explanation anywhere in the system is how we first misread an empty response of the bulk download file.

Still open: `scrape_batch` is one number for all sites but a site’s tolerance for pages per visit is a property of the site and should live in the adapter, next to the politeness tier. Until we move it there, a grey site that has pages will get the same 25 that one would be happier with four.

It was also, until we measured it, a number that had never been compared with its neighbours: 2 pages of this shape took 272 seconds through the real guest agent, at politeness tier `safe` (the first 20 pages have double delay). 25 pages would be ~70 min of a synchronous call, far exceeding our timeout for this call. We would then record a failed scrape even though the guest is still fetching and an hour later dispatch a second visit on top of a first visit that’s still fetching.

So we also limit the guest’s visit in seconds (`scrape_visit_budget_s`, 420s), the guest obeys this limit itself by asking its politeness tier pacer how long the next page would take, and the submit and `app/ingest.py` event mention it (`meta.visit_stopped`). The `VMClient` wait time is visit budget plus 2 minutes. That the guest stops itself first is the invariant.

## Translation provider settings

Armarium will never ever touch GPU allocation. It doesn’t have any privileged way to do it, and seats are assigned/started in the panel.

Translation will happen on a manually configured model instance, chosen by you in Armarium Settings view at any time (no redeploy) and optionally overridden per novel.

The setting is an OpenAI-compatible “chat-completions” endpoint: base URL (https://llm.pietrasik.top/v1 for example), model name (measured on that router: it serves “default” and “Qwen3.8-Flash-Next” - “radiance” is the router’s own name, not a model id), API key reference ($ARMARIUM_LLM_API_KEY which is just a copy of OMNISSIAH_API_KEY), optional timeout and extra HTTP headers, concurrency (default 3, edit it however high you like), and a run window (say 22:00 to 08:00) - the latter is just a convenience for overnight runs.

There are no capability caps anywhere in the translation path. No per-role output limit: a request asks for the model’s own context window minus its prompt (naming a number is required, because a request that omits it gets the server’s tiny default). Previous chapters go into the prompt whole, and reasoning stays on (`thinking: auto`) - only if the model spends the entire budget thinking instead of answering is the call re-asked without thinking, and the chapter records that it happened. Measured on this router with a real chapter: thinking on used 40 000/40 000 output tokens and returned nothing, `thinking_budget` was ignored outright, and without thinking the same chapter took 16 s.

Since the setting is only a URL and a model name, you can point it at a seat on the fleet today and at something else tomorrow, just edit the settings.

Before running a translation batch on that endpoint, the app checks GET /v1/models against the base URL and asserts the correct translator model is loaded and measures latency for one translation. If it fails, the jobs stay QUEUED and the reason is visible in the app. No silently falling back to a different endpoint.

## Convergence loop

There is no publish/pending-publish state for a human because you are the only user.

The convergence loop is:

1. Translate chapter
2. Run reviewer agent - it returns findings, each one: severity (blocking/cosmetic), span in the text and kind
3. Send translation to fixer which takes those findings and outputs translation with them fixed. This happens as an edit operation (not as a whole translation attempt again) to make the loop converge (not thrash).
4. Re-run reviewer
5. Repeat until reviewer reports no blocking findings or you used up the configured number of fix rounds (fix_rounds setting, default 4 - raise it as far as you want)
6. Reviewer still had findings when the number of fix rounds ran out - this is the chapter’s stalled status. It keeps its best translation AND stores the reviewer’s residual findings verbatim (surfaced in the UI, never silently dropped).

Measured 2026-12-06, one 128-paragraph chapter: asked for the whole chapter in one *answer*, the loop spent 141k input / 126k output tokens over four fix rounds and parked the chapter as stalled; asking a 27B model for ~1500-word segments of the same chapter answered in two calls for 24k input / 68k output. That measurement is why `translate_chunk_words` existed, and the segment machinery went away with the chat path it belonged to: one chapter is now one `pi` run, which reads the chapter off disk and writes `draft.md`, so there is no answer length to segment and nothing gets elided (AGENTS rule 15). What the measurement still buys is the number that matters on this router - a model's own window and output limit, learned from the router and put on the dispatch rather than defaulted by pi to 128 000 / 16 384, reasoning and answer sharing one output limit (AGENTS rule 36).

Cost estimate (CN->EN): a typical chapter of 3000 English words will be about 4-6k source tokens and 6k output tokens. The translator+reviewer+fixer loop will run 3-5 calls typically (up to 9 when fix_rounds is left at its default of 4). So expect 25-40k input and 30k output tokens per chapter. tokens_in and tokens_out are counters on the novel row to keep an eye on spending, no budget is enforced and no throttling happens on their basis.

## Name semantics (the library)

Names are `cast/*.md` files now, not a table: the librarian role adds a card when a name appears that nobody owns, the UI edits cards, and a field named in `locked:` is off-limits to every agent - `entries.patch()` refuses it unless the caller is the authenticated route or the operator CLI passing `force=True`. `library_index` is a cache rebuilt from the files (`python -m app.library.reconcile`), so nothing about a decision lives only in a row.

If the reader hates a name: rename it. `POST /api/novels/{id}/library/rename` re-renders the `final` chapters immediately (a string substitution over stored text, no model), stores the result as a **new** immutable object and moves the pointer so the old rendering stays readable, re-queues the chapters that were not final, and reports what it touched - including the reader annotations that could not follow the change, which are dropped and counted rather than left pointing at the wrong word. Never re-scrape. The card route refuses a changed `target` once the novel has stored text, because an edit that leaves the book spelling the old name creates two truths.

### CN->EN hard problem

Chinese pronouns (他/她/它) are ambiguous in context, and sometimes the source does not decide at all. English has to pick; Chinese did not.

The design answered this with a pronoun-evidence table and a proximity-based checker over the English. That checker is deleted (with the table), and the reason is worth keeping: on a real chapter it reported "National Defense Student college: pronouns he×3, it×1", the fixer answered every one with "false positive from proximity-based detection", made no edit, and the chapter stalled with the reviewer saying clean. A defect nobody can edit must not be a loop blocker (AGENTS rule 20). What remains is the shape that survives contact with that lesson:

1. a card carries `gender` only while `kind` is `person`, and `locked: gender` is how a decision stops being re-litigated by the next chapter;
2. the reviewer flags a name spelled two ways or a pronoun switch with a citation, as a finding, and the fixer edits it - the checker that "found" these had no edit to make and blocked convergence;
3. an unresolved gender question is a line in `open-questions.md` for the human, which is a thing the reader can answer and no agent can.

Gender and honorific register choices that *are* made become locked fields on the card, so every chapter after them inherits the decision.

Chinese chapters have a lot of watermarking and advertising injected into body text too.

This may include: strings with novel site names (say “笔趣阁” or “www.***.com”), chapter number styles (第123章, 123., 第一千二百三十四章), markers where the text was truncated for paywalling etc.

Traditional Chinese vs Simplified Chinese: the raw text will be preserved as-is, the extracted text will be normalised (a preprocessing step which is recorded in chapter revision metadata).

## Anomaly detection

Detect when the site glitches, skips chapters, publishes out of order or is suddenly a different novel.

Duplicate content hashes, chapter numbers which are not monotonically increasing, word counts wildly off (paywalling truncates), “missing text” markers, novel title or author changing, character name sets diverging. All deterministic, all on the bytes: nothing here asks a model whether the text looks wrong, in a pipeline whose model is the thing that has to read the text next. (A probe that asked a cheap model whether a chapter followed the last one used to be described here; it had no caller, and the only place a scrape result becomes state is the submit listener, which is not allowed to touch the model at all.)

The identity comparison runs **before** the submit’s own title and author overwrite the row — that is the only moment the site’s claim and the stored book are in the same room, and without it a swapped or renamed novel renames itself on the library card with no event. A title is allowed to grow (sites append 完结 when a book finishes); an author changing is a real change.

When something looks off we park the chapter and flag the novel. A flag is not permanent: a later visit that finds nothing forgets the anomaly’s own note (and only that note — an adapter failure or a blocked site keeps its reason until the thing that owns it says otherwise), because a badge that never comes off is a badge nobody reads.

## Accuracy over readability — contract

Semantic fidelity beats fluency. Idioms, proverbs, cultivation/register terms, measure words and culturally loaded terms are rendered literally (and carried with an annotation) and not replaced with English equivalents. Honorific register changes are preserved and annotated. No smoothing, no “naturalising” rewrites, no added explanation.

There is a new translator output: annotations. For any idiom, measure word, cultural term or wordplay - the translator emits a span with a note explaining the literal meaning, why it’s an idiom, cultural context, origin, wordplay etc. The reader will display those as footnotes or tooltips and the novel page will have a “cultural notes” list.

Reviewer defect classes:

* accuracy: omission, addition, hallucinated content, wrong referent, wrong name, wrong gender, wrong count/number
* fidelity/cultural: domestication of an idiom, register flattening, dropped cultural term, unannotated wordplay

Both kinds are blocking findings.

## UI

* Library: novel grid with cover, progress (number of chapters up-to-date by stage), new-chapter badge
* Novel page: list of chapters with state and failure reason, pause/resume/retry buttons, the library tab (cast cards, style, open questions), diff view of raw and translation
* Chapter page: reviewer findings + fixer iteration history; stalled chapters show residual findings verbatim
* Reader: phone-first; paged text, font size/width, dark mode, keyboard nav; stores reading position; annotations shown as footnotes/tooltips; novel-level “cultural notes” panel
* Add novel: user pastes URL and clicks “start scraping”. UI will show a probe: first 5 chapters discovered then a dry-run translation of the first few paragraphs. Only then start a real run.
* Queue: list of all jobs
* Status (doctor page): app, VM, firewall state, model router connectivity
* Settings: pinned translation target (base URL, model, parallelism, run window) with preflight verdict and last probe latency visible; politeness tier per novel
* Adapters: list, provenance (Pi session id, model version, timestamp), diff view, pin-to-last-good button
* Per-novel token counter (input/output tokens)

Static React SPA served by the app (same port). Progress will go over SSE (requires flushInterval and no response timeout in the route file)

## Portcullis integration

The merge procedure has exactly one owner: **`deploy/portcullis/RUNBOOK.md` step 6**, with the artifacts
to merge (`traefik-dynamic/armarium.yml`, `traefik-dynamic/armarium-edge-middleware.yml`,
`authelia-rule.yml`, `fragments.md`) beside it. This section used to carry its own copy of that checklist
and its own copy of the Traefik YAML, and the copy was wrong in three ways at once — it routed
`http://armarium:8790` (a container name; the app is a host process bound to the docker host-gateway
address), it said the app and the VM share the docker edge segment (they talk over `virbr0`), and it
listed a compose service the deployment does not have. A second definition of a procedure is a second
thing to get wrong, so it is gone.

What belongs in a design document is the invariants the merge must not break, and they are unchanged:

* one route, to the UI/API port only. Nothing may ever route `ARMARIUM_SUBMIT_PORT`, and the panel's doctor fails on any Traefik rule that claims it (`test/check_contract.py` checks the same thing inside this repo).
* the route carries `auth-chain@file` (Authelia, `two_factor` for `subject: ['group:admins']` with its `deny` beneath, as a pair above the `*.pietrasik.top` wildcard) and `armarium-edge@file`, which injects `X-Armarium-Edge-Key`. The app re-checks that header and the `Remote-Groups: admins` header on every route including the SSE stream, because "no authentication" means no *session*, not no credential: anything that can reach the port can otherwise read the library.
* `ARMARIUM_EDGE_KEY` is one string held in two files, and Armarium is the one that generates it. The panel fills the placeholder with Armarium's value; it does not invent its own (fragments §1).
* the guest has no route through Traefik at all. Its only way to the app is the unrouted submit listener, over `virbr0`, with the machine token in both directions — which needs two host INPUT rules on the bridge (DNS and the submit port) and is why `ufw_guest_dns` and `ufw_submit_port` are doctor checks.

The armarium repo: mirror servitor's `deploy/portcullis/{RUNBOOK.md,traefik-dynamic,panel-do}` (the
`INSTALL.md` it points at is Servitor's filename for the same content; here it is `RUNBOOK.md`), plus the
README/AGENTS diagram lines and the `HARDENING.md` checklist item.

## Secrets and env vars

Portcullis (`/opt/panel`) is the admin and secrets source for everything on the server, and Armarium takes
its model key from there rather than keeping its own. One key serves the whole fleet and the panel holds it
as `LLM_API_KEY`; Armarium's copy of the value sits in its own env as `ARMARIUM_LLM_API_KEY`, because
nothing in a guest may have a path to the panel's secrets. `deploy/setup.sh` copies it across at install
from `ARMARIUM_PANEL_ENV`, which is the only place the panel's path appears in this repo's configuration,
and it is unset by default so a dev box never goes looking. Armarium never writes to the panel's env: the
edge key it generates is printed and left for the operator to carry into the panel's `secrets.d`, which is
Portcullis' job and not this app's.

| var | where | what it does |
|-----|-------|--------------|
| ARMARIUM_EDGE_KEY | .env and /opt/armarium-repo/.env | credential for the app (Traefik armarium-edge middleware); generated by setup.sh, then copied into the panel's secrets by hand |
| ARMARIUM_VM_IP, ARMARIUM_PORT | /opt/armarium-repo/.env | address/port for the VM’s ingress/dispatch API (the app’s outbound target) |
| ARMARIUM_SUBMIT_PORT | portcullis .env | the app’s internal submit listener port (the port the Traefik service URL must never point at) |
| ARMARIUM_BIND, ARMARIUM_EDGE_SUBNET, ARMARIUM_OPS_SUBNET | /opt/armarium-repo/.env | guest firewall configuration |
| ARMARIUM_LLM_API_KEY | app env **and** the guest image | the model key itself - Portcullis' `LLM_API_KEY`, mirrored. The name is the odd thing about it: it reads as the *name* of another variable and it holds the value, which is what `provider.api_key_env` defaults to. `OMNISSIAH_API_KEY` is the same value under the old fleet name and is read only if that setting is changed to name it |
| ARMARIUM_PANEL_ENV | /opt/armarium-repo/.env | where Portcullis keeps its env file: read by setup.sh for the key above, and by the host doctor to compare the two edge keys. Never read by the running app |
| ARMARIUM_SUBMIT_TOKEN | app env **and** the guest image (both halves verify it) | credential for the machine API in both directions (doesn’t have access to model or panel API). Generated by setup.sh; `build.sh` refuses to bake an image without it, because it is the credential every push into the box is authenticated with and a guest built without one is rebuilt, not repaired |
| ARMARIUM_DB, ARMARIUM_STORE | .env | paths to SQLite DB and on-disk file store |

Nothing here is generated *for* the guest by hand: both baked values come from the same env file `build.sh`
reads for the guest's addresses, so an image and an app cannot disagree about the machine token by
accident - which is the only way a guest ends up answering 401 to the app that owns it.

The guest proxy’s allowlist of domains is a table in the app’s SQLite database, editable in the UI (with the domain name, a note and the time it was added).

The scraper agent is free to try to reach whatever it likes from the code it writes. Only the proxy and the guest firewall can confine it. The mechanism - that the guest proxy is the only way to reach a public IP from the VM - will be part of the guest image and its units and thus unmodifiable from the UI.

Every change to the allowlist from the app will also get recorded as an event log row and as a journald log line in the guest.

The scraper VM model config follows Servitor’s guest convention (agent-config/models.json): OpenAI-compatible base URLs of the form https://<host>/v1 against the fleet hostnames. Servitor’s sync mirrors the host’s /etc/hosts pins into the guest - that’s what resolves https://llm.pietrasik.top/v1 to the server IP from inside the VM (proven by Servitor’s live-prompt doctor check).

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
* Allowlist of novel site domains applied in the guest matches the DB row
* Run one scraper session for an installed adapter, against the generated shapes and then against one real page through the guest
* Call the model router end-to-end

## Day 2

| need | do |
|------|----|
| status | panel → armarium-status |
| planned reboot of VM | panel → armarium-vm-restart |
| config sync | panel → armarium-sync |
| doctor | panel → armarium-doctor |
| add a novel | paste URL into the UI |
| retry a failed chapter | button on chapter page |
| see what an agent was shown, answered and refused for | “show the runs” on the chapter page → `GET /api/chapters/{id}/runs` for the `agent_runs` rows themselves, then `GET /api/agent-runs/{job_id}/artifact?name=…` for the job directory it was handed (`job.json`), pi’s own event stream (`events.jsonl`) and any answer kept under `model_output/` instead of stored. The client names an artifact and never a path: the route resolves the name against that run’s own row and refuses anything outside the store |
| rename a name everywhere | “Rename…” on the card → `POST /api/novels/{id}/library/rename`, which re-renders stored chapters and says what it touched |
| rotate keys | edit both .env files, make update, then armarium-sync |
| rebuild the guest image | `sudo -E unshare -m deploy/guest/build.sh` (RUNBOOK step 1), then `virsh undefine/define/start` (AGENTS rule 26), then `make sync`. Any change under `app/guest/`, `adapters/`, `agent-config/` or `deploy/guest/` needs this — `make update` restarts the guest but never rebuilds it |

## Tests

* Adapter tests run against **generated** pages (`test/mocks/synthetic_site.py`) with the two reference adapters in `adapters/examples/shape_a.py` and `shape_b.py`. No site, no capture, and nothing site-specific committed — which is also why the suite gives the same bytes on every machine.
    * Shape A: index page, one chapter page, the download landing page, the whole-novel TXT (GB18030, CRLF). Shape B: the page-that-is-a-chapter and its table of contents, with no list and no file.
* An adapter cannot be activated unless it satisfies the contract and passes `adapters/registry.check_source` — in the app and in the guest.
* Role briefs are gated, not free text: `check_role_briefs` fails the build if a dispatched role has no brief, if a brief is a stub, or if a brief belongs to no role
* Replay harness runs the whole pipeline on a fixture novel with a stub model
* Run guest conformance tests over the VM’s firewall
* New adapter can’t merge without a fixture
* `make test-live` is separate, needs `ARMARIUM_LIVE=1`, and is never in CI: `test/live/test_real_model.py` sends one chapter through the real router, `test/live/test_agent_loop_live.py` closes the whole loop through a booted guest and ends with the librarian filing its names, and `test/live/test_site_live.py` asks one real paginated site for one bounded visit and then proves the hour ledger refuses the next ask

## Decisions

| decision | outcome |
|----------|---------|
| Who can access it? | Admins only (subject: ['group:admins'] + deny catch-all in Authelia; app re-checks Remote-Groups) |
| Hostname? | armarium.pietrasik.top |
| Reuse servitor VM vs own VM for scraping vs agents in a container | Own KVM VM for scraping |
| Does scraper VM have a model key? | Yes |
| What language are we scraping? What language do we translate to? Is Radiance good enough or should we use an API? | Chinese->English with extensible languages and language-specific translator prompt sets. Radiance for now. |
| Do we explain the language in the prompt? | No, the prompt is only the task spec. We assume the translation model is an expert in the source language |
| How do you author new site adapters? Only you or agents draft and you approve? | Agent-authored, automatically. |
| Retain raw HTML forever or discard after N days? | Forever |
| Cloning servitor’s per-session chromium vs headless pool for scraping | Per-site browser profiles |
| Should scraping be allowed on any site, or only an allowlist? | Allowlist of novel sites |
| Do you want to export novels as ePub/zip in the first version? | No |
| How slow do we scrape sites (politeness defaults)? | The safest defaults (safe tier, 60-180s + jitter, double interval for first ~20 chapters of a new domain) |
| How do you want to configure GPU allocation for the seat which does the translation? | Out of scope (handled in panel). Armarium never touches this |
| What limits do you want on scraping/translation speed? | None - everything that looks like a limit is a setting you can change. The only pacing is the politeness setting per site (to not get the server IP blocked) |
| How do we configure the LLM translation API? | A configurable OpenAI-compatible base URL and model name - changeable without redeploy (Settings view) |
| Do we publish a translation right away and review it later? Or review before publishing? | You are a single user. The convergence loop will handle translation accuracy automatically. |
| What kind of scale do you expect? How many novels? How many chapters in a novel? Updates per day? | Be faster than the reader’s reading speed. |
| Where does the armarium repo live? (Servitor: /opt/servitor-repo + /root/.srv/deploy_key) Where’s its deploy key? (/root/.arm/deploy_key?) | Repo /opt/armarium-repo, deploy key /root/.arm/deploy_key, all large files under /models/armarium (see Storage) |
| Is the guest’s domain allowlist a reviewed file in the repo (synced one-way, same way Servitor’s config gets synced) or should it be edited in the UI? | It is stored in a table in the app’s SQLite DB and editable in the UI. |
| What’s the backup policy for /models/armarium/store? (portcullis make update snapshot only saves configs. There is currently nothing on the server backing up any data.) | No backup tooling in v1 (accepted risk; see Storage) |
| Do we fork the Servitor guest image build machinery into armarium or reuse it? | Armarium will carry its own deploy/guest/ fork. It is deliberately not coupled to Servitor’s repo (no submodules or shared code). Accept the downside: any fixes I make to Servitor’s image build machinery won’t propagate. I expect the fork to diverge (Armarium won’t need per-session slot browsers, chat UI or VNC - it needs a proxy, per-site browser profiles and a batch driver). |
| Servitor guest default sizing: 24 vCPU, a 64 GB memory ceiling with 16 GB initial memory, and a separate 200 G state disk - what to pick for Armarium? (should need way less than that, so pick deliberately rather than inheriting Servitor’s sizing) | 8 vCPU, 8 GB initial / 32 GB ceiling, 40 GB root, 100 GB state disk (see Sizing) |
| Which site to pilot on? | A mobile-readable novel site of shape A — see “Shape A: the shape the pilot taught” below. |

## Shape A: the shape the pilot taught

### The URL number is not the chapter number

In this shape of site the URL number is exactly chapter number plus one. So order chapters by parsing the title (第N章 ...) with our language number parser. Not by URL. (This is the kind of thing we can expect in sites without a chapter list.)

### There is a whole-novel TXT

In this kind of site the book page links to a landing page which has links to the actual novel text file on multiple hosts. There’s a per-novel pass token in the URL so we download the URL by scraping the landing page (do not make it!). And we probably need a Referer header as well.

So there should be a new politeness tier in the adapter contract: bulk(novel) -> bytes? (get the whole novel as one file if the site gives us one)

Our politeness policy should then be “bulk first”: Download the whole novel in ONE request rather than 61 requests to download each chapter. For ongoing novels: download the whole novel once per day. Then split it up into chapters with our chapter number parser. Then we compare this result to the entry list in the index page (we check number of chapters and the titles).

Note: if there’s a mismatch between the bulk result and the index list this is the sort of anomaly that our anomaly section says we should park a chapter on.

We will have to still download each chapter if no whole novel is available (so the bulk tier is a fallback). Also: we will want to periodically spot check a random chapter page against the corresponding chapter from the bulk file because the bulk file may be truncated/edited/watermarked differently than the webpages.

### What this site shape’s adapter actually needs

The bulk tier requires a single request to download the whole novel from beginning to end. GET the landing page, parse the link to the download host out of it, GET this with a browser user agent and a Referer header with the landing page URL. No cookie, no login, no javascript.

The bulk/per-chapter page cross-check in the previous section works for this shape of site.

The bulk novel file also has other data than the body text: there’s a header block at the beginning of the file (“《书名》 / 作者： / 文案”) with the title, author and the novel blurb (which belongs in `novels.synopsis`, and title and author in the novel row; the per-chapter digests that used to have a table of their own are gone - previous chapters travel to the translator whole), and it ends with a series of author notes after the novel is finished. These should be stored as records when we split the file into chapters and not just thrown away.

Chapter page structure: the chapter text is in `<span id="Content" class="f20">`, one paragraph per `<p>`, indented with ideographic spaces U+3000; the first `<p>` is a repeat of the `<h1>` chapter title (we strip this). There are no watermarking strings in the chapter body of this shape. So the cleaning rules in the contract are easy here but they’re still part of the contract for an adapter as we know other sites in this family aren’t so neat.

The 作者有话要说 (“author has words to say”) blocks at the end of chapters are content that sometimes includes the author’s asides and even factual explanations. Decision: we’ll store these and translate them as part of the chapter but make it known as being distinct from the chapter body (we’ll make the reader draw a distinction between this content and the fiction). We won’t strip it out because this is what the annotations are all about.

So for this shape the transforms are: GB18030 to UTF-8, CRLF to LF, strip U+3000, strip duplicated title `<p>`. (As before, we store the downloaded file exactly as it comes in and add transforms in the metadata for each revision.)

These are the four page kinds our generated shape in test/mocks/synthetic_site.py reproduces. A scrape of this shape touches both text host and download host, both of which have to be on the domain allowlist.

(We’ll still not fetch other assets – the image host for covers will be visited only when scraping library art)

### Allowlist

One “site” actually involves multiple domains: mobile text site, the two download sites above and the image host for covers which is spelled differently from the text site. So we need to be able to set domains in our allowlist screen and this site will need all these.

Note that there is a further mirror site mentioned on the page – we can assume mirror sites will change often and the UI should accommodate that (cf. the design of the domain allowlist in the Trust boundaries section).

(We’ll still not fetch other assets – the image host for covers will be visited only when scraping library art)

### Client fingerprint wrinkle

Pages of this shape load a guard javascript which checks for a marker in the User-Agent string, and branches if it finds it. The URL structure shows these pages coming from a stock CMS which is further evidence that this is a shape that repeats in sites run by different people. So this shape of site is probably used for multiple other sites as well and the adapter should cover them all – we need to have a list of hosts in the adapter rather than just a site_id.

(We’re still sticking to the rule of using one user agent string per site; if this site needs the user agent of the app that’s just a setting for this site’s adapter)

## Not in v1

* **The browser fetch tier itself.** The contract asks for it and the plan is written above (`needs_browser`,
  the per-site chromium profile with uBlock Origin, three fetch kinds) and `specs.md` requires it when a site
  blocks plain scraping - but no `BrowserDriver` implementation ships, `pins.json` installs no browser, and a
  scraper that asks for one is refused with `NoBrowser` and a reason naming the absence. That is the honest
  state, written down because `app/fetch.py` contains a `BrowserDriver` protocol and a politeness tier named
  `browser` and reads as if it were wired. Building it means a second uid in the guest (the browser holds the
  egress; the agent that writes code must not drive it), an entry in `ARMARIUM_EGRESS_PORTS`, adblock updates
  needing egress at boot, and its own memory ceiling. None of that is priced yet.
* **Archiving is a flag, and purging is one act.** `POST /api/novels/{id}/archive` sets `novels.archived`: the novel
  leaves the default library list, stops being polled, and no new work runs for it (`Worker.handle` parks what
  arrives, and the route parks what was already waiting). Nothing is deleted, because the store is immutable on
  purpose and the alternative was a delete button on a system whose whole argument is that a superseded answer
  stays readable. Un-archiving re-queues exactly the jobs archiving stopped - not the ones a reviewer parked.
  A book you have finished can then be deleted outright (`DELETE /api/novels/{id}`, `app/purge.py`), which is what
  stops a finished novel sitting on the drive: the bytes are reported by `GET /api/novels/{id}/space` before
  anything is taken, and a novel that is still on the shelf or has work in flight is refused. What it refuses to
  delete is the point of the module - the site's adapter (site knowledge, no novel column on its table, no copy in
  git) and the site's politeness wait both outlive the book.

* User-written marginalia/highlights and multi-user accounts. The translator's structured cultural annotations from the accuracy contract (the annotation spans) are in scope.
* Auto-login to any site’s account (beyond a stored cookie profile if the site needs a logged-in reader).
* TTS / audio.
* Anything on Portcullis other than the four panel-do actions.
* Sharing / distribution.
* Other languages’ brief sets (v1 ships the zh->en briefs in `agent-config/roles/`; adding a language means a brief set and an image rebuild, not a directory of prompt files)
