"""Translating novel and chapter metadata: title, author, synopsis, chapter titles.

Source rows (`novels`, `chapters`) are never touched here. A translation, once stored in
`metadata_translations`, is done: metadata effectively never changes, so a stored row is the
whole record of work owed, and a source edit is redone by the operator, not detected. The
translator model does the work, in the app process — metadata needs no tools, only `style.md`
and the spellings the cast library has already decided.
"""

from __future__ import annotations

import argparse
import json
import re
import sys

from app import jobs, repo
from app.db import DB
from app.library import index as library_index
from app.library.layout import STYLE_SEED
from app.store import Store
from app.text.numerals import RE_BARE, RE_NUM, RE_PREFIX, SPECIALS, cn_to_int

NOVEL_FIELDS = ("title", "author", "synopsis")

# One model call per chunk: a whole novel's titles in one reply risks truncation and loses
# every title when one entry is bad, while a chunk that lands stays landed.
TITLES_PER_CALL = 25

# Non-Latin scripts a translation must not carry: CJK, kana (including halfwidth), and Hangul.
_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uff66-\uff9d\u1100-\u11ff\u3130-\u318f\uac00-\ud7a3]")
_FULLWIDTH_DIGITS = str.maketrans("０１２３４５６７８９", "0123456789")


class MetadataError(ValueError):
    """The model answered something that cannot be stored as a translation."""


def _enqueue_metadata(db: DB, novel_id: int, *, force: bool = False) -> tuple[int | None, bool]:
    """Queue a metadata job, unless one is already waiting for this novel.

    Returns `(job_id, newly_queued)`: `newly_queued` is True only when this call
    put a job on the queue that was not already waiting (a fresh job, a
    follow-up behind a claimed one, or a resurrected parked/failed one), not
    when an existing ready job was merely upgraded. A `ready` job is not
    duplicated; a `force` request upgrades it in place. A `claimed` job queues
    behind, so an ingest landing mid-run is not lost — the follow-up run finds
    nothing pending and costs no model call. A `parked` or `failed` job is the
    operator's only while it is the newest record for the novel: a plain
    enqueue does not resurrect it, and only a `force` request (the redo) puts
    it back on the queue — and only when nothing is claimed, so a redo never
    runs beside a run already in flight. A parked/failed row a later job has
    superseded — a ready or claimed job waiting, or a done job that already
    ran after it — is stale, not owed work: it is dropped, or the next plain
    enqueue would be blocked by a failure a successful run already replaced.
    A missing or archived novel queues nothing. At most one ready job per
    novel is kept: duplicates (left by an older resurrect-all, or a direct
    insert) collapse onto the oldest row.
    """
    with db.write_transaction():
        novel = db.conn.execute("select archived from novels where id = ?", (int(novel_id),)).fetchone()
        if novel is None or novel["archived"]:
            return None, False
        ready_rows = list(
            db.conn.execute(
                "select id from jobs where type = 'metadata' and novel_id = ? and chapter_id is null and state = 'ready' order by id",
                (int(novel_id),),
            )
        )
        if ready_rows:
            ready_id = int(ready_rows[0]["id"])
            if force:
                # Upgrade in place, but a job waiting out a retry delay is not
                # still waiting once the operator has asked for it now.
                db.conn.execute(
                    "update jobs set payload_json = ?, claimed_by = null, claimed_at = null, "
                    "finished_at = null, last_error = null, not_before = null where id = ?",
                    (json.dumps({"force": True}), ready_id),
                )
            if len(ready_rows) > 1:
                _delete_job_ids(db, [int(r["id"]) for r in ready_rows[1:]])
            # A ready job is pending work for this novel; parked/failed rows
            # beside it are duplicates of work that will run again (and park
            # afresh, with its own reason, if it fails again).
            _delete_blocked(db, novel_id)
            return ready_id, False
        claimed = db.conn.execute(
            "select id from jobs where type = 'metadata' and novel_id = ? and chapter_id is null and state = 'claimed' limit 1",
            (int(novel_id),),
        ).fetchone()
        if claimed:
            job_id = jobs.enqueue(
                db,
                "metadata",
                novel_id=int(novel_id),
                payload={"force": True} if force else None,
                priority=jobs.METADATA_PRIORITY,
            )
            if job_id is not None:
                # The follow-up supersedes every parked/failed row: it will
                # run the same work again, and park with its own reason if
                # it fails again.
                _delete_blocked(db, novel_id)
            return job_id, job_id is not None
        blocked_rows = list(
            db.conn.execute(
                "select id from jobs where type = 'metadata' and novel_id = ? and chapter_id is null "
                "and state in ('parked', 'failed') order by id",
                (int(novel_id),),
            )
        )
        if blocked_rows:
            # A done job queued after a parked/failed row already replaced
            # it: the stale rows go, and what is left (if anything) is the
            # newest failure, which is still the operator's.
            done = db.conn.execute(
                "select max(id) as newest from jobs where type = 'metadata' and novel_id = ? and chapter_id is null and state = 'done'",
                (int(novel_id),),
            ).fetchone()
            if done and done["newest"] is not None:
                stale = [int(r["id"]) for r in blocked_rows if int(r["id"]) < int(done["newest"])]
                if stale:
                    _delete_job_ids(db, stale)
                    blocked_rows = [r for r in blocked_rows if int(r["id"]) not in stale]
            if not blocked_rows:
                # Every blocked row was superseded by a successful run:
                # fall through and queue fresh work.
                pass
            elif not force:
                return None, False
            else:
                # Resurrect only the oldest: putting every parked/failed row
                # back would run the same force retranslation once per
                # duplicate.
                blocked_id = int(blocked_rows[0]["id"])
                db.conn.execute(
                    "update jobs set state = 'ready', payload_json = ?, claimed_by = null, claimed_at = null, "
                    "finished_at = null, last_error = null, not_before = null where id = ?",
                    (json.dumps({"force": True}), blocked_id),
                )
                if len(blocked_rows) > 1:
                    _delete_job_ids(db, [int(r["id"]) for r in blocked_rows[1:]])
                return blocked_id, True
        job_id = jobs.enqueue(
            db,
            "metadata",
            novel_id=int(novel_id),
            payload={"force": True} if force else None,
            priority=jobs.METADATA_PRIORITY,
        )
        return job_id, job_id is not None


