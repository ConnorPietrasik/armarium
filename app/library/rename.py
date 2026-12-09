"""Renaming a decided name: the one library write that reaches back into the book.

specs.md asks for it in plain words — "if the reader doesn't like the translation of a name and
wants it changed everywhere". The library file is where a name is decided, and a rename there is a
human act: it goes through `entries.patch(force=True)`, the same authority the authenticated UI
route and the CLI have, because a locked field is exactly the field a rename changes.

What a rename may *not* do is re-translate anything. Rule 5 of AGENTS.md and the object store's
immutability say the same thing from two directions: a stored translation is never rewritten, so a
rename stores a **new** object with the name replaced, moves the chapter's pointer to it, and leaves
the old candidate readable forever. That is why a rename is cheap (no model, a regex over text the
app already has) and why it is safe to offer from the UI.

Only a `final` chapter is re-rendered. Everything else still has a role to run, so it is re-queued
instead: a candidate that has not survived its reviewer yet will be rewritten with the new spelling
in front of it anyway, and paying a model to re-type a name is not what this feature is for.

Annotations are character spans, so they are copied onto the new object with re-found offsets — or
dropped and said out loud. A footnote pointing at the wrong word is worse than a missing one.
"""

from __future__ import annotations

import re

from app import jobs, repo
from app.db import DB
from app.library import index as lib_index
from app.library.entries import Entry, patch
from app.library.layout import Library
from app.store import Store


def spellings(entry: Entry) -> list[str]:
    """Every English form the book currently uses for this entry, longest first.

    The longest-first order is the whole of the reason it exists: a rename of `Feng` must not run
    over `Feng Lord` and leave `Newname Lord` where the two-word form was the decision. The rest of the
    key is determinism, not tidiness: a set has no order, and the list is what the operator is shown as
    the rename's report — two runs over the same entry have to name the same forms in the same order.
    """
    forms = [str(entry.target or "").strip()] + [str(a).strip() for a in entry.aliases]
    return sorted({f for f in forms if f}, key=lambda f: (-len(f), -f.count(" "), f))


def _whole_word(find: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![\w-]){re.escape(find)}(?![\w-])")


def re_render(
    db: DB, store: Store, novel_id: int, forms: list[str], new_target: str, *, requeue: bool = True
) -> dict:
    """Replace every spelling with `new_target` in the stored text of final chapters.

    Returns the three lists an operator needs: what changed, what was re-queued (a chapter still in
    flight sees the new name when its role runs), and what held no occurrence at all.
    """
    re_rendered: list = []
    requeued: list = []
    unchanged: list = []
    dropped = 0
    for ch in repo.chapters_in_order(db, novel_id):
        if not ch["current_translation"]:
            continue
        row = repo.get_translation(db, int(ch["current_translation"]))
        if row is None:
            continue
        if ch["state"] != "final":
            if requeue:
                jobs.enqueue(
                    db,
                    "review",
                    novel_id=novel_id,
                    chapter_id=int(ch["id"]),
                    payload={"reason": f"name renamed to {new_target!r}"},
                )
                requeued.append(ch["number"])
            continue
        text = store.text_of(row["target_path"])
        new_text, hits = text, 0
        for form in forms:
            if form == new_target:
                continue
            new_text, n = _whole_word(form).subn(new_target, new_text)
            hits += n
        if hits == 0:
            unchanged.append(ch["number"])
            continue
        _, path = store.put_text("translations", novel_id, new_text)
        translation_id = repo.add_translation(
            db,
            int(ch["id"]),
            int(row["revision_id"]),
            model="re-render",
            prompt_version=row["prompt_version"],
            target_path=path,
            status="final",
            fix_rounds_used=int(row["fix_rounds_used"] or 0),
            completeness_ratio=row["completeness_ratio"],
        )
        repo.copy_tokens(db, int(row["id"]), translation_id)
        repo.set_current_translation(
            db,
            int(ch["id"]),
            translation_id,
            verdict={"re_render": {"target": new_target, "occurrences": hits}},
        )
        # A note written on the old spelling is rewritten with it; a note that cannot follow is dropped,
        # and *counted*. A rename that quietly eats the reader's annotations is the kind of thing that
        # gets noticed a hundred chapters later, by which time nobody can say which rename did it.
        _copied, lost = _reanchor(
            db, translation_id, text, new_text, repo.annotations_for(db, int(row["id"])), forms, new_target
        )
        dropped += lost
        re_rendered.append(ch["number"])
    return {
        "re_rendered": re_rendered,
        "requeued": requeued,
        "unchanged": unchanged,
        "spellings": forms,
        "annotations_dropped": dropped,
    }


