"""What a finished run leaves in the library, and what it is not allowed to leave there.

The roles talk about names in two places: a decided one, which arrives as `index.md` and is law, and
a new one, which arrives as a `> new:` line at the bottom of a draft. The second is the part that has
to be handled carefully, because a name is the one thing a book cannot have twice: 青云门 recorded
beside 青云宗 is two files, two mention counts and — the failure this whole subsystem was built to
kill — two different English names for one sect in the reader's text.

So this module's whole authority is *creates*: an entry that does not exist yet, in the shape the
role was told to write, unlocked so that the next chapter can correct it. Nothing here edits a file
that already exists. Adding an alias to a living entry, changing a spelling a person chose, or
lifting a lock is the librarian's job and the authenticated UI's, and the difference is not
ceremony — an agent's idea about a name becomes the authority on that name the moment it is allowed
to rewrite the file that already has one.

What is not a name at all is not thrown away either: a `> new:` line that will not say a term and a
spelling goes to `open-questions.md`, which is where a question is supposed to pile up.
"""

from __future__ import annotations

from datetime import UTC, datetime

from app.db import DB
from app.library import entries, index
from app.library.layout import Library

#: The role's own words, kept in the entry it created, so a reader of the file can tell a decision
#: from a proposal and the next chapter knows it is allowed to disagree.
PROPOSED = "## who\n\nFirst named in chapter {chapter}; spelling proposed by the translator, unreviewed.\n"


def stamp() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")


def note_new_names(
    db: DB,
    novel_id: int,
    lib: Library,
    names: list[dict],
    *,
    chapter_number: int | None = None,
    unparsed: list[str] | None = None,
) -> dict:
    """Turn a role's `> new:` lines into unlocked entries, and the rest into an open question.

    Returns what was `created`, what another entry already `owns` (skipped, never merged into), and
    what `unparsed` lines were written to `open-questions.md`. Idempotent: the same line in the next
    chapter's draft creates nothing a second time.
    """
    out: dict = {"created": [], "owned": [], "unparsed": []}
    chapter = "?" if chapter_number is None else str(int(chapter_number))
    for item in names:
        term = str(item.get("term") or "").strip()
        target = str(item.get("target") or "").strip()
        if not term or not target:
            out["unparsed"].append(str(item.get("detail") or term or target))
            continue
        owned = index.claims(db, novel_id, [term])
        slug = entries.slug_of(term)
        if owned.get(term) or lib.entry_path(slug).exists():
            # A name somebody already owns. Making it a second file is the worst failure available
            # here, and adding it as an alias to the entry that has it is an edit to a file that
            # exists — the librarian's authority, not this one's. Say so, and move on.
            out["owned"].append({"term": term, "target": target, "slug": owned.get(term) or slug})
            continue
        entry = entries.Entry(
            term=term,
            target=target,
            body=PROPOSED.format(chapter=chapter),
        )
        try:
            path = lib.entry_path(slug)
            digest = entries.write(path, entry)
        except (entries.EntryError, OSError) as e:
            # A file that could not be written is not a name to forget: it goes down with the reason.
            out["unparsed"].append(f"{term} → {target} ({type(e).__name__}: {e})")
            continue
        index.sync(db, novel_id, entry, digest=digest, path=lib.relative(path))
        out["created"].append({"term": term, "target": target, "slug": slug})

    if unparsed:
        out["unparsed"].extend(str(u) for u in unparsed)
    if out["unparsed"]:
        try:
            lib.ensure()
            with lib.questions_path.open("a", encoding="utf-8") as handle:
                handle.write(f"\n## {stamp()} — chapter {chapter}, from a role's `> new:` line\n")
                for line in out["unparsed"]:
                    handle.write(f"- {line}\n")
        except OSError as e:
            # An unwritable ledger does not invalidate the chapter, and it is not something to lose:
            # the caller reports it, because "the librarian's pile did not get these lines" is a fact
            # the operator needs and no log outside this function will ever show it.
            out["questions_error"] = f"{type(e).__name__}: {e}"
    return out
