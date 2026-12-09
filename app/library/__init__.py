"""The library: what a novel is, kept as markdown files a human can read and edit."""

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
    lock_fields,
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
    """`note_new_names` is public but lazy, and the reason is a capability boundary."""
    if name == "note_new_names":
        from app.library.ledger import note_new_names

        return note_new_names
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