def _reanchor(
    db: DB,
    translation_id: int,
    old_text: str,
    new_text: str,
    old_annotations,
    forms: list[str],
    new_target: str,
) -> tuple[int, int]:
    """Copy annotations onto the re-rendered text, or report the ones that cannot follow.

    A note whose text still appears verbatim is trivial. A note written *on the renamed name*
    is not: its span no longer exists, so each old spelling inside it is rewritten the same way
    the body was and the result is looked for once more. Anything still missing is dropped and
    counted, because a footnote pointing at the wrong word is worse than a missing one.
    """
    copied = dropped = 0
    for a in old_annotations:
        span = old_text[a["span_start"] : a["span_end"]]
        pos = new_text.find(span)
        if pos < 0:
            for form in forms:
                if form == new_target:
                    continue
                moved = _whole_word(form).sub(new_target, span)
                if moved != span and (found := new_text.find(moved)) >= 0:
                    span, pos = moved, found
                    break
        if pos < 0:
            dropped += 1
            continue
        repo.add_annotations(
            db,
            translation_id,
            [{"span_start": pos, "span_end": pos + len(span), "kind": a["kind"], "note": a["note"]}],
        )
        copied += 1
    if copied or dropped:
        db.event(
            "library",
            f"re-render on translation {translation_id}: {copied} annotation(s) re-anchored, "
            f"{dropped} dropped",
        )
    return copied, dropped


def rename_target(
    db: DB, store: Store, lib: Library, slug: str, new_target: str, *, requeue: bool = True
) -> dict:
    """Set a new English spelling on one cast entry and carry it through the book.

    `requeue=False` renames the file and the final chapters only; a chapter mid-flight keeps its
    candidate and gets the new name the next time a role touches it.
    """
    new_target = str(new_target or "").strip()
    if not new_target:
        return {"ok": False, "reason": "a new target is required"}
    try:
        path, entry, digest = lib.read(slug)
    except FileNotFoundError as e:
        return {"ok": False, "reason": str(e)}
    except (OSError, ValueError) as e:
        return {"ok": False, "reason": f"{slug}: {e}"}
    if entry.target == new_target:
        return {"ok": False, "reason": f"{slug} is already spelled {new_target!r}"}

    forms = spellings(entry)
    # force: the caller is the authenticated route or the CLI. `target` is precisely the field that
    # carries a lock, and a rename that refused a locked name would be a rename nobody can use.
    merged, new_digest = patch(path, expect=digest, force=True, target=new_target)
    lib_index.sync(db, lib.novel_id, merged, digest=new_digest, path=path)
    out = re_render(db, store, lib.novel_id, forms, new_target, requeue=requeue)
    db.event(
        "library",
        f"rename {entry.term} → {new_target!r} (was {entry.target or entry.term!r}): "
        f"re-rendered {len(out['re_rendered'])}, re-queued {len(out['requeued'])}, "
        f"{len(out['unchanged'])} without an occurrence"
        + (
            f", {out['annotations_dropped']} annotation(s) could not follow"
            if out["annotations_dropped"]
            else ""
        ),
        lib.novel_id,
    )
    return {
        "ok": True,
        "slug": merged.slug,
        "term": merged.term,
        "previous_target": entry.target or entry.term,
        "target": new_target,
        "sha256": new_digest,
        **out,
    }