def _delete_job_ids(db: DB, job_ids: list[int]) -> None:
    marks = ",".join("?" for _ in job_ids)
    db.conn.execute(f"delete from jobs where id in ({marks})", tuple(job_ids))


def _delete_blocked(db: DB, novel_id: int) -> None:
    """Drop every parked/failed metadata job for a novel: a live job supersedes them."""
    db.conn.execute(
        "delete from jobs where type = 'metadata' and novel_id = ? and chapter_id is null and state in ('parked', 'failed')",
        (int(novel_id),),
    )


def enqueue_metadata(db: DB, novel_id: int, *, force: bool = False) -> int | None:
    """Queue a metadata job for a novel, or return the job already waiting for it."""
    job_id, _newly_queued = _enqueue_metadata(db, novel_id, force=force)
    return job_id


def pending_novel_fields(db: DB, novel_id: int, *, force: bool = False) -> list[tuple[str, str]]:
    """(field, source) for every non-empty novel field with no stored translation.

    A stored translation is done, whatever the source now says. `force` returns
    every non-empty field."""
    novel = repo.get_novel(db, novel_id)
    if novel is None:
        return []
    done = set()
    if not force:
        done = {
            str(r["field"])
            for r in db.conn.execute("select field from metadata_translations where novel_id = ? and chapter_id = 0", (int(novel_id),))
        }
    return [(field, str(novel[field] or "").strip()) for field in NOVEL_FIELDS if str(novel[field] or "").strip() and field not in done]


