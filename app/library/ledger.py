"""What a finished run leaves in the library, and what it is not allowed to leave there."""

from __future__ import annotations

from datetime import UTC, datetime

from app.db import DB
from app.library import entries, index
from app.library.entries import KINDS
from app.library.layout import Library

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

    Only a named thing becomes an entry: a line without a kind in `KINDS` is not one, however
    well-formed its spelling looks."""
    out: dict = {"created": [], "owned": [], "unparsed": []}
    chapter = "?" if chapter_number is None else str(int(chapter_number))
    for item in names:
        term = str(item.get("term") or "").strip()
        kind = str(item.get("kind") or "").strip().lower()
        target = str(item.get("target") or "").strip()
        if kind not in KINDS or not term or not target:
            out["unparsed"].append(str(item.get("detail") or term or target))
            continue
        owned = index.claims(db, novel_id, [term])
        slug = entries.slug_of(term)
        if owned.get(term) or lib.entry_path(slug).exists():
            out["owned"].append({"term": term, "kind": kind, "target": target, "slug": owned.get(term) or slug})
            continue
        entry = entries.Entry(
            term=term,
            kind=kind,
            target=target,
            body=PROPOSED.format(chapter=chapter),
        )
        try:
            path = lib.entry_path(slug)
            digest = entries.write(path, entry)
        except (entries.EntryError, OSError) as e:
            out["unparsed"].append(f"{term} → {target} ({type(e).__name__}: {e})")
            continue
        index.sync(db, novel_id, entry, digest=digest, path=lib.relative(path))
        out["created"].append({"term": term, "kind": kind, "target": target, "slug": slug})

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
            out["questions_error"] = f"{type(e).__name__}: {e}"
    return out
