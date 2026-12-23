"""Ingest: what happens to a scrape result when it arrives from the VM."""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass, field
from typing import Any

from app import jobs, metadata, repo
from app.db import DB
from app.library import index as lib_index
from app.pipeline import anomaly
from app.store import Store
from app.text.normalize import word_count


def known_names(db: DB, novel_id: int) -> list[str]:
    """Every name the library already owns for this novel, terms and aliases together."""
    names: list[str] = []
    for row in lib_index.rows(db, novel_id):
        names.append(str(row.get("term") or "").strip())
        names += [a.strip() for a in str(row.get("aliases_json") or "").split(",") if a.strip()]
    return [n for n in names if n]


class IngestError(ValueError):
    pass


@dataclass
class ScrapePayload:
    novel_id: int | None = None
    source_url: str | None = None
    adapter: str | None = None
    mode: str = "chapters"
    meta: dict[str, Any] = field(default_factory=dict)
    chapters: list[dict] = field(default_factory=list)
    bulk_b64: str | None = None
    pacing: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_json(cls, data: dict) -> ScrapePayload:
        if not isinstance(data, dict):
            raise IngestError("payload is not an object")
        mode = str(data.get("mode") or "chapters")
        if mode not in ("chapters", "bulk"):
            raise IngestError(f"unknown mode {mode!r}")
        chapters = data.get("chapters")
        if not isinstance(chapters, list):
            raise IngestError("'chapters' must be a list")
        out = cls(
            novel_id=data.get("novel_id"),
            source_url=data.get("source_url"),
            adapter=data.get("adapter"),
            mode=mode,
            meta=dict(data.get("meta") or {}),
            chapters=list(chapters),
            bulk_b64=data.get("bulk_b64"),
            pacing=dict(data.get("pacing") or {}),
        )
        if not out.novel_id and not out.source_url:
            raise IngestError("payload needs novel_id or source_url")
        for i, ch in enumerate(out.chapters):
            if not isinstance(ch, dict) or "text" not in ch:
                raise IngestError(f"chapters[{i}] needs 'text'")
        return out

    def decode_raw(self) -> bytes | None:
        return _b64(self.bulk_b64, "bulk_b64")


def _b64(value: str | None, what: str) -> bytes | None:
    if not value:
        return None
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as e:
        raise IngestError(f"{what} is not valid base64: {e}") from e