def translatable_title(raw: str) -> str | None:
    """The part of a chapter title to translate, or None for a bare number (`第12章` alone).

    The `第N章` / `Chapter N` label is numbering, not prose: it is kept out of the prompt and the
    UI renders the number itself.
    """
    # Full-width digits are the same numbering in ASCII dress.
    normalized = re.sub(r"\s+", " ", str(raw or "").replace("\u3000", " ").translate(_FULLWIDTH_DIGITS)).strip()
    if not normalized:
        return None
    # Edge labels only: a `第N章` inside the title is a reference to that chapter
    # (`回忆第一章的往事`), not numbering, and must reach the model intact.
    return _strip_labels(normalized) or None


def _strip_labels(text: str) -> str:
    """`text` with its leading and trailing chapter-number labels removed."""
    while True:
        # A SPECIALS prefix (`番外`, `前言`, …) is prose, and the label that
        # follows it is still numbering: see it only once the prefix is off.
        # Latin prefixes (`bonus`, `extras`) match in any case, but the
        # prefix kept is the title's own spelling.
        matched = next((k for k in sorted(SPECIALS, key=len, reverse=True) if text.lower().startswith(k.lower())), None)
        key = text[: len(matched)] if matched else None
        if key:
            rest = text[len(key) :].lstrip(" \t-－:：、.。_《》")
            stripped = _strip_leading_label(rest)
            if stripped is not None:
                text = _splice(key, stripped)
                continue
        stripped = _strip_leading_label(text)
        if stripped is not None:
            text = stripped
            continue
        stripped = _strip_trailing_label(text)
        if stripped is not None:
            text = stripped
            continue
        break
    return text


def _strip_leading_label(text: str) -> str | None:
    """`text` with one leading number label removed, or None when there is none."""
    if re.fullmatch(r"[0-9]+", text):
        return ""
    m = RE_NUM.match(text)
    if m and cn_to_int(m.group(1)) is not None:
        rest = text[m.end() :]
        # `第一章的回忆` is a title about chapter one, not a label plus a title:
        # a prose-attachment particle right after the marker keeps the whole
        # thing, whether or not a separator stands between marker and particle.
        trimmed = rest.lstrip(" \t-－:：、.。_《》")
        if trimmed and trimmed[0] in "的之里中前后":
            return None
        return _trim_edges(rest)
    for rx in (RE_BARE, RE_PREFIX):
        m = rx.match(text)
        if m:
            return _trim_edges(text[m.end() :])
    m = re.match(r"^([0-9]{1,4})[ \t]+(.+)$", text)
    if m:
        return _trim_edges(m.group(2))
    return None


def _strip_trailing_label(text: str) -> str | None:
    """`text` with one trailing number label removed, or None when there is none."""
    # A `第N章` at the very end counts as a label only when delimited from the
    # prose before it; `孤独第1章` attached to the title is kept whole.
    for m in RE_NUM.finditer(text):
        if m.end() == len(text) and cn_to_int(m.group(1)) is not None:
            if m.start() == 0 or text[m.start() - 1] in " \t-－:：、.。_《》":
                return _trim_edges(text[: m.start()])
            return None
    m = re.search(r"(?:^|\s)(?:chapter|ch\.?|no\.?)\s*[0-9]+\s*[\.、:：\-－]?\s*$", text, re.I)
    if m:
        return _trim_edges(text[: m.start()])
    m = re.search(r"\s+[0-9]{1,4}\s*[\.、:：\-－]\s*$", text)
    if m:
        return _trim_edges(text[: m.start()])
    return None


def _trim_edges(text: str) -> str:
    return text.strip(" \t-－:：、.。_《》")


def _splice(left: str, right: str) -> str:
    """`left` and `right` joined with one space, separator edges trimmed."""
    parts = [p.strip(" \t-－:：、.。_《》") for p in (left, right) if p.strip(" \t-－:：、.。_《》")]
    return " ".join(parts)


