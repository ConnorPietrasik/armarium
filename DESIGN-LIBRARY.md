# Armarium — the library (cast files)

Armarium is a self-hosted scraper for Chinese web novels. It uses LLMs to
translate them. Python/FastAPI/SQLite, with a FastAPI app for scraping and
other user actions and a worker running a per-chapter translation
pipeline: a `pi` agent translates → deterministic byte checks → a second
agent reviews → a third edits → repeat until clean → `final`, then the
librarian files the names the chapter introduced.

Repo layout (the parts that touch the library):

```
app/
    main.py                      # --role ui|submit|worker
    db.py repo.py store.py       # SQLite (index + queue), object store
    env.py                       # config from .env
    fetch.py pacing.py quiet.py jobs.py
    llm.py                       # OpenAI-compatible provider client
    ingest.py vm_client.py doctor.py worker.py
    scrape_contract.py
    api/{security,submit,ui,contract,bodies,models}.py
    guest/{agent,browser,cdp}.py # runs inside the scraper VM
    text/{encoding,normalize,html_extract,split,numerals}.py
    pipeline/anomaly.py
    library/{entries,layout,index,ledger,rename,reconcile}.py
    agent_loop.py agent_dispatch.py agent_result.py translate_contract.py
    agent_config.py
    adapter_loop.py adapter_result.py adapters_runtime.py guest_evidence.py
    purge.py
adapters/{base,registry}.py      # contract + loader; no site adapter is ever committed
adapters/examples/               # three reference shapes, tested against generated pages
agent-config/roles/*.md          # the role briefs (prompt contracts)
static/                          # vanilla-JS SPA, no build step
test/{unit,integration,mocks,mocks_test,live}
    check_contract.py            # gates: role briefs, reference adapters, guest-only execution
deploy/guest/                    # the scraper VM image build
deploy/portcullis/               # Traefik/Authelia merge procedure
test/mocks/synthetic_site.py     # generated sample pages; no site capture is committed
```

## Decision: plain files on disk, not git

Library layout, one directory per novel:

```
cast/          one file per 专有名词: person, place, org, technique or item
  <slug>.md
style.md       per novel register rules and translation preferences
```

## The format of a cast entry

- Frontmatter (`key: value` lines) carries the machine fields, written
  in this order: `term`, `kind`, `target`, `literal`, `aliases`,
  `gender`, `role`, `locked`, `first_seen`, `last_seen`, `mentions`.
  Unknown keys are carried through untouched in `extra`, so a human's
  note survives a librarian pass.
- The body is prose in `##` sections: `## who` is the agents', one
  paragraph of what the chapters have proved about the name, replaced
  rather than appended to. `## note` belongs to a human, as does the
  preamble (any text before the first heading) and any heading nobody
  recognises. `set_slot(..., agent=True)` refuses everything else.
- `kind` is `person`, `place`, `org`, `technique`, or `item` — a
  专有名词, nothing else. Everything has a 通名; not everything has
  a 专名, and only the 专名 goes in. Filing a 通名 is not cosmetic:
  its `target` becomes a spelling every later chapter that writes the
  term is told to keep, and the reviewer enforces it letter by
  letter. There is no `term` catch-all: an idiom, a phrase or a 通名
  gets no entry, however often it recurs (recurring vocabulary is a
  one-line pattern in `style.md`), and a `> new:` line without a kind
  in brackets files nothing. A clan, a mountain, a sword technique, a
  particular pill and a shop are all entries exactly like a person is.
  `gender` is stored on any entry, but it is only acted on while
  `kind` is `person`: the index line renders a pronoun only for
  persons. An undecided one reads `gender unconfirmed` there, which is
  a fact about the source and not a debt: no role waits on it, and a
  human may settle it or leave it.
- `literal` is what the name means when the `target` does not say it:
  明野 → Ming Ye, literal "bright field". A translated name needs none
  (及时雨 → Timely Rain). Say what the characters mean, not the story,
  in a few words of English — never a note about the target.
- It is serialised quoted, because a value that contains a colon would
  otherwise break `key: value`, and an entry that needs none writes
  `literal: ""` — the case the example below carries.
- Example entry:

```
---
term: 天材阁
kind: org
target: Heavenly Material Pavilion
literal: ""
aliases: []
role: shop
locked: [target]
first_seen: 3
last_seen: 12
mentions: 4
---

## who
a shop the protagonist visits

## note
The target carries the whole name, so `literal` is empty: there is
nothing the translation did not say.
```

