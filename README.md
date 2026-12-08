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
| browser        |       | armarium-app container                |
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
                                                                            |  Pi agent + per-site chromium        |
                                                                            |  proxy: only novel-site domains       |
                                                                            +--------------------------------------+
```

All text entering the system (scraped web pages and input from the UI) is data and never code. The only possible XSS vector is the “view raw text” screen which escapes everything.

I’m not doing authentication in the app because authelia will be fronting it but each request is supposed to have the edge key injected by the armarium-edge middleware in Traefik and verified again in the app. This is because there is no network isolation between the app container and other containers on the host.

The scraper VM only has a one-way API to send data to the app container. It can’t read or write any data in the novel DB nor the file store on the server.

The scraper VM never gets my panel token. The scraper VM can reach my model router at all times but it can’t access any other machine on the LAN.
The app container also does not need any network egress.

There is only one app process, it does not need to be privileged. All cleanup is done through one release path. The job claim logic in the database prevents a crash in the middle of a chapter from breaking the novel.

No hard-coded “limits” in the app. The one exception is how often we ask a site for something: `site_request_gap_s` (default one hour) is tracked per host in the `site_contacts` ledger, because a rate limit the guest kept would be forgotten by the next rebuild, and it is the server's IP that gets blocked, not this program's. Everything else - context, output length, fix rounds, concurrency - is configurable, and nothing throttles a translation.
The VM, the slot uid in it, the egress domain allowlist, and the keys are the actual limits.

Status: Local development (code, UI, tests, doctor) is done. Translation agents now dispatch for real: `runtime: pi` per role in Operations, one job at a time (`runtime: chat` is still default and fallback). A job is a directory: chapter, previous chapters, index, style, brief, library entries only the chapter names; the app assembles and stores it before dispatch. Returned files are validated by byte checks, and the app is the only writer to SQLite, the object store and the library files. The loop runs end to end offline, against a mock guest and a fake `pi`, and the guest's own runner is tested against that same fake `pi`. No network, VM, model or server is used. The same loop has also been closed through a booted guest and the real router (`ARMARIUM_LIVE=1 make test-live`): translate → review → `final`, then the librarian pass, with real token counts. A new site is likewise handled end to end — a URL with no adapter queues a drafting run, the draft is executed against the pages it was written from, a second agent reviews it, and only then is it installed and pointed at the novel. The server side is untested: Traefik, Authelia, the real bridge to the real novel site (the runbook documents it). The scraper VM is built and boots on this laptop, and the scrape path is closed end to end through it (`./deploy/guest/local-loop.sh`).

## Local development

```
make venv        # creates .venv
make check       # check that no contract is violated
make test        # 364 tests that don’t require VM, model or network
make integration # 270 tests that don’t require VM, model or network (mock site, mock router, mock VM)
make test-live   # the real thing: needs ARMARIUM_LIVE=1 plus a booted guest, a real router, and for one of them a real novel site
make lint        # python lint
make doctor-local  # checks things locally that don’t require server/VM/model access
```

`make guest` builds the scraper VM image with `sudo ./deploy/guest/build.sh` (run it, then `virsh define deploy/guest/domain.xml && virsh start armarium-guest` and check the loop with `./deploy/guest/local-loop.sh`; add `ARMARIUM_ROUTER_BASE_URL=… ARMARIUM_PI_MODEL=…` and it also pushes the guest's router exception and runs one real `pi` translator turn inside the box). `make sync`, `make update` and `make doctor` still stop and point at the runbook: they touch the server, which has not been done yet.

`make test-live` is deliberately outside every gate, because it spends real money and asks real sites for
real pages. It is also the only place the whole road is proven as one thing — the app, the guest's proxy
and firewall, `pi` in the box, the model, the site's own politeness — so it is run before anything about
the guest or the scrape contract is called finished. `test/live/` holds three of them: one chapter through
the router, the full translate → review → fix → final → librarian loop through a booted guest, and one
bounded visit to a paginated site followed by the hour ledger refusing another. Each one skips, with the
reason, when its dependency is not in front of it; none of them fail because the internet had a bad day.

## Running the app

```
ARMARIUM_DB=... ARMARIUM_STORE=... python -m app.main --role all   # roles: all|ui|submit|worker
```

Running the default role serves the SPA at http://127.0.0.1:8790/ and the submit API at http://127.0.0.1:8791 (machine token in both directions).

The app runs both listeners in the same event loop so a listener failing to bind will not limp on.

Without setting ARMARIUM_EDGE_KEY, it will refuse to listen on anything but loopback. Behind Traefik the app re-checks the key injected by the middleware on every route including SSE streams.

The only route that does not do this is /healthz.

## Files

- `app/` — FastAPI app: `db.py` schema and settings, `store.py` content-addressed blob store, `repo.py` queries, `jobs.py` queue over the same SQLite file, `fetch.py`, `pacing.py`, `ingest.py`, `llm.py` provider and preflight, `vm_client.py`, `worker.py`, `doctor.py`, `main.py` (roles all|ui|submit|worker), `api/` guards + UI API + submit listener, `translate_contract.py` the agent job/result contract, `agent_config.py` role briefs and tool allowlists, `agent_loop.py` job assembly, `agent_dispatch.py` dispatch, `agent_result.py` acceptance, `pipeline/` prompt building, translate/review/fix loop, glossary, pronouns, anomalies, `text/` encoding, normalisation, HTML extraction, bulk splitting, Chinese numerals.
- `static/` — the SPA: `index.html`, `app.js`, `style.css`. Dependency-free vanilla JS, no build step, served by the app on the same port. DESIGN.md planned React+Vite; a build step buys nothing here, so it did not happen.
- `adapters/` — three files and no site: `base.py` is the contract, `registry.py` is the run-time loader that refuses unsafe source before it executes it, `__init__.py` is the package. An adapter for a real site is built for that site at run time and stored as an object (`app/adapters_runtime.py`), never committed. What proves the contract is `adapters/examples/shape_a.py` and `shape_b.py`, two reference adapters against two generated page shapes — one site where a page is a chapter and the chapter list is a lie, one where a chapter is a page and there is no list at all.
- `app/adapter_loop.py` + `app/adapter_result.py` — the adapter pipeline: gather the evidence through the guest, build the drafter's and reviewer's job directories, run the draft over its own pages in *both* boxes, then activate, redraft or park. `app/guest_evidence.py` is the half both the app and the guest run, so a page walk and a bounded check cannot be two different implementations.
- `languages/zh/` — the four prompt contracts: translator, reviewer, fixer, synopsis. The adapter roles have briefs in `agent-config/roles/` instead, because they write code and findings rather than prose.
- `test/mocks/` — the mock site, the mock router and the mock scraper VM. `synthetic_site.py` generates the two page shapes the contract has to survive, from a seed, so the suite is byte-identical on every machine. There is no `fixtures/`: a captured page of a novel site is the novel.
- `test/` — `unit/`, `pipeline/`, `mocks/` + `mocks_test/`, `integration/`, `live/`, and `golden/` (rendered prompts checked by `unit/test_prompts.py`).
- `deploy/guest/` — the scraper VM: `build.sh`, `pins.json`, the guest's proxy/firewall/boot-report and systemd units, `domain.xml.in`, and `local-loop.sh` (the end-to-end check against a booted VM). Its README says which claim is proven how.
- `deploy/portcullis/RUNBOOK.md` — the paste-it-yourself install procedure on the server.
- `app/guest/agent.py` — the guest half of the app: dispatch listener, allowlist writer, submit client. It shares `app/scrape_contract.py` with `test/mocks/vm_stub.py`, so the VM cannot drift from the mock the app was written against.
- `Makefile`, `.env.example`, `pyproject.toml`, `ruff.toml`.

## Do not break

The scraper VM is the only place scraping happens. The app sends jobs to the VM over the private HTTP bridge and the scraper agent posts results back to the app’s unrouted submit endpoint. Traefik never points to the submit port.
The app’s SQLite file is both the database and the job queue.
Original scraped bytes are stored on the filesystem immutable and content-hashed. The “current revision” and “current translation” are just pointers so corrections don’t destroy history and renaming a glossary term re-renders existing translations instead of retranslating chapters.
Each role can run on its own model (Operations → “role models”: translator, reviewer, fixer, synopsis; blank = the configured model). Which model answers is the only thing a role override can change — prompt, budget, retries and thinking rules stay shared, and preflight refuses to start model work if a role names a model the router does not serve. A split looks like: `Qwen4-35B` drafting, `Qwen3.8-27B` reviewing.

A long chapter is translated in segments of about 1500 words (Operations → “segment words”, `translate_chunk_words`, 0 = one call): each request still contains the whole chapter and the previous ones and is asked for one delimited span, because output length, not input length, is what makes a model lose the 1:1 paragraph structure. The reviewer and the fixer still see the whole chapter, since they answer with findings and edits rather than prose.

The translation agent’s output goes to a reviewer agent (checks accuracy, completeness, gender and adds findings) then a fixer agent makes corrections directly in the text and it gets reviewed again until all findings are resolved. Each novel has a glossary, a pronoun index and a synopsis which gets loaded into context for each translation call.

## The cast lives in files

A novel's names, places and terms are markdown files, not a table: `cast/<name>.md` per entry,
plus `synopsis/NNNN.md` per chapter, `style.md` and `open-questions.md`. Under `ARMARIUM_LIBRARY`
(unset means beside `ARMARIUM_STORE`).

```markdown
---
term: 西稚
kind: person
target: Xi Zhi
gender: female
locked: [gender, target]
---