def pending_chapter_titles(db: DB, novel_id: int, *, force: bool = False) -> list[dict]:
    """Every translatable chapter title with no stored translation.

    `force` returns every translatable title. One query for the stored rows,
    not one per chapter."""
    done = set()
    if not force:
        done = {
            int(r["chapter_id"])
            for r in db.conn.execute(
                "select chapter_id from metadata_translations where novel_id = ? and chapter_id <> 0 and field = 'title'",
                (int(novel_id),),
            )
        }
    out: list[dict] = []
    for row in repo.chapters_in_order(db, novel_id):
        part = translatable_title(str(row["title"] or ""))
        if not part or int(row["id"]) in done:
            continue
        out.append({"chapter_id": int(row["id"]), "number": row["number"], "kind": str(row["kind"] or "chapter"), "source": part})
    return out


def stored_novel_metadata(db: DB, novel) -> dict[str, str]:
    """Stored novel translations, by field, for fields that still have a source.

    A field emptied since its translation was stored shows nothing, the same
    way a chapter title that became a bare number shows none: the stored row
    stays until a redo clears it, but it is not a translation of anything.
    """
    stored = {
        str(r["field"]): str(r["target_text"])
        for r in db.conn.execute(
            "select field, target_text from metadata_translations where novel_id = ? and chapter_id = 0",
            (int(novel["id"]),),
        )
    }
    return {field: stored[field] for field in NOVEL_FIELDS if field in stored and str(novel[field] or "").strip()}


def stored_chapter_metadata(db: DB, novel_id: int, chapters) -> dict[int, str]:
    """Stored chapter-title translations, by chapter id. A bare-number title shows none."""
    stored = {
        int(r["chapter_id"]): str(r["target_text"])
        for r in db.conn.execute(
            "select chapter_id, target_text from metadata_translations where novel_id = ? and chapter_id <> 0 and field = 'title'",
            (int(novel_id),),
        )
    }
    return {
        int(chapter["id"]): stored[int(chapter["id"])]
        for chapter in chapters
        if translatable_title(str(chapter["title"] or "")) and int(chapter["id"]) in stored
    }


def stored_chapter_title(db: DB, novel_id: int, chapter) -> str | None:
    """One chapter's title translation, or None when it has none or its title is a bare number."""
    if not translatable_title(str(chapter["title"] or "")):
        return None
    row = repo.metadata_translation(db, int(novel_id), int(chapter["id"]), "title")
    return str(row["target_text"]) if row is not None else None


def run(db: DB, store: Store, llm, novel_id: int, *, force: bool = False) -> dict:
    """Translate everything pending for one novel. Returns a worker outcome.

    `force` retranslates every field. Work arriving mid-run is picked up by the
    job `enqueue_metadata` queued behind this one, not by a re-scan here."""
    if repo.get_novel(db, novel_id) is None:
        raise MetadataError(f"no such novel: {novel_id}")
    if force:
        _clear_untranslatable(db, novel_id)
    translated = 0
    pending = pending_novel_fields(db, novel_id, force=force)
    if pending:
        translated += _translate_novel(db, store, llm, novel_id, pending)
    titles = pending_chapter_titles(db, novel_id, force=force)
    if titles:
        translated += _translate_titles(db, store, llm, novel_id, titles)
    if translated:
        db.event("metadata", f"{translated} metadata field(s) translated", novel_id)
    return {
        "ok": True,
        "translated": translated,
        "status": f"{translated} metadata field(s) translated" if translated else "metadata already up to date",
    }


def _clear_untranslatable(db: DB, novel_id: int) -> None:
    """Drop stored translations whose source no longer exists to translate.

    A force run is the operator's redo: a novel field that has since been
    emptied, or a chapter title that has since become a bare number, must not
    keep displaying (or resurfacing under) a translation of a source that is
    gone. Non-force runs leave stored rows alone, as before."""
    novel = repo.get_novel(db, novel_id)
    if novel is None:
        return
    for field in NOVEL_FIELDS:
        if not str(novel[field] or "").strip():
            repo.delete_metadata_translation(db, novel_id, 0, field)
    for row in repo.chapters_in_order(db, novel_id):
        if not translatable_title(str(row["title"] or "")):
            repo.delete_metadata_translation(db, novel_id, int(row["id"]), "title")


