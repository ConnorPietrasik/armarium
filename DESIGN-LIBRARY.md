Armarium is a self-hosted scraper for Chinese web novels. It uses LLMs to translate them. Python/FastAPI/SQLite, with a FastAPI app for scraping and other user actions and a worker running a per-chapter translation pipeline (a `pi` agent translates → deterministic byte checks → a second agent reviews → a third edits → repeat until clean → `final`, then the librarian files the names the chapter introduced).

Some things to know:

* the raw scraped chapter bytes are kept immutable with any translations in the object store using content addressing
* when a translation is corrected we don’t delete/modify anything: we move a pointer (`chapters.current_translation`)
* today all answers from models are parsed with `app.pipeline.parse._ask_json`. It has code to fix broken JSON. The redesign deletes this requirement as agents write to files instead of returning JSON
* tests are written so that no network access or models or scraper VMs are needed

Repo layout:

```
app/
    main.py
    db.py repo.py store.py
    env.py
    fetch.py pacing.py jobs.py
    llm.py
    ingest.py vm_client.py doctor.py worker.py
    scrape_contract.py
    api/{security,submit,ui}.py
    guest/agent.py
    text/{encoding,normalize,html_extract,split,numerals}.py
    pipeline/anomaly.py           # the only thing left in app/pipeline: the scans that need no model
    library/{entries,layout,index,ledger,rename,migrate,reconcile}.py
    agent_loop.py agent_result.py adapter_loop.py adapter_result.py llm.py translate_contract.py
adapters/{base,registry}.py        # no site adapter is ever committed; agent-config/roles/*.md are the briefs
static/                    # dependency-free vanilla SPA, no build step
test/{unit,pipeline,integration,mocks,mocks_test,live}
    check_contract.py lint_python.py
deploy/guest/               # the scraper VM image build
test/mocks/synthetic_site.py # the sample pages are generated; no site capture is committed
```

Why this design and why now

The current state of glossaries in prompts

Each glossary entry in prompts is 245 characters (77 tokens)

This is the state the library replaced, stated in the past tense on purpose: the whole glossary was injected into each and every translation call, and into each and every review and fix call. Measured on the pilot fixture chapter, that was 8 calls per chapter (2 translate segments plus about 6 review/fix calls at a 1500-word segment size)

That was 4.6k wasted tokens per call with 60 entries, 11.5k with 150 and 30.8k with 400.

Meaning a chapter is 246k tokens with 400 entries. A novel with 2000 chapters is 492M tokens.

Money is the smaller issue. Anytime a model is staring at 30k tokens of JSON glossary it will inevitably fixate on it. Occasionally anchors to wrong name/term. Real failure example on pilot fixture chapter:

* Reviewer: `[blocking] (wrong_gender, para 69) National Defense Student college: pronouns he×3, it×1` `[blocking] (wrong_gender, para 70) National Defense Student college: pronouns he×1, it×1`
* Fixer: `false positive from proximity-based detection`
* No edit was made. Chapter ended `stalled` (“fixer made no change; loop would not converge”) - despite reviewer verdict being clean (“Looks fine to me”). 59.5k input / 95.6k output tokens, 532 seconds for the chapter

Making reviewer able to look up an entry in the library removes this entire class of failures. (The deadlock - a code generated finding nobody could edit blocking convergence of the fix loop - is already fixed in the current chat pipeline. This redesign is about scale)

Decision: plain files on disk not git

The library changes every chapter. Version control is ceremony as the value it brings is already covered by immutable records elsewhere: raw chapter bytes, translations, findings from the reviewer, JSONL log of each of the pi agent’s runs.

The library’s durability is a concern:

1. Library is written atomically (write to temp file, rename target file)
2. Agent never overwrites a file a human has edited. In frontmatter `locked: true`. Also the hash of the file is kept in SQLite index. If mismatched the write is refused, logged and the process continues on
3. The library can always be rebuilt by replaying the librarian agent over stored chapter text

As a safety measure before overwriting a human edited file old bytes can be copied into the existing content-addressed object store (kind=`library/`)

Library layout:

```
cast/          one file per person, term, place or technique
  <slug>.md
synopsis/
  NNNN.md      one rolling synopsis per chapter
style.md       per novel register rules and translation preferences (this used to be welded into the language's translator prompt; it is a file per novel now)
open-questions.md   the ambiguity ledger a human should read
```