def apply(db: DB, store: Store, payload: ScrapePayload) -> dict:
    """Store a scrape result. Returns a summary dict (also the HTTP response body)."""
    novel_id = payload.novel_id
    if novel_id is None:
        if not payload.source_url:
            raise IngestError("no novel_id and no source_url")
        novel_id = repo.create_novel(
            db,
            payload.source_url,
            title=payload.meta.get("title"),
            author=payload.meta.get("author"),
            adapter_id=payload.adapter,
        )
    novel = repo.get_novel(db, novel_id)
    if novel is None:
        raise IngestError(f"novel {novel_id} does not exist")

    anomalies_seen: list[dict] = []

    if payload.meta:
        status = payload.meta.get("status")
        drift = anomaly.check_identity(
            {"title": novel["title"], "author": novel["author"]},
            {"title": payload.meta.get("title"), "author": payload.meta.get("author")},
        )
        if drift:
            anomaly.flag_novel(db, novel_id, drift)
            anomalies_seen += [a.as_dict() for a in drift]
        repo.set_novel_meta(
            db,
            novel_id,
            title=payload.meta.get("title"),
            author=payload.meta.get("author"),
            synopsis=payload.meta.get("synopsis"),
            status=status,
            complete=repo.is_completed(status, payload.meta.get("complete")),
        )
    bulk_digest = None
    bulk_bytes = payload.decode_raw()
    if bulk_bytes:
        bulk_digest, bulk_path = store.put_bulk(novel_id, bulk_bytes)
        db.write(
            "update novels set bulk_path = ?, bulk_sha256 = ?, bulk_bytes = ? where id = ?",
            (bulk_path, bulk_digest, len(bulk_bytes), novel_id),
        )

    created = updated = parked = stored = 0
    for entry in payload.chapters:
        number = entry.get("number")
        kind = str(entry.get("kind") or "chapter")
        title = entry.get("title")
        url = entry.get("url")
        text = str(entry.get("text") or "")
        chapter_id, is_new = repo.upsert_chapter(
            db,
            novel_id,
            number=number if number is None else int(number),
            title=title,
            url=url,
            kind=kind,
            adapter_id=payload.adapter,
        )
        created += int(is_new)
        updated += int(not is_new)
        had = db.conn.execute(
            "select current_revision, content_hash, current_translation from chapters where id = ?",
            (chapter_id,),
        ).fetchone()

        raw = _b64(entry.get("raw_b64"), "raw_b64")
        raw_path = None
        if raw is not None:
            _, raw_path = store.put_raw(novel_id, raw)
        elif entry.get("raw_ref") and bulk_digest:
            raw_path = str(store.path_for("bulk", novel_id, bulk_digest, "bin.gz"))

        tdigest, txtpath = store.put_text("txt", novel_id, text)
        meta = dict(entry.get("metadata") or {})
        meta["source"] = "vm-submit"
        if bulk_digest:
            meta["bulk_sha256"] = bulk_digest
        rev_id = repo.add_revision(
            db,
            chapter_id,
            raw_html_path=raw_path,
            extracted_text_path=txtpath,
            content_hash=tdigest,
            fetch_metadata=meta,
            adapter_version=payload.adapter,
        )
        repo.set_current_revision(db, chapter_id, rev_id, content_hash=tdigest, word_count=word_count(text))
        # The text is the same one this chapter already has, so there is nothing new to translate:
        # moving it back to 'extracted' would spend a run re-doing work that is already done.
        new_text = had["current_revision"] is None or had["content_hash"] != tdigest
        translated = bool(had["current_translation"])
        stored += int(new_text)
        if new_text or not translated:
            repo.set_chapter_state(db, chapter_id, "extracted")

        history = [r["word_count"] or 0 for r in repo.chapters_in_order(db, novel_id) if r["id"] != chapter_id and r["word_count"]]
        others = [(int(r["id"]), r["content_hash"]) for r in repo.chapters_in_order(db, novel_id) if r["content_hash"]]
        found = anomaly.check_chapter(
            text,
            word_count=word_count(text),
            content_hash=tdigest,
            chapter_id=chapter_id,
            history=history,
            others=others,
            known_names=known_names(db, novel_id),
        )
        if found:
            anomaly.park(db, chapter_id, novel_id, found)
            parked += 1
            anomalies_seen += [a.as_dict() for a in found]
        elif new_text or not translated:
            jobs.enqueue(db, "translate", novel_id=novel_id, chapter_id=chapter_id, payload={"revision": rev_id})

    if payload.meta.get("chapters_list"):
        order = anomaly.check_order([(c.get("number"), str(c.get("title") or "")) for c in payload.meta["chapters_list"]])
        if order:
            anomaly.flag_novel(db, novel_id, order)
            anomalies_seen += [a.as_dict() for a in order]

    if payload.pacing:
        db.event("pacing", f"{payload.pacing}", novel_id=novel_id)

    db.write("update novels set last_poll = ? where id = ?", (repo.now(), novel_id))
    db.event(
        "scrape",
        f"submit {payload.mode}: +{created} new row(s), {max(0, stored - created)} chapter(s) got their text, "
        f"{max(0, len(payload.chapters) - stored)} already had this text" + (f", {parked} parked" if parked else ""),
        novel_id=novel_id,
    )

    missing = _still_missing(db, novel_id, payload)
    if missing and stored:
        jobs.enqueue(
            db,
            "scrape",
            novel_id=novel_id,
            payload={
                "url": novel["url"],
                "adapter": repo.site_id_of(novel["adapter_id"] or payload.adapter),
                "mode": "chapters",
                "chapters": missing,
            },
        )
        stopped = str(payload.meta.get("visit_stopped") or "")
        db.event(
            "scrape",
            (f"{stopped}; " if stopped else "")
            + f"{len(missing)} of {len(payload.meta.get('chapters_list') or [])} listed chapter(s) still "
            "missing; next scrape queued, and it will wait out the site's pace before it runs",
            novel_id=novel_id,
        )
    elif missing:
        db.event(
            "scrape",
            f"{len(missing)} chapter(s) still missing and this visit stored no text; nothing queued - "
            "either the site is holding back or its list is wrong",
            novel_id=novel_id,
        )

    metadata.enqueue_metadata(db, novel_id)

    # State is read only once every enqueue above has landed: a novel with a
    # metadata job (or a follow-up scrape) still waiting is not up-to-date.
    # Pending is this novel's own ready jobs, plus claimed jobs of other
    # types — another novel's queue is not this novel's business, and a
    # claimed translate/metadata job is still in flight. A claimed scrape or
    # poll is excluded: it is the dispatch that produced this submission, so
    # its result is already in the chapters and follow-ups above, and counting
    # it would keep every live ingest from ever reaching up-to-date.
    counts = jobs.counts(db)
    pending = int(
        db.conn.execute(
            "select count(*) n from jobs where novel_id = ? and (state = 'ready' or (state = 'claimed' and type not in ('scrape', 'poll')))",
            (novel_id,),
        ).fetchone()["n"]
    )
    rows = db.conn.execute("select state, count(*) n from chapters where novel_id = ? group by state", (novel_id,)).fetchall()
    by_state = {str(r["state"]): int(r["n"]) for r in rows}
    total = sum(by_state.values())
    done = by_state.get("final", 0) + by_state.get("rejected", 0)
    state = "up-to-date" if total and pending == 0 and done == total else "translating"
    repo.set_novel_state(
        db,
        novel_id,
        state,
        progress=f"{total} chapters stored, {done} done, {pending} queued" + (f", {parked} parked" if parked else ""),
    )
    if not anomalies_seen:
        anomaly.clear(db, novel_id)
    return {
        "novel_id": novel_id,
        "chapters_new": created,
        "chapters_unchanged": updated,
        "chapters_stored": stored,
        "parked": parked,
        "anomalies": anomalies_seen,
        "bulk_sha256": bulk_digest,
        "queue": counts,
    }


def _still_missing(db: DB, novel_id: int, payload: ScrapePayload) -> list[int]:
    """Chapter numbers the site lists that this novel does not have the *text* of yet.

    A row is not a chapter: the probe upserts the site's whole list before the first visit, so every
    number the book has is already in `chapters`. Asking which rows are missing would answer "none"
    after every visit, and a bounded visit would quietly be the last one.
    """
    listed = payload.meta.get("chapters_list") or []
    if str(payload.mode) != "chapters" or not listed:
        return []
    have = {
        int(r["number"])
        for r in db.conn.execute(
            "select number from chapters where novel_id = ? and number is not null and current_revision is not null",
            (novel_id,),
        )
    }
    out: list[int] = []
    for c in listed:
        n = c.get("number")
        if isinstance(n, int) and n not in have and n not in out:
            out.append(n)
    return out