- `locked:` names FIELDS, not the file. Lockable are `target`,
  `literal`, `aliases`, `gender`, `role` and `kind`. `locked: true`
  means the default pair, `gender` and `target`. Agents cannot change a
  locked field or `locked:` itself (`entries.patch` refuses unless the
  caller is a human, i.e. the UI); only a human edits `locked:`.
- Word counts are advisory, not enforced: 80 words per section and 200
  for the entry are read by the UI to say a card is long. An agent's
  write is not capped.
- The naming *pattern* lives in `style.md`, which is seeded with it:
  persons are transliterated (明野 → Ming Ye); every other name is
  judged on its own — a 绰号 whose meaning the story leans on (剑魔 → Sword Demon,
  及时雨 → Timely Rain) included — translated when the meaning reads naturally in
  English and says something about the thing (天材阁 → Heavenly Material
  Pavilion), transliterated when it is a poetic name and a translation
  would read worse (青云宗 → Qingyun Sect, 落霞谷 → Luoxia Valley,
  玄天剑 → Xuantian Sword). A locked `target` pins the first rendering,
  and what holds one sect to one English name for the whole book is the
  reviewer. The pattern is what makes a name seen for the first time
  come out shaped like the ones already decided.
- Name uniqueness: 青云宗 and 青云门 are one sect written two ways. A
  new entry, or a new alias, whose name another entry already owns is
  refused and the error names the file to edit — the name belongs
  there as an alias (`library_index.claims`). An alias is another *writing*
  of the same name, not another way of calling it: 师弟 is what a junior
  calls him. A form of address is neither an alias nor an entry. The rule
  for those is already in `style.md` — render them naturally, no fixed
  scheme — and what is worth recording about one is the relationship, in
  `## who`. Nothing in the code asks for a name to appear, or asks it
  to appear one way: whether a name is there, and whether it is spelled
  the way the library decided, is the reviewer's (`agent-config/roles/reviewer.md`).
- `first_seen`, `last_seen` and `mentions` are carried in the file's
  frontmatter, but per-chapter mention counting (`index.bump`) updates
  `library_index` only, never the file. A rebuild (`sync`) merges the
  file's counters with the row's (`min`/`max`), so index-only counts
  survive a rebuild; the row is a cache of the files, not a second
  source of decisions.

## When the book and the library must start over

Retranslating a novel from its scraped source — the shelf's retranslate
act, `python -m app.retranslate --novel N` — is the door for a book whose
names must be decided under a policy it was not translated with. It
wipes everything the translation produced — the translations, findings,
agent runs, jobs, the stored English title/synopsis/chapter titles, and
the whole library directory, `style.md` included — and re-seeds it, so
the seed carries the current policy. Then it puts
every chapter with stored source back to `extracted` (a chapter with
no stored source goes back to `discovered`, its failure cleared) and
queues a translate job per stored chapter, and re-queues the metadata, so a 完结 novel
(which never polls again) still gets its English title back. What it does
not touch: the raw and extracted
bytes, the revisions, the chapter list, the site's adapter, the event
log. The novel starts fresh: its state, error, progress and last poll
are cleared, so the re-queued work is claimable at once and a poll is
due for chapters with no stored source yet, and any scrape or adapter
work the old queue owed is re-queued fresh, ready — a parked scrape
after a block is a fresh attempt, not a preserved failure. The act refuses while a job of the
novel is claimed or a run of it is still dispatched — to get the quiet
window, pause the novel: a held state holds its chapter work as well as
its polls, so no new run is dispatched and the in-flight ones (at most
`agent_concurrency`) drain in minutes. The act itself resets the state
and re-queues the work, so no resume is needed afterwards.

## Pinned names in the reading view

`GET /api/translations/{id}/names` returns the pinned names that occur
in that candidate's text (longest first, so a nested name still wins).

In the reading view those names are marked up. Hovering gives the
source term, the literal meaning and the role, and a tap opens the
same note under the word — a phone has no hover. The library tab has
an add-name form, so that if the system keeps mistranslating a name
it can be pinned by whoever notices it.

## Decision: pi runs (agents), driven headlessly, in the scraper VM