The format of a cast entry as built:

- Frontmatter (`key: value` lines, no YAML dependency) carries the machine fields, written in this order: `term`, `kind`, `target`, `literal`, `aliases`, `gender`, `role`, `locked`, `first_seen`, `last_seen`, `mentions`. Unknown keys are carried through untouched so a human’s note survives a librarian pass.
- The body is prose in `##` sections: `## who`, `## voice`, `## ties` belong to the agents; `## note` belongs to a human; as does the preamble (any text before the first heading) and as does any heading nobody recognises, which is what makes protecting prose require no configuration
- `kind` is `person`, `place`, `org`, `technique`, `item`, `term` or `other` (default `term`). A clan, a mountain, a sword technique, a pill and a shop are all entries exactly like a person is. The distinction is not cosmetic: a non-person has no gender anywhere - not in the index line, not in a check, not in a finding. The old table had a `gender` column that every sect row also carried, which is the same mistake in the previous design
- In the index line, the pronoun is only rendered for entries of `kind: person`, all others get their kind (“organisation”, “technique”, “item”), and `term`, the neutral default gets nothing at all. “Gender unconfirmed” on 青云宗 is noise that also tells the model that the gender of a building is an open question
- `literal` records what the name actually means - 天材阁 is pinned as “Tiancai Pavilion” and literally “Heavenly Material”. Translating a name outright is often a better choice (“Heavenly Treasure Pavilion” reads better than a transliteration). So the choice is up to the operator, per name, and `literal` is what makes the cost of that choice visible instead of lost. It is serialised quoted because a value that contains a colon would otherwise break `key: value`
- Example entry:

```
---
term: 天材阁
kind: org
target: Tiancai Pavilion
aliases: []
literal: "Heavenly Material"
role: shop
locked: [gender, target]
---

## who
a shop the protagonist visits

## note
The operator chose the literal form over the transliteration Tiancai Pavilion
```

- `locked:` names FIELDS, not the file. Lockable are `target`, `literal`, `aliases`, `gender`, `role` and `kind`. `locked: true` is the default pair of `gender` and `target`. A name nothing can lock is refused rather than becoming a lock that silently does nothing. There is no unlock instruction: you pass the fields that stay decided, or an empty list
- Why a list and not a boolean? Freezing a whole file over one settled pronoun is friction with no point behind it. An agent can still add an alias or rewrite `## who` on an entry whose gender is decided
- Agents edit prose by REPLACING a section, within a budget of 80 words per section and 200 words for the entry. They never append. The reason, stated plainly: append-only turns an entry into a log of agreement (“confirmed she/her again, ch 118”). That is a prompt that grows forever. The exact cost curve this library was built to flatten. And it makes the file a log after this document has already argued that the library is a current view whose history lives elsewhere (immutable translation candidates, stored JSONL). A human’s longer note outranks the budget
- Prose that a human wrote and an agent merges into is added section by section and only when that section does not already say it. Section by section matters: a whole-body substring test breaks the moment a human edits one section, and pastes a second `## who` heading into the middle of the first
- The naming *pattern* lives in `style.md`, which is seeded with it: the proper element transliterated, the generic translated (青云宗 → Qingyun Sect, 落霞谷 → Luoxia Valley), never the proper element translated: one sect gets one English name for the whole book. Techniques and pills: translated when they are a phrase, transliterated when they are a title, one way per novel. A locked `target` pins one instance; the pattern is what makes a name seen for the first time come out shaped like the ones already decided
- Name uniqueness: 青云宗 and 青云门 are one sect written two ways. A new entry, or a new alias, whose name another entry already owns is refused and the error names the file to edit - the name belongs there as an alias. Two files would mean two mention counts and, in the book itself, two English names for one thing, which is precisely the complaint that motivated this subsystem. Export enforces it too: a table row whose name is claimed is reported as a conflict and not created. The old table’s rows get `kind: person` when they carry a gender, since only a person has one
- Mention counts and first/last seen are stored in `library_index` and not in the file. So bookkeeping never has to write through a field a human decided

The reader’s other form of a name

`GET /api/translations/{id}/names` returns the pinned names that occur in that candidate’s text (longest first so a nested name still wins).

In the reading view those names are marked up. Hovering gives the source term, the literal meaning and the role. There’s a checkbox to switch the whole chapter to the literal form (where it exists).