## who
Roommate of 明野; enrolled at National Defense Student College.

## note
She/her decided from ch 4 evidence, not ch 1's premise.
```

Names are not only people. `kind: person | place | org | technique | item | term | other` covers a
sect, a mountain, a sword technique and a pill, and a non-person has no gender anywhere — not in the
index line, not in a check. `literal` records what a name *means*, which is what makes a
transliteration safe to choose:

```markdown
term: 天材阁
kind: org
target: Tiancai Pavilion
literal: "Heavenly Material"
locked: [gender, target]
```

Two rules keep a book consistent, and both are code, not prompts. A name already claimed as another
entry's term or alias cannot become a second entry — 青云门 belongs in 青云宗.md as an alias, because
two files means two English names for one sect. And the reader can hover any pinned name while
reading and see the term and its literal meaning, or switch the whole chapter to literal names;
that is a view, so it never rewrites a stored translation or moves a candidate pointer.

Frontmatter is the machine's, `##` sections are the prose. A translation agent may replace `## who`,
`## voice` and `## ties` — *replace*, never append, within 80 words — and may not write a field
named in `locked:`, nor `## note`, nor the preamble, nor anything else a human added. Replacing
rather than appending is the point: a librarian that appends turns every entry into a log of
agreement and the prompt grows again, which is the curve this library exists to flatten.

