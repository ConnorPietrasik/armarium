# agent-config — what a translation agent is told, and what it is allowed to touch

Shipped read-only into the scraper VM at `/opt/armarium/agent-config` by `build.sh`, and
covered by the image manifest's drift check like every other shipped file.

Six roles run here, one `pi` process each: `translator`, `reviewer`, `fixer` and `librarian`
per chapter, plus `adapter_drafter` and `adapter_reviewer` when a novel site needs an adapter
written for it.

`roles.json` says two things per role: the brief pi is started with, and the tool list. What a
role may write is `app/translate_contract.ROLE_OUTPUTS`, and the runner reads back only those
files — an agent that writes twenty files has written twenty files that nobody reads.

## Why the tool lists are explicit and not "everything except bash"

`pi`'s default selection is `read, bash, edit, write`. A `--tools` list of plain names
replaces that whole selection, so a role that wants `read` and says `--tools read` has no
`bash` either. A list of `-bash` would also work until the day a new tool appears in a pi
update and every role silently gains it. Explicit lists fail loudly; subtraction fails
quietly, in the direction that matters.

The text being translated is hostile input from a scraping target. The mitigations are
structural — no shell, one disposable per-job directory on tmpfs, egress confined to the
router, and library writes that only happen when the app validates a patch — not a sentence in
a brief asking the model to behave.

## Why the librarian writes into `out/library/` instead of the library

The library lives with the app, which is the only writer of it. The VM is disposable and
its one writable path is tmpfs. So the librarian produces files, the app validates each
path against the whitelist (`cast/*.md`, `synopsis/NNNN.md`, `style.md`, `open-questions.md`),
refuses traversal and symlinks, re-checks the locks and the word budgets, and applies the
patch itself. An agent that decides to rewrite `## note` or a locked `target` is refused by
code, and the refusal is recorded against that run.