It is a view. It does not rewrite the stored translation or move any candidate pointer: a reader’s preference is not a correction (same rule as moving `current_translation`).

The library tab also gained an add-name form, so that if the system keeps mistranslating a name it can be pinned by whoever notices it.

Decision: pi runs (agents), driven headlessly

Verified to work on this machine (pi 1.8.0, node v22.23.5) against the configured router. Including real tool calls (grep, ls, read) in the event stream. One provider configured in `models.json`:

```
{"providers":{"tp2":{"baseUrl":"https://tp2.pietrasik.top/v1","api":"openai-completions","apiKey":"$ARMARIUM_LLM_API_KEY","models":[{"id":"Qwen4-35B"},{"id":"Qwen3.8-27B"}]}}}
```

How to invoke pi (working directory is set to a per run work dir, see below):

```
pi \
  --agent-dir <dir with pi’s config and agent prompts> \
  --model tp2/<model> \
  --no-session \
  --no-extensions --no-skills --no-context-files \
  --tools read,grep,find,ls \
  --mode json "<brief>"
```

Flags passed:

* `--model` and the model's own numbers are resolved per role from `provider.roles` (`translator`, `reviewer`, `fixer`, `librarian`, `adapter_drafter`, `adapter_reviewer` — each may differ only in `model`, `base_url`, `thinking`, `max_output_tokens`) and travel on the dispatch, because pi's own defaults (128 000 window, 16 384 output) cut a real draft off inside its own reasoning. What the image owns is each role's `--tools` list and its extra flags (`agent-config/roles.json`), so changing those means a rebuild.
* `--tools read,grep,find` comma separated allowlist
* `--append-system-prompt` with the role instructions
* `--agent-dir`
* `--no-session`
* `--mode json`: emits JSONL messages on stdout

**Where the agents run: the scraper VM**

A tool-using agent’s input is hostile text. So it does not run in the app’s own process space. The app’s box holds the database, object store, edge key, machine submit token and the panel environment. The scraper VM already ingests hostile pages. It has no path to any of the above — which is why the guest agent hands `pi` an allowlist of environment names rather than its own environment (`app/guest/agent.PI_ENV_NAMES`): the box’s env carries the machine submit token, and a `read` tool plus `/proc/self/environ` is the whole distance. Egress is confined by its own proxy, nftables and domain allowlist. The app itself does not need node at all.

The app dispatches a translate job to the guest over the private edge bridge with the same bearer token as scrape jobs. The payload carries all the input to the run: the chapter text, the previous two chapters, index.md, the role brief, the relevant subset of the library as files, the role’s model/thinking. The guest runs pi in a work directory on tmpfs. And posts back draft.md / findings.md / the edits, the librarian’s file changes, token usage, the JSONL event log and the list of files it read. The app ingests that into SQLite and the object store; ownership does not change, the app remains the only writer (submit listener on the internal port gains a translation endpoint next to `/machine/scrape`).

**Why the library does not live on the VM**

It is human editable and has to survive image rebuilds, but the VM’s only writable path is tmpfs by design (nothing on that box is worth a disk). The library travels with the job and the librarian returns file changes that the app applies. Rejected alternative: a persistent library disk attached to the VM. It makes the scraper VM undeletable. That is the one property that justifies its existence.

**Guest changes**

* Add `nodejs` and `npm` to the package set and install `@earendil-works/pi-coding-agent` 1.8.0 at image build (the bin is `pi`, node_modules is about 168 MB). The pins note with “no browser, no node, no playwright” has to be rewritten.
* raise `ram_mb` from 2048 to 4096 (three concurrent pi sessions do not fit comfortably in 2 GB)
* `ProtectSystem=strict`, the per job work dir on tmpfs as above
* The build gate refuses to ship an image where `pi --version` fails, like it already does when the guest agent cannot be imported.

**Firewall and secrets**

The VM is supposed to have had this route from the start - DESIGN.md says it "can reach the model API on the router at all times", the RUNBOOK asks the image to bake in "one documented router exception", and `/guest/healthz` was specified to report a `router_exception` field. It reports nothing of the sort because the exception was never built, which is why doctor reports `vm_firewall_egress router exception none`. The agent needs a permanent exception: port 443 from the agent uid to the configured router host only. The worker pushes it from `provider.base_url`, just like it pushes the scrape allowlist. The API key therefore moves into the VM’s environment. Accepted because that box can only reach the router, the allowlisted novel domains (via its proxy) and the app’s submit listener.

