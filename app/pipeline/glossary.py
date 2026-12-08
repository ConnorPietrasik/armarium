"""Glossary: names/places/terms with gender, and the "I hate this name" path.

Locked entries are the user's decisions: agents never rewrite them (repo.upsert_glossary
skips them outright unless the caller is the user). The glossary version is stamped on
every translation, so a chapter can always be re-read with the glossary it was made under.

Renaming a term is cheap where it can be (re-render the stored target text of final
chapters) and queued where it cannot (everything else goes back through reviewer/fixer).
Nothing here ever re-scrapes, and nothing silently re-translates.
"""

from __future__ import annotations

import json
import re

from app import jobs, repo
from app.db import DB
from app.store import Store


def terms_map(db: DB, novel_id: int) -> dict[str, int]:
    """Every name and alias -> glossary id. Used by the pronoun analyzers."""
    out: dict[str, int] = {}
    for r in repo.glossary_rows(db, novel_id):
        gid = int(r["id"])
        if r["term"]:
            out[str(r["term"])] = gid
        for a in json.loads(r["aliases_json"] or "[]"):
            if a:
                out[str(a)] = gid
    return out


def targets(db: DB, novel_id: int) -> dict[str, int]:
    """English target -> glossary id (for the English-side pronoun check)."""
    return {str(r["target"]): int(r["id"]) for r in repo.glossary_rows(db, novel_id) if r["target"]}


def known_names(db: DB, novel_id: int) -> list[str]:
    return list(terms_map(db, novel_id))


GENDER_VALUES = ("male", "female", "neutral", "unknown", "evidence")


def merge_candidates(
    db: DB, novel_id: int, candidates: list[dict], chapter_number: int | None, *, source: str = "auto"
) -> dict:
    """Merge translator-proposed entries. Locked entries are never touched, and an
    existing entry's target is never overwritten by an agent — only added to."""
    added = skipped = 0
    existing = {str(r["term"]) for r in repo.glossary_rows(db, novel_id)}
    for c in candidates or []:
        term = str(c.get("term") or "").strip()
        if not term:
            continue
        if term in existing or c.get("locked"):
            skipped += 1
            continue
        repo.upsert_glossary(
            db,
            novel_id,
            term,
            target=(str(c["target"]) if c.get("target") else None),
            aliases=[str(a) for a in (c.get("aliases") or [])],
            gender=(c.get("gender") if c.get("gender") in GENDER_VALUES else "unknown"),
            role=(str(c["role"]) if c.get("role") else None),
            notes=(str(c.get("notes")) if c.get("notes") else None),
            source=source,
        )
        existing.add(term)
        added += 1
    if added:
        db.event("glossary", f"+{added} entries from chapter {chapter_number}", novel_id=novel_id)
    return {"added": added, "skipped": skipped}


def mark_gender_evidence(db: DB, novel_id: int, conflicts: list, chapter_id: int | None) -> int:
    """A gender conflict moves the entry to 'evidence' state — the question stays open,
    with the citations stored, and the reviewer keeps seeing it."""
    by_term = {str(r["term"]): int(r["id"]) for r in repo.glossary_rows(db, novel_id)}
    touched = 0
    for c in conflicts:
        gid = by_term.get(c.term)
        if gid is None:
            continue
        db.conn.execute(
            "update glossary set gender = 'evidence', gender_evidence_chapter = ?, updated_at = ? "
            "where id = ?",
            (chapter_id, repo.now(), gid),
        )
        touched += 1
    return touched


def store_pronoun_evidence(db: DB, novel_id: int, chapter_id: int | None, hits: list) -> int:
    ids = terms_map(db, novel_id)
    for h in hits:
        repo.add_pronoun_evidence(db, novel_id, chapter_id, ids.get(h.term), h.token, h.excerpt)
    return len(hits)


