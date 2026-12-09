Armarium is a self-hosted scraper for Chinese web novels. It uses LLMs to translate them. Python/FastAPI/SQLite, with a FastAPI app for scraping and other user actions and a worker running a per-chapter translation pipeline (a `pi` agent translates → deterministic byte checks → a second agent reviews → a third edits → repeat until clean → `final`, then the librarian files the names the chapter introduced).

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
    pipeline/anomaly.py
    library/{entries,layout,index,ledger,rename,migrate,reconcile}.py
    agent_loop.py agent_result.py adapter_loop.py adapter_result.py llm.py translate_contract.py
adapters/{base,registry}.py        # no site adapter is ever committed; agent-config/roles/*.md are the briefs
static/
test/{unit,pipeline,integration,mocks,mocks_test,live}
    check_contract.py lint_python.py
deploy/guest/               # the scraper VM image build
test/mocks/synthetic_site.py # the sample pages are generated; no site capture is committed
```

Decision: plain files on disk not git

Library layout:

```
cast/          one file per person, term, place or technique
  <slug>.md
synopsis/
  NNNN.md      one rolling synopsis per chapter
style.md       per novel register rules and translation preferences
open-questions.md   the ambiguity ledger a human should read
```

The format of a cast entry as built:

- Frontmatter (`key: value` lines) carries the machine fields, written in this order: `term`, `kind`, `target`, `literal`, `aliases`, `gender`, `role`, `locked`, `first_seen`, `last_seen`, `mentions`. Unknown keys are carried through untouched so a human’s note survives a librarian pass.
- The body is prose in `##` sections: `## who`, `## voice`, `## ties` belong to the agents; `## note` belongs to a human; as does the preamble (any text before the first heading) and as does any heading nobody recognises
- `kind` is `person`, `place`, `org`, `technique`, `item`, `term` or `other` (default `term`). A clan, a mountain, a sword technique, a pill and a shop are all entries exactly like a person is. The distinction is not cosmetic: a non-person has no gender anywhere - not in the index line, not in a check, not in a finding.
- In the index line, the pronoun is only rendered for entries of `kind: person`.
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

- `locked:` names FIELDS, not the file. Lockable are `target`, `literal`, `aliases`, `gender`, `role` and `kind`. `locked: true` is the default pair of `gender` and `target`.
- Agents edit prose by REPLACING a section, within a budget of 80 words per section and 200 words for the entry.
- The naming *pattern* lives in `style.md`, which is seeded with it: the proper element transliterated, the generic translated (青云宗 → Qingyun Sect, 落霞谷 → Luoxia Valley), never the proper element translated: one sect gets one English name for the whole book. Techniques and pills: translated when they are a phrase, transliterated when they are a title, one way per novel. A locked `target` pins one instance; the pattern is what makes a name seen for the first time come out shaped like the ones already decided
- Name uniqueness: 青云宗 and 青云门 are one sect written two ways. A new entry, or a new alias, whose name another entry already owns is refused and the error names the file to edit - the name belongs there as an alias.
- Mention counts and first/last seen are stored in `library_index` and not in the file.

The reader’s other form of a name

`GET /api/translations/{id}/names` returns the pinned names that occur in that candidate’s text (longest first so a nested name still wins).

In the reading view those names are marked up. Hovering gives the source term, the literal meaning and the role. There’s a checkbox to switch the whole chapter to the literal form (where it exists).

The library tab also gained an add-name form, so that if the system keeps mistranslating a name it can be pinned by whoever notices it.

Decision: pi runs (agents), driven headlessly

**Where the agents run: the scraper VM**

The app dispatches a translate job to the guest over the private edge bridge with the same bearer token as scrape jobs. The payload carries all the input to the run: the chapter text, the previous two chapters, index.md, the role brief, the relevant subset of the library as files, the role’s model/thinking. The guest runs pi in a work directory on tmpfs. And posts back draft.md / findings.md / the edits, the librarian’s file changes, token usage, the JSONL event log and the list of files it read. The app ingests that into SQLite and the object store; ownership does not change, the app remains the only writer (submit listener on the internal port gains a translation endpoint next to `/machine/scrape`).

New dir for each agent run:

* `chapter.md`: the whole source chapter cleaned
* `prev-1.md`: the previous chapter (whole)
* `prev-2.md`: the chapter before that (whole)
* `index.md`: for every name that actually occurs in this chapter (the names are known from the SQLite table above) one line per name: term, target, gender, one line role. A few hundred tokens, not the whole library
* `brief.md`: the role instructions, where the files are and what to write

Agent then reads `cast/*.md`, `synopsis/*.md` as needed using grep and read. If a novel has 3000 names it’s the same cost per chapter as with 30 names.

The per-language role instructions became `agent-config/roles/*.md` — one brief per role, shipped read-only into the guest image.

Structured output by writing files

* translator: write `draft.md`, same number of paragraphs as `chapter.md`, same order. One blank line between paragraphs. No comments. Annotations as `[[...]]` footnotes at the end
* reviewer: write `findings.md`, markdown list `- [blocking] (wrong_gender, para 12) note...`
* fixer: edit `draft.md` in place (has permission for `edit` but not to rewrite the whole file)
* librarian: propose new `cast/*.md` cards and lines for `open-questions.md`

Deterministic post-checks already done in Python code are the teeth:

1. `draft.md` has same number of paragraphs as `chapter.md` in the same order
2. Any name the agent read must appear in the draft with the spelling of `target` (greppable)
3. No untranslated CJK remains
4. No markers leaked

Roles and order per chapter

1. translator (may read library files)
2. deterministic checks
3. reviewer (may read library files) writes `findings.md`
4. fixer edits `draft.md`, sees `findings.md`
5. re-review, up to existing maximum (`fix_rounds`)
6. librarian once per chapter (updates library: merges new names/aliases/terms, deduplicates, marks conflicts for human)

Translator and reviewer have a bounded budget of tool calls (6 reads) and are always given a small set of likely to be relevant files fetched for them in advance so they don’t need to do any.