def _context(db: DB, store: Store, novel_id: int, text: str) -> str:
    """`style.md` (the seed when it cannot be read) plus the decided spellings that occur in `text`.

    The context is auxiliary: any failure resolving the library or reading
    `style.md` falls back to the seed, and any failure listing the decided
    spellings degrades to none, rather than failing the translation."""
    style = STYLE_SEED
    try:
        from app import agent_result

        library = agent_result.library_for(db, store, novel_id)
        if library.style_path.exists():
            style = library.style_path.read_text(encoding="utf-8")
    except Exception:
        style = STYLE_SEED
    lines = [f"## Naming style\n{style}"]
    try:
        rows = [r for r in library_index.occurring(db, novel_id, text) if str(r.get("target") or "").strip()]
    except Exception:
        rows = []
    if rows:
        lines.append("## Decided spellings\n" + "\n".join(f"- {r['term']} → {r['target']}" for r in rows))
    return "\n\n".join(lines)


def _translate_novel(db: DB, store: Store, llm, novel_id: int, pending: list[tuple[str, str]]) -> int:
    fields = dict(pending)
    text = "\n".join(source for _, source in pending)
    messages = [
        {
            "role": "system",
            "content": (
                "You translate metadata for a Chinese web novel into English. Translate the meaning: "
                "a novel title and an author name are rendered in English, not transliterated. "
                "Use the decided spellings given for any name that occurs. Never leave Chinese "
                "characters in the answer. Return only a JSON object with exactly the requested keys."
            ),
        },
        {
            "role": "user",
            "content": f"{_context(db, store, novel_id, text)}\n\nTranslate these fields:\n{json.dumps(fields, ensure_ascii=False, indent=1)}",
        },
    ]
    got = _parse_json(llm.chat(messages, role="translator").text)
    if set(got) != set(fields):
        raise MetadataError(f"novel metadata reply has keys {sorted(got)}, wanted {sorted(fields)}")
    checked = [(field, _check(field, got[field])) for field, source in pending]
    for field, target in checked:
        repo.set_metadata_translation(db, novel_id, 0, field, target_text=target)
    return len(checked)


def _translate_titles(db: DB, store: Store, llm, novel_id: int, titles: list[dict]) -> int:
    translated = 0
    for start in range(0, len(titles), TITLES_PER_CALL):
        translated += _translate_title_chunk(db, store, llm, novel_id, titles[start : start + TITLES_PER_CALL])
    return translated


def _translate_title_chunk(db: DB, store: Store, llm, novel_id: int, titles: list[dict]) -> int:
    text = "\n".join(t["source"] for t in titles)
    messages = [
        {
            "role": "system",
            "content": (
                "You translate chapter titles for a Chinese web novel into English. Translate the "
                "meaning of each title; do not add chapter numbers, labels, or anything the source "
                "does not say, and never leave Chinese characters in a title. Return only a JSON "
                'object: {"titles": [{"chapter_id": <id>, "title": "<English title>"}, ...]} with '
                "exactly one entry per chapter_id requested."
            ),
        },
        {
            "role": "user",
            "content": f"{_context(db, store, novel_id, text)}\n\nTranslate these chapter titles:\n"
            f"{json.dumps(titles, ensure_ascii=False, indent=1)}",
        },
    ]
    got = _parse_json(llm.chat(messages, role="translator").text)
    rows = got.get("titles")
    if not isinstance(rows, list):
        raise MetadataError("chapter-title reply has no 'titles' list")
    wanted = {t["chapter_id"]: t["source"] for t in titles}
    seen: set[int] = set()
    checked: list[tuple[int, str]] = []
    for entry in rows:
        if (
            not isinstance(entry, dict)
            or isinstance(entry.get("chapter_id"), bool)
            or not isinstance(entry.get("chapter_id"), int)
            or entry["chapter_id"] not in wanted
        ):
            raise MetadataError(f"chapter-title reply names an unexpected chapter: {entry!r}")
        if entry["chapter_id"] in seen:
            raise MetadataError(f"chapter-title reply repeats chapter {entry['chapter_id']}")
        seen.add(entry["chapter_id"])
        checked.append((entry["chapter_id"], _check(f"chapter {entry['chapter_id']} title", entry.get("title"), chapter_title=True)))
    if seen != set(wanted):
        raise MetadataError(f"chapter-title reply covers {sorted(seen)}, wanted {sorted(wanted)}")
    for chapter_id, target in checked:
        repo.set_metadata_translation(db, novel_id, chapter_id, "title", target_text=target)
    return len(wanted)