```
python -m app.library.export --all      # move the glossary table into files (idempotent)
python -m app.library.export --all --import
```

What a chapter gets in its prompt is an *index* — one line per name that actually occurs in it —
instead of the whole cast, which is what makes the cost of a chapter stop growing with the size
of the book (a 400-name cast was 30.8k tokens per call). Mention count and first/last seen live in
`library_index`, not in the files, so bookkeeping never has to write through a decided field. In
the UI's **library** tab, ticking a field decides it: what you change becomes locked, and the next
chapter's agents read it and may not rewrite it. `python -m app.library.export` will not launder a
decision either — if the table disagrees with a locked field, the file wins and the conflict is
printed.

> The translation agents run inside the scraper VM, not the app container (as specs.md always
> said); the Python-only guest that exists today is the scraper's dispatcher. `pi`, its
> `agent-config/` and the guest's one router exception are built and proven to run — a real
> translator turn happens in that box, with tools, against the model router. The app now
> assembles, stores, dispatches and judges agent jobs — the job is a directory, the checks are
> bytes, and the app stays the only writer of SQLite, the object store and the library files —
> but the runner inside the guest that answers a dispatched job is written (it starts `pi` with
> the role brief as the system prompt and the role's tool allowlist, keeps the event stream
> outside the agent's work directory, reads back only the files the role writes, posts the
> answer to the app's unrouted submit listener) and proven offline against a fake `pi`; a
> dispatched job answered inside a booted VM has been done, with the real router behind it.
> A tool-using agent whose input is scraped text does not belong where the database, object
> store, edge key and panel environment live.

## Adapters are built at run time

A URL for a site nothing can read does not error: `POST /api/novels` records the novel as `drafting`, derives a site id
from the host, and queues a drafting job. The browser is not asked to wait — step one of that job is a paced walk over
somebody's web server.

1. **Evidence.** The guest fetches a handful of pages (the pasted URL, the directory it sits in, same-path links) under a
   politeness tier, and stores them once. Round two is shown the same pages: re-fetching would be a second walk over a
   site already asked, and a reviewer cannot say "the second attempt fixed it" about a different set of pages.
2. **Draft.** The drafter sees those pages as *text* plus the two shipped reference adapters and the contract, and writes
   `out/adapter.py` and `out/report.md`. It has no fetch tool and no shell: it cannot go and look at a page the pipeline
   did not bring back, which is what makes the next step meaningful.
3. **Execute.** The draft is run over the exact bytes of its own evidence — app side *and* guest side, same bounded runner,
   both verdicts kept. A module that hangs is answered "it hung". The app grading code the app generated is the app
   marking its own homework; the guest is the box with something to lose, so it checks the source again too.
4. **Review.** A second agent, with its own brief and its own tool list, reads the draft, the report, the machine's
   findings, the pages and the extracted chapters. It may add blocking findings; it cannot clear a failed run, because a
   check that failed is a fact about bytes and a reviewer is an opinion about them.
5. **End.** Clean review installs the adapter through the operator's own door, materialises it, pushes it to the guest by
   digest, and probes *the URL the operator pasted* before queueing the scrape — so "active" never means merely "passed a
   test on pages we chose". Otherwise the draft goes back for another round, until `adapter_rounds` runs out and the
   novel is parked with the findings attached.

Settings live under `provider` (Operations): `adapter_rounds` (3), `adapter_evidence_pages` (5, counting pages *kept*,
not requests), `adapter_evidence_budget_s` (900; the walk sleeps between pages, so a budget smaller than the tier's
spacing times the page count does not save time — it just delivers a shorter draft, and the report says how many pages it
saw; 0 means no wall-clock bound), and `adapter_evidence_tier` (`normal`; `safe` wants two to six minutes before its first
request, which buys the drafter one page and calls it a site, and a name that is not a tier is refused by the guest rather
than silently retuned). `python -m app.adapters_runtime install|list|quarantine` stays the human door, and it goes through
the same checks — an operator path with no checks is how the checks stop meaning anything.

## Copyright

Nothing that describes or contains a real site is committed: no captured page, no whole-novel sample, no adapter for a real domain. A capture of a novel site *is* the novel, and an adapter is a claim about somebody else’s server that goes stale on their schedule — so tests generate their pages instead (`test/mocks/synthetic_site.py`), and the suite is byte-identical on every machine rather than reading a capture that only exists on one disk.

Contract gates enforce it: a tracked site adapter (anything in `adapters/` beyond the three shipped files), a tracked `fixtures/` or `raw/`, and a site module in the guest image all fail `make check`.

The remote is a separate problem: `origin/master` is an ancestor of `master`, and that history already contains `fixtures/pilot/bulk.txt`. Fixing the working tree does not fix the commits, so a push needs the history dealt with first (AGENTS.md rule 11).