**Threat model**

Prompt injection from the text being translated is now a first-class concern. The mitigations are structural not prompt level: no `bash` in any role’s tool list; read-only copies of the library for translator and reviewer; egress confined to router plus allowlist plus the app listener; and library writes that never happen inside the VM at all: the librarian returns a patch that the app validates against a path whitelist (`cast/*.md`, `synopsis/NNNN.md`, `open-questions.md`, `style.md`), and rejects the patch if it touches a field named in `locked:`, a section the role does not own or the `locked:` line itself. Locks exist because in the first live chapter the thorough model raised "mislabeled pronoun" findings about a character whose gender the design had already settled (chapter 1 genuinely misleads and it reasoned correctly from it). The file is the place a decision can be written where a wrong reader cannot undo it.

Per run work dir

New dir for each agent run:

* `chapter.md`: the whole source chapter cleaned
* `prev-1.md`: the previous chapter (whole)
* `prev-2.md`: the chapter before that (whole)
* `index.md`: for every name that actually occurs in this chapter (the names are known from the SQLite table above) one line per name: term, target, gender, one line role. A few hundred tokens, not the whole library
* `brief.md`: the role instructions, where the files are and what to write

Agent then reads `cast/*.md`, `synopsis/*.md` as needed using grep and read. If a novel has 3000 names it’s the same cost per chapter as with 30 names.

The per-language role instructions became `agent-config/roles/*.md` — one brief per role, shipped read-only into the guest image, and the gate (`check_role_briefs`) refuses to ship a role that has no brief.

Structured output by writing files

Nothing will ask a model to produce JSON any more.

* translator: write `draft.md`, same number of paragraphs as `chapter.md`, same order. One blank line between paragraphs. No comments. Annotations as `[[...]]` footnotes at the end
* reviewer: write `findings.md`, markdown list `- [blocking] (wrong_gender, para 12) note...`
* fixer: edit `draft.md` in place (has permission for `edit` but not to rewrite the whole file)
* librarian: propose new `cast/*.md` cards and lines for `open-questions.md`; it creates, it never edits a card that already exists, and `synopsis/NNNN.md` is written by the human

The JSON repair apparatus is deleted (`app/pipeline/parse.py`, `_ask_json`, fenced-JSON parsing): roles answer with files, and the deterministic checks are `read_back()` plus the checker in `app/translate_contract.py`.

Deterministic post-checks already done in Python code are the teeth:

1. `draft.md` has same number of paragraphs as `chapter.md` in the same order
2. Any name the agent read must appear in the draft with the spelling of `target` (greppable)
3. No untranslated CJK remains
4. No markers leaked

Provenance

Capture stdout from JSON mode as an object store object (kind=`agent_log/`, keeping `--no-session`). Also record in DB the files each run touched (parseable out of `toolCall` messages) in a new column (`translations.library_read`) and the version of the library it used (`library_version`). Re-rendering a chapter after a rename still just moves a pointer.

Roles and order per chapter

1. translator (may read library files)
2. deterministic checks
3. reviewer (may read library files) writes `findings.md`
4. fixer edits `draft.md`, sees `findings.md`
5. re-review, up to existing maximum (`fix_rounds`)
6. librarian once per chapter (updates library: merges new names/aliases/terms, deduplicates, marks conflicts for human)

Translator and reviewer have a bounded budget of tool calls (6 reads) and are always given a small set of likely to be relevant files fetched for them in advance so they don’t need to do any.

Cost and latency

A real agent run is more expensive than a single chat call and slower per chapter. And the files it reads are non-deterministic. This is accepted because the alternative is a cost per call that grows with the size of the cast in the book.

What is built

Step 1 of the migration is landed:

