"""The library: what a novel is, kept as markdown files a human can read and edit.

The glossary it replaces was a SQLite table dumped whole into every prompt — 245 characters per
entry, into all ~8 calls a chapter costs, so a 400-name cast was 30.8k tokens per call and a
model staring at a wall of names. Here the *files* are the knowledge and the database keeps only
an index for "who is in this chapter", so the cost of a chapter stops growing with the cast
(`DESIGN-LIBRARY.md`).

    entries.py  one entry = one file: frontmatter for the machine, prose for the reader
    layout.py   the directory, and the rules about what may be written inside it
    index.py    who occurs in this text, in code, without asking a model
    export.py   the glossary table moving into files (and back, until it is deleted)

Three rules hold the whole thing together. A field named in `locked:` is a human's decision and no
agent write may change it — and the counters live in the index instead of the file, so bookkeeping
never has to write through one. An agent's prose goes into a section it owns (`who`, `voice`,
`ties`), replaces what is there rather than appending, and is measured against a word budget, so
an entry stays a card instead of becoming a log of agreement. And anything an agent proposes to
write goes through `Library.resolve()`, because an agent's prompt body is scraped text from a site
that does not care about correct genders.
"""

from __future__ import annotations

from app.library.entries import (
    AGENT_SLOTS,
    DEFAULT_KIND,
    DEFAULT_LOCKED,
    KINDS,
    LOCKABLE,
    SLOT_WORDS,
    Entry,
    EntryError,
    body_slots,
    keep_locked,
    lock_fields,
    merge_fields,
    name_list,
    parse,
    patch,
    read,
    render_body,
    serialize,
    set_slot,
    slug_of,
    to_text,
    unslug,
    write,
)
from app.library.index import Index, annotations, bump, claims, index_block, occurring, rebuild, rows, sync
from app.library.layout import Library, LibraryPath, for_novel, root_for

__all__ = [
    "AGENT_SLOTS",
    "DEFAULT_KIND",
    "DEFAULT_LOCKED",
    "KINDS",
    "LOCKABLE",
    "SLOT_WORDS",
    "Entry",
    "annotations",
    "body_slots",
    "claims",
    "keep_locked",
    "lock_fields",
    "render_body",
    "set_slot",
    "EntryError",
    "Index",
    "Library",
    "LibraryPath",
    "bump",
    "for_novel",
    "index_block",
    "merge_fields",
    "name_list",
    "note_new_names",
    "occurring",
    "parse",
    "patch",
    "read",
    "rebuild",
    "root_for",
    "rows",
    "serialize",
    "slug_of",
    "sync",
    "to_text",
    "unslug",
    "write",
]


def __getattr__(name: str):
    """`note_new_names` is public but lazy, and the reason is a capability boundary.

    The ledger writes through `app.db`, and the scraper guest's module list
    (`deploy/guest/build.sh` → `GUEST_MODULES`) deliberately has no `app/db.py`: a guest that can open
    the chapter table has more ways to be wrong than this one should have. A module-level import here
    made `import app.library` - which the guest legitimately needs for entries and index - reach for a
    module it cannot have, and the image build died at its own import check ten minutes later.
    """
    if name == "note_new_names":
        from app.library.ledger import note_new_names

        return note_new_names
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
