# agent-config — what a translation agent is told, and what it is allowed to touch

Shipped read-only into the scraper VM at `/opt/armarium/agent-config` by `build.sh`, and
covered by the image manifest's drift check like every other shipped file.

Four roles run here, one `pi` process each, per chapter:

| role | gets | writes | tools |
| --- | --- | --- | --- |
| translator | the chapter, previous chapters, the index of names that occur, the entries it looks up | `draft.md` | `read,grep,find,ls` |
| reviewer | the draft plus everything the translator had | `findings.md` | `read,grep,find,ls` |
| fixer | the draft and the findings | `draft.md`, in place | `read,grep,find,ls,edit` |
| librarian | the accepted chapter and the entries it read | `out/library/**` only | `read,grep,find,ls,write` |

`roles.json` is the machine-readable version of that table — the runner reads it, and
`test/check_contract.py` fails the build if any role lists `bash` or writes somewhere the
app will not accept.

## Why the tool lists are explicit and not "everything except bash"

`pi`'s default selection is `read, bash, edit, write`. A `--tools` list of plain names
replaces that whole selection, so a role that wants `read` and says `--tools read` has no
`bash` either. A list of `-bash` would also work until the day a new tool appears in a pi
update and every role silently gains it. Explicit lists fail loudly; subtraction fails
quietly, in the direction that matters.

The text being translated is hostile input from a scraping target. The mitigations are
structural — no shell, one disposable per-job directory, egress confined to the router, and library writes
that only happen when the app validates a patch — not a sentence in a brief asking the
model to behave.

## Why the librarian writes into `out/library/` instead of the library

The library lives with the app, which is the only writer of it. The VM is disposable and
its one writable path is tmpfs. So the librarian produces files, the app validates each
path against the whitelist (`cast/*.md`, `synopsis/NNNN.md`, `style.md`, `open-questions.md`),
refuses traversal and symlinks, re-checks the locks and the word budgets, and applies the
patch itself. An agent that decides to rewrite `## note` or a locked `target` is refused by
code, and the refusal is recorded against that run.

## Status

These briefs ship in the image now; the runner that starts `pi` with them arrives with the
translate dispatch contract (step 2 of `DESIGN-LIBRARY.md`), and the roles only move onto
them when `provider.runtime` is set to `pi`. Until then the chat pipeline in
`languages/zh/*.md` is what actually translates.

## The translator can write, and that is not a hole

`draft.md`, `findings.md`, the fixer's edits: a role that produces a file needs `write`. The
first shipped translator tool list was `read,grep,find,ls` — read-only, in the reasonable sense —
and the first real run inside the guest spent eleven turns discovering that it could not create
the file its brief ordered it to write, reported that it "shouldn't pretend to have written" it,
and produced nothing. That was the correct conclusion from that tool list.

What makes writing here safe is not the absence of `write`:

- **no shell.** `bash` is never in a tool list, and `--tools` replaces pi's default selection
  rather than subtracting from it, so a future pi release cannot smuggle one in.
- **one directory per job, on tmpfs.** Everything the agent can touch is a copy, and it is gone
  when the run ends. There is nothing in there worth protecting, including the library copies.
- **the runner reads back only the filenames in `writes`.** An agent that writes twenty files has
  written twenty files that nobody reads.
- **the real library is not in this box.** The librarian proposes; the app validates the patch
  against path whitelist, field locks, section budgets and name uniqueness, and applies it. The
  app is the only writer of SQLite, the object store, and the library.