*   the library code lives in `app/library/`: `entries.py` (one entry is one file. Frontmatter with `term`, `target`, `aliases`, `gender`, `role`, `locked`, `first_seen`, `last_seen`, `mentions`. Prose below split into `##` sections) and `layout.py` (per novel directory, seeded with `style.md` and `open-questions.md` and `resolve()`), `index.py` for the name index and, on the operator's side, `migrate.py` (the one-way bridge off the retired glossary table: report, `--import` the missing cards, `--retire` the tables once every name they hold is owned by a file) and `reconcile.py` (`--all` / `--novel N`, rebuild `library_index` from the files and report `entries`, `broken`, `stale_removed`). There is no `export.py` and no `--import` direction any more: a command that writes files from a table and a command that writes the table from files cannot both exist without somebody guessing which one is the truth tonight.
*   `library_index` in SQLite: `(novel_id, term, target, aliases_json, slug, gender, role, locked, first_seen, last_seen, mentions, sha256, path, updated_at)`. `locked` is 0 or 1 (mirrored: is anything decided - the fields themselves live in the file). Primary key is `(novel_id, term)`. Can be rebuilt from files (`rebuild()` removes rows that don’t have a file). `novels.library_path` holds the directory so renaming a novel can’t orphan its library
*   what a chapter gets is `index_block()`: a one line entry per name that occurs in the source text (`- 西稚 → Xi Zhi · she · classmate (since ch 3, 40 mentions) — read cast/西稚.md before you write about them`). Plus a line about how many more there are and search for them not guess at them. Matching is substring for CJK (Chinese has no word boundaries), and whole word for latin names (“Al” is not sighted in “Alice”)
*   locks and races: `entries.patch()` refuses to change a field named in `locked:` unless the caller passes `force=True` (only the authenticated UI route and the operator CLI pass it). Also refuses any non-human caller trying to change `locked:` itself. A merge only ever adds what is missing (aliases union, an empty proposal never blanks a spelling, prose is added only where the section does not already say it), and a proposed change to a locked field comes back to the agent as a named refusal, so a lock cannot be laundered by a confident role. `rename.py` is the one operation allowed to move a decided spelling, because it is the one that also reaches into stored chapters (rule 39 in AGENTS.md)
*   UI gained `GET` `POST` `/api/novels/{id}/library` `GET` `PUT` `/api/novels/{id}/library/{slug}` (which reports the entry split into `sections`, its `lockable` fields and its word count) `PUT` `/api/novels/{id}/library/text` for `style.md` and `open-questions.md` only, `POST` `/api/novels/{id}/library/rebuild` (the cache, from the files) and `POST` `/api/novels/{id}/library/rename` (the only door through which a spelling the book already uses can move — the card route refuses a changed `target` with 409 once the novel has stored text), and the SPA has a library tab where ticking a field decides it. What a human *changes* becomes decided and nothing else does
*   a rename reports `re_rendered` `requeued` `unchanged` `spellings` and `annotations_dropped`: the forms it rewrote, the chapters sent back through the loop instead of being rewritten, and the reader annotations that could not follow. An annotation left pointing at the wrong word is worse than a missing one, and a silent drop is the same failure as a silently ignored file.
*   counters live in `library_index` not in the file, so bookkeeping never has to write through a decided field
*   `Library.resolve()` is the whitelist that agents’ proposed paths are checked against (`cast/*.md` `synopsis/NNNN.md` `style.md` `open-questions.md`): absolute paths, traversal, anything resolving outside the novel’s directory and symlinks pointing out are refused
*   proof: 533 offline tests pass (316 in `make test` and 217 in `make integration`) including that a replaced section does not stack, that an agent cannot write `## note`, the preamble or an unrecognised heading, that an agent’s write is refused for exceeding the section budget, that a lock cannot be laundered through the table, that a merge does not drop a section a human added beside the one being merged, that a sect is never introduced as a person without a gender, that a claimed name cannot become a second entry and cannot be stolen as another entry’s alias, that a name’s literal meaning survives the round trip through the file, that the reader’s name annotations come back longest-first and that the table round-trips through files
*   nothing runs the librarian yet, so the per-chapter library write count (the number that will show whether the librarian is chatty or usually silent) is still a step 4 item for the operations view. What does run, since 2026-12-07: translator, reviewer and fixer as `pi` runs in the guest, and a `> new:` line in a draft becoming an unlocked cast entry through `app/library/ledger.py` — creates only, never an edit to a file that exists, which is still the librarian's authority

Migration

Each step keeps the app working and testable:

1. (built) Library file layout; the glossary table is gone and `python -m app.library.migrate` is the one-way bridge that used to move its rows into `cast/*.md` (report → `--import` → `--retire`)
2. (built, 2026-12-07) The translate contract is `app/translate_contract.py`, and it is the shared half of the wire the way `scrape_contract` is for scraping: the job directory (`chapter.md`, `prev-1.md`, `prev-2.md`, `index.md` for the names that occur, `style.md`, only the `library/cast/*.md` the chapter names, `brief.md` as the task card and `job.json` as the machine record), plus `read_back()` and the deterministic checks — a leaked segment fence, CJK left in the draft, a paragraph that vanished, a draft a tenth of the size, a name whose decided spelling does not appear, a file nobody asked for. These split into two verdicts, because a real chapter made the difference unavoidable: a paragraph that vanished or a draft a tenth of the size is *not a translation* and is refused, while CJK left beside a correctly spelled name or a decided name written another way is a translation with one edit to make — it is stored as a candidate, carries a blocking finding, and the **fixer** is queued. A clean review does not finalise over an open finding of that kind, and only the checker closes it, by comparing the edited text again. There is no runtime setting: `runtime`, `RUNTIMES` and `uses_agents()` are deleted and every chapter role is a `pi` run, because a fallback path nobody reads is a second pipeline that rots (AGENTS rule 19). The guest endpoint that runs `pi` on a job (`/guest/translate`, tmpfs work directory, `--tools` from `agent-config/roles.json`, pi's own JSONL kept), the submit endpoint that carries the result back (`/machine/translate` on the internal port) and the worker's dispatch are all landed, and the whole loop has been run through a real guest against a real router with a chapter ending `final` (`test/live/test_agent_loop_live.py`).
3. (built for translator/reviewer/fixer and the librarian, 2026-12-07) A draft is stored as a candidate, a review is findings plus the verdict that decides `final`/`stalled`, a fix round is a new candidate and a re-review, and a chapter that reaches `final` queues the librarian once (`library` is a job type the shipped worker claims, unconditionally — there is no other path that could file a name). The librarian returns whole cards under `out/library/` and the app applies them: path whitelist, `entries.patch()` never called with `force`, the digest the role was actually shown, aliases added rather than replaced, `style.md` and `open-questions.md` append-only because closing a question and rewriting house style are human acts. What it is refused comes back as a refusal with a reason, not a silent no-op. A name a drafting role invents becomes an unlocked entry through `app/library/ledger.py` (creates only, never edits a living entry); `synopsis/NNNN.md` is still written by hand. All of it, the filing included, runs end to end in `test/live/test_agent_loop_live.py` against a real router with a real guest, which is the only kind of proof that a patch gate is not just a function nobody called.
4. (built, 2026-12-08) The librarian replaces the glossary merge and the pronoun checker. The checker's own lesson is kept as a rule rather than as code: a code-detected finding may only block the loop if some role can edit it.
5. (done, 2026-12-08) `app/pipeline/{loop,prompts,glossary,pronouns,fixer,parse}.py`, `app/text/chunks.py`, `languages/`, `test/golden/`, the `glossary`/`pronoun_evidence`/`synopses` tables, `translations.glossary_version`, the glossary UI tab and the `runtime` setting are deleted, and `check_no_chat_path` fails the build if the shape comes back. What remains in `app/pipeline/` is `anomaly.py`: deterministic scans that need no model.

Offline tests still pass: `test/mocks/` gains a fake `pi` that emits canned JSONL events and writes the expected files, the mock VM gains the translation endpoint, the shared contract lives in one module, like `scrape_contract` does for scraping.

Questions

* How does the operator edit a card? Both: the library tab, and the file, because the file is the truth and `reconcile` re-caches it. What the tab refuses is the one edit with consequences — a spelling the stored book already uses (rule 39).
* How many concurrent agent runs should one VM take before the worker stops claiming translate jobs? Answered 2026-12-07: one, and the number is `provider.agent_concurrency` (the guest's own `ARMARIUM_GUEST_CONCURRENCY` has to say the same). It stays at 1 while 35B and 27B are two models that cannot be loaded in one GPU slot at once, and the worker's gate is `repo.runs_in_flight`.
* Keep the chat pipeline as fallback or delete when agents work? Decided 2026-12-07 to keep it frozen; decided again 2026-12-08 to delete it. The arguments that flipped it: a path nothing tests end to end is not an escape hatch, it is a second pipeline that rots, and while both existed every fix had to be made twice or it was quietly missing in the one nobody was running; `synopsis` turned out not to need a role at all (previous chapters travel to the translator whole, and a per-chapter digest nobody reads is not a feature); and while both paths existed, every fix had to be made twice or quietly made once and discovered missing in the other. The guest being down is a parked job with a visible reason, which is the honest answer, not a silent downgrade to a different implementation of the same job.