def _parse_json(text: str) -> dict:
    body = str(text or "").strip().lstrip("\ufeff").strip()
    if body.startswith("```"):
        body = body[3:].lstrip()
        if body and body[0] not in "{[":
            # A language tag, with or without whitespace before the JSON itself:
            # ```json{"a": 1}``` is the same fence as ```json\n{"a": 1}```.
            tag = re.match(r"[A-Za-z0-9_-]+(?=\s|[{[])", body)
            if tag:
                body = body[tag.end() :].lstrip()
    elif body and body[0] not in "{[":
        # Prose before the value is the model's manners too: decode from the first object.
        start = body.find("{")
        if start > 0:
            body = body[start:]
    try:
        # The first JSON value only: a trailing fence or a line of prose after it
        # is the model's manners, not a refusal.
        data, _end = json.JSONDecoder().raw_decode(body)
    except ValueError as e:
        raise MetadataError(f"metadata reply is not JSON: {e}") from e
    if not isinstance(data, dict):
        raise MetadataError("metadata reply is not a JSON object")
    return data


def backfill(db: DB, *, novel_id: int | None = None, force: bool = False) -> int:
    """Queue a metadata job for every non-archived novel (or one novel). Idempotent: a ready
    job is not duplicated, and the handler skips fields that already have a translation.
    `force` retranslates everything; a ready job it upgrades is not counted as newly queued."""
    if novel_id is not None:
        rows = list(db.conn.execute("select id from novels where id = ? and archived = 0", (novel_id,)))
        if not rows:
            raise ValueError(f"no such non-archived novel: {novel_id}")
    else:
        rows = list(db.conn.execute("select id from novels where archived = 0 order by id"))
    queued = 0
    for row in rows:
        # `_enqueue_metadata` decides, inside its own write transaction,
        # whether this call actually put a new job on the queue (fresh,
        # follow-up behind a claimed one, or resurrected) or merely upgraded
        # an existing ready one — no separate probe to race with it.
        _job_id, newly_queued = _enqueue_metadata(db, int(row["id"]), force=force)
        if newly_queued:
            queued += 1
    return queued


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.metadata")
    ap.add_argument("--novel", type=int, help="one novel id (default: every non-archived novel)")
    ap.add_argument("--force", action="store_true", help="retranslate everything, even what is stored")
    args = ap.parse_args(argv)
    from app.env import Config, apply_env_file

    apply_env_file()
    cfg = Config.from_env()
    if not cfg.db_path:
        print("ARMARIUM_DB is not set", file=sys.stderr)
        return 2
    db = DB.open(cfg.db_path)
    try:
        try:
            queued = backfill(db, novel_id=args.novel, force=args.force)
        except ValueError as e:
            print(str(e), file=sys.stderr)
            return 2
    finally:
        db.close()
    print(f"queued {queued} metadata job(s)")
    return 0


def _check(what: str, value: object, *, chapter_title: bool = False) -> str:
    if not isinstance(value, str) or not value.strip():
        raise MetadataError(f"{what} came back empty or not text: {value!r}")
    if _CJK.search(value):
        raise MetadataError(f"{what} still has Chinese characters: {value!r}")
    text = value.strip()
    if chapter_title:
        # A chapter title is prose, not numbering: a reply that is only a
        # number/label, or that adds one the source did not have, is refused
        # the same way a bare-number source title is never translated.
        part = translatable_title(text)
        if part is None or part != re.sub(r"\s+", " ", text):
            raise MetadataError(f"{what} came back as a chapter number or label, not a title: {value!r}")
    return text


if __name__ == "__main__":
    raise SystemExit(main())