def rename_everywhere(
    db: DB, store: Store, novel_id: int, term: str, new_target: str, *, requeue: bool = True
) -> dict:
    row = db.conn.execute(
        "select target, aliases_json from glossary where novel_id = ? and term = ?", (novel_id, term)
    ).fetchone()
    if row is None:
        return {"ok": False, "reason": f"no glossary entry for {term!r}"}
    old_target = row["target"] or term
    aliases = [str(a) for a in (json.loads(row["aliases_json"] or "[]")) if a and a != old_target]
    res = repo.rename_term(db, novel_id, term, new_target)
    if not res.get("ok"):
        return res

    re_rendered, requeued, unchanged = [], [], []
    for ch in repo.chapters_in_order(db, novel_id):
        if not ch["current_translation"]:
            continue
        row = repo.get_translation(db, int(ch["current_translation"]))
        if row is None:
            continue
        text = store.text_of(row["target_path"])
        if ch["state"] == "final":
            new_text, n = _replace_target(text, old_target, new_target)
            for alias in aliases:  # an alias rendering of the same name moves with it
                new_text, m = _replace_target(new_text, alias, new_target)
                n += m
            if n == 0:
                unchanged.append(ch["number"])
                continue
            _, path = store.put_text("translations", novel_id, new_text)
            tid = repo.add_translation(
                db,
                int(ch["id"]),
                int(row["revision_id"]),
                model="re-render",
                prompt_version=row["prompt_version"],
                glossary_version=repo.glossary_version(db, novel_id),
                target_path=path,
                status="final",
                fix_rounds_used=int(row["fix_rounds_used"] or 0),
                completeness_ratio=row["completeness_ratio"],
            )
            repo.set_current_translation(
                db, int(ch["id"]), tid, verdict={"re_render": {"term": term, "occurrences": n}}
            )
            _reanchor(
                db,
                tid,
                text,
                new_text,
                repo.annotations_for(db, int(row["id"])),
                repl=(old_target, new_target),
            )
            re_rendered.append(ch["number"])
        elif requeue:
            jobs.enqueue(
                db,
                "review",
                novel_id=novel_id,
                chapter_id=int(ch["id"]),
                payload={"reason": f"glossary rename {term!r} -> {new_target!r}"},
            )
            requeued.append(ch["number"])
    db.event(
        "glossary",
        f"rename {term!r} -> {new_target!r}: re-rendered {len(re_rendered)}, "
        f"re-queued {len(requeued)}, no occurrence in {len(unchanged)}",
        novel_id=novel_id,
    )
    return {
        **res,
        "previous_target": old_target,
        "re_rendered": re_rendered,
        "requeued": requeued,
        "unchanged": unchanged,
    }


def _replace_target(text: str, find: str, replace: str) -> tuple[str, int]:
    """Whole-word replacement of a name in English text."""
    pat = re.compile(rf"(?<![\w-]){re.escape(find)}(?![\w-])")
    return pat.subn(replace, text)


def _reanchor(
    db: DB,
    translation_id: int,
    old_text: str,
    new_text: str,
    old_annotations,
    *,
    repl: tuple[str, str] | None = None,
) -> None:
    """Annotations are character spans, so a re-render copies them onto the new
    translation with re-found offsets — or drops them with an event. A footnote pointing
    at the wrong word is worse than a missing one."""
    copied = dropped = 0
    for a in old_annotations:
        old_span = old_text[a["span_start"] : a["span_end"]]
        needle = old_span
        pos = new_text.find(needle)
        if pos < 0 and repl:  # a note on the renamed name itself: follow it
            needle = old_span.replace(*repl)
            pos = new_text.find(needle)
        if pos < 0:
            dropped += 1
            continue
        repo.add_annotations(
            db,
            translation_id,
            [{"span_start": pos, "span_end": pos + len(needle), "kind": a["kind"], "note": a["note"]}],
        )
        copied += 1
    if dropped or copied:
        db.event(
            "glossary",
            f"re-render on translation {translation_id}: {copied} annotation(s) re-anchored, "
            f"{dropped} dropped",
        )