The app dispatches a job to the guest over the private bridge with the
same bearer token as scrape jobs. The dispatch payload carries the job
id, role, chapter/revision, the whole job directory as a file map, the
names and their decided targets, the provider settings
(without the key), the role's tool list, what it must write back
(`ROLE_OUTPUTS`), the brief's path in the guest image, the submit
address, and a timeout. The guest runs `pi` in a work directory on
tmpfs and posts back the files it wrote, pi's JSONL event log, and
token usage. The app ingests that into SQLite and the object store;
ownership does not change — the app remains the only writer (the
submit listener's `/machine/translate`, next to `/machine/scrape`).

The job directory for one chapter:

* `chapter.md`: the whole source chapter, cleaned
* `index.md`: for every name that actually occurs in this chapter, one
  line — `term → target (lit. "...")`, a pronoun for persons (a kind
  label for every other kind), role when set, first-seen/mention
  counts when `first_seen` is set, and a pointer to its cast file when
  it has a slug. A few hundred tokens, not the whole library
* `style.md`: the novel's register rules and naming pattern
* `prev-1.md`, `prev-2.md`: the previous chapters in English only —
  how a term was rendered last time, `prev-1` being the chapter
  immediately before this one. The translator is shown two, the
  reviewer and the fixer one; only chapters in
  `final`/`stalled`/`candidate` state count
* `draft.md` / `findings.md`: for reviewer, fixer, and librarian runs,
  the current draft and the open findings
* `library/cast/*.md`: only the entries whose names occur in this
  chapter — a novel with 3000 names costs the same per chapter as one
  with 30
* `brief.md`: the task note for this run (what the role is being asked,
  what the previous refusal said, …); the role's instructions
  themselves are `agent-config/roles/<role>.md`, read by the guest as
  the system prompt
* `job.json`: metadata (role, expects, provider, digest)

## Structured output by writing files

* translator: write `draft.md`, same number of paragraphs as
  `chapter.md`, same order. `> note:` / `> new:` / `> unclear:` lines
  at the end are directives, stripped before the draft is stored. A
  character meant to stay Chinese goes in guillemets with its gloss:
  `«口 → mouth»`.
* reviewer: write `findings.md` — one bullet per finding,
  `- [blocking|cosmetic] <kind> ¶<paragraph>: <detail>`. Nothing else:
  do not rewrite prose.
* fixer: edit `draft.md` in place (the `edit` tool, not `write`).
* librarian: write changed copies under `out/library/`, keeping the
  same relative paths. `style.md` is append-only. The job ships its
  cards under `library/cast/`, so a run
  that mirrors that back writes `out/library/library/cast/x.md`;
  `Library.resolve` takes the one extra `library/` off rather than
  refusing a card the agent meant to write.

## Deterministic post-checks

Two checks, run before a result's contents are read as prose.

`translate_contract.read_back` (the shape gate, on every result):

1. Files the role was not asked to write are ignored (noted, not
   refused); asked-for files must be present and non-empty.
2. The title is settled first, then the paragraph count and the length
   ratio against the source.
3. No prompt markers leaked; a decided name inside a `«… → …»` kept
   span is a refusal.

Names are not one of them. A name the draft never writes is not a
finding, and neither is one written a letter from the decided spelling:
a person is called by a dozen forms of address, and whether the pinned
spelling is used when the chapter does write the name is a judgement,
not a string match. The reviewer does that comparison, letter by letter.

`translate_contract.compare(source, draft)` — same paragraph count,
no CJK outside kept spans, length ratio not below 0.25 — runs inside
`settle_title` during `read_back`, and again on the fixer's output
(`agent_result`, keeping the untranslated residue). A draft refused
only for untranslated text goes straight to the fixer as checker
findings; a shape refusal re-dispatches the translator.

These are the teeth. The reviewer is for what a check cannot see.

## Roles and order per chapter

1. translator (may read the cast files shipped for this chapter)
2. deterministic checks; a draft refused only for untranslated text
   goes straight to the fixer as checker findings, a shape refusal
   re-dispatches the translator
3. reviewer writes `findings.md`
4. fixer edits `draft.md`, sees `findings.md`
5. re-review, up to the novel's `fix_rounds` (default 4)
6. librarian once per chapter, only when the chapter is `final`
   (updates the library: merges new names/aliases/terms, settles a
   gender the chapter decides, deduplicates; a field in `locked:` is
   left alone, and the refusal is kept on the run)

Independently, the translator's `> new:` lines are turned into unlocked
cast entries by `library/ledger.py` as soon as the draft is accepted —
so a name decided in chapter 5 is already on the shelf for chapter 6,
before the librarian has seen either. A line that names no 专有名词
files nothing and is recorded on the run instead.
