"""Ingest: what happens to a scrape result when it arrives from the VM.

The VM owns fetching (and is the only thing with internet egress). The app owns the
store and the index, so a submit carries the bytes back and everything downstream —
revisions, anomalies, the job queue — is derived here, in one place, idempotently.

Idempotence matters more than speed here: a submit may be replayed after a crash, and
replaying must never duplicate a chapter, a revision or a job.
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass, field
from typing import Any

from app import jobs, repo
from app.db import DB
from app.library import index as lib_index
from app.pipeline import anomaly
from app.store import Store


def known_names(db: DB, novel_id: int) -> list[str]:
    """Every name the library already owns for this novel, terms and aliases together.

    `anomaly.check_name_coverage` asks whether a chapter that mentions nobody in the book is a
    chapter of this book at all (the site-glitch-that-served-a-different-novel case). The library
    index is the cache of what the cast files decided, and it is app-side and cheap — the table the
    names used to come from is gone, and the guest never sees this list anyway: it travels inside the
    job directory, which the app builds.
    """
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
    mode: str = "chapters"  # chapters | bulk
    meta: dict[str, Any] = field(default_factory=dict)
    chapters: list[dict] = field(default_factory=list)
    bulk_b64: str | None = None
    session_id: str | None = None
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
            session_id=data.get("session_id"),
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
        # Ask before telling. The probe just re-read the site's own claim about which book this is, and
        # `set_novel_meta` below overwrites the stored title with it - so without this comparison a site
        # that swapped the novel, renamed it, or served an interstitial page instead silently renames the
        # book on the library card, with no event and nothing for a person to look at. `specs.md` names
        # "suddenly giving a totally different novel" as one of the three things to catch, and this is the
        # only point in a visit where the answer is already in hand. The write still happens: a site that
        # really did rename its book should be reflected, and the flag is what makes it visible.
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
    if payload.adapter:
        site_id, _, version = payload.adapter.partition("@")
        repo.record_adapter(db, site_id or payload.adapter, version or "unknown", source="repo")
    if payload.session_id:
        db.write(
            "insert into sessions(kind, novel_id, adapter_id, pi_session_id, state, created_at) "
            "values('scrape-batch', ?, ?, ?, 'finished', ?)",
            (novel_id, payload.adapter, payload.session_id, repo.now()),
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
            "select current_revision, content_hash from chapters where id = ?", (chapter_id,)
        ).fetchone()

        raw = _b64(entry.get("raw_b64"), "raw_b64")
        raw_path = None
        if raw is not None:
            _, raw_path = store.put_raw(novel_id, raw)
        elif entry.get("raw_ref") and bulk_digest:
            # Chapters split out of the TXT point at the one stored bulk blob instead of
            # each keeping their own copy of the same bytes.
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
        repo.set_current_revision(db, chapter_id, rev_id, content_hash=tdigest, word_count=len(text))
        repo.set_chapter_state(db, chapter_id, "extracted")
        # Progress this visit = *text that was not already here*. `created` counts new rows, and on a site
        # whose chapter list the probe already discovered a first crawl creates nothing: the six chapters
        # it fetched were rows waiting to be filled, and gating the follow-up visit on `created` dead-ended
        # a real 291-chapter book at six while reporting "this visit added none". A poll that re-fetches a
        # chapter and gets the same bytes is still not progress, which is why this is a hash comparison and
        # not a count of what arrived: a chapter re-stored identically must not restart an endless crawl.
        stored += int(had["current_revision"] is None or had["content_hash"] != tdigest)

        history = [
            r["word_count"] or 0
            for r in repo.chapters_in_order(db, novel_id)
            if r["id"] != chapter_id and r["word_count"]
        ]
        others = [
            (int(r["id"]), r["content_hash"])
            for r in repo.chapters_in_order(db, novel_id)
            if r["content_hash"]
        ]
        found = anomaly.check_chapter(
            text,
            word_count=len(text),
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
        else:
            jobs.enqueue(
                db, "translate", novel_id=novel_id, chapter_id=chapter_id, payload={"revision": rev_id}
            )

    if payload.meta.get("chapters_list"):
        order = anomaly.check_order(
            [(c.get("number"), str(c.get("title") or "")) for c in payload.meta["chapters_list"]]
        )
        if order:
            anomaly.flag_novel(db, novel_id, order)
            anomalies_seen += [a.as_dict() for a in order]

    if payload.pacing:
        db.event("politeness", f"{payload.pacing}", novel_id=novel_id)

    # Where the novel stands now, in the words the library list shows.
    counts = jobs.counts(db)
    pending = counts.get("ready", 0) + counts.get("running", 0)
    rows = db.conn.execute(
        "select state, count(*) n from chapters where novel_id = ? group by state", (novel_id,)
    ).fetchall()
    by_state = {str(r["state"]): int(r["n"]) for r in rows}
    total = sum(by_state.values())
    done = by_state.get("final", 0) + by_state.get("rejected", 0)
    state = "up-to-date" if total and pending == 0 and done == total else "translating"
    repo.set_novel_state(
        db,
        novel_id,
        state,
        progress=f"{total} chapters stored, {done} done, {pending} queued"
        + (f", {parked} parked" if parked else ""),
    )
    # Nothing this visit complained about, and the row still carries a complaint from an earlier one.
    # A scrape is the only evidence that an anomaly is over, and without this the badge on the library
    # card never comes off: `missing_numbers` on a site that lists bonus chapters, or a title the site
    # later grew a 完结 suffix on, would be reported as a broken book through the rest of its life.
    if not anomalies_seen:
        anomaly.clear(db, novel_id)

    db.write("update novels set last_poll = ? where id = ?", (repo.now(), novel_id))
    db.event(
        "scrape",
        # What the visit *did*, not what the row count looked like. "3 unchanged" was the number of rows
        # that already existed, and a first crawl of a site whose chapter list the probe already discovered
        # is three rows that already existed and now hold text — the sentence read as a wasted visit, which
        # is the same misreading that made the follow-up queue think a 291-chapter book had stalled at six.
        f"submit {payload.mode}: +{created} new row(s), {max(0, stored - created)} chapter(s) got their text, "
        f"{max(0, len(payload.chapters) - stored)} already had this text"
        + (f", {parked} parked" if parked else ""),
        novel_id=novel_id,
    )

    # A capped visit is not a finished book. The first visit is the moment the app learns the site's
    # own list, so from then on it can say exactly which numbers were offered and which are missing,
    # and the next visit is an ordinary scrape job the pace gate puts an hour away. Without this a
    # site with no whole-novel download (a page-per-chapter site: 292 pages, one request each) gets one
    # batch and then sits in `translating` forever, which reads as a stalled worker instead of as a
    # book that costs one request per page.
    missing = _still_missing(db, novel_id, payload)
    if missing and stored:
        jobs.enqueue(
            db,
            "scrape",
            novel_id=novel_id,
            payload={
                "url": novel["url"],
                # The bare site id, as every dispatch must name it: the submit body carries
                # `sshuku@1.0.0`, and the guest looks its adapter up by id alone.
                "adapter": novel["adapter_id"] or (payload.adapter or "").partition("@")[0] or None,
                "mode": "chapters",
                "chapters": missing,
            },
        )
        # One row, both facts: *why* this visit ended (page cap or time budget, in the guest's own
        # words) and *what happens next*. "291 chapters missing" with no reason beside it reads like a
        # bug in the fetch, and the fetch was simply told to stop while it was being polite.
        stopped = str(payload.meta.get("visit_stopped") or "")
        db.event(
            "scrape",
            (f"{stopped}; " if stopped else "")
            + f"{len(missing)} of {len(payload.meta.get('chapters_list') or [])} listed chapter(s) still "
            "missing; next scrape queued, and it will wait out the site's pace before it runs",
            novel_id=novel_id,
        )
    elif missing:
        # This visit added nothing and the list still says there is more. Re-queueing would be a loop
        # with an hour between iterations, so the book waits for a person instead.
        db.event(
            "scrape",
            f"{len(missing)} chapter(s) still missing and this visit stored no text; nothing queued - "
            "either the site is holding back or its list is wrong",
            novel_id=novel_id,
        )

    return {
        "novel_id": novel_id,
        "chapters_new": created,
        "chapters_unchanged": updated,
        "chapters_stored": stored,
        "parked": parked,
        "anomalies": anomalies_seen,
        "bulk_sha256": bulk_digest,
        "queue": jobs.counts(db),
    }


def _still_missing(db: DB, novel_id: int, payload: ScrapePayload) -> list[int]:
    """Chapter numbers the site lists that this novel does not have yet.

    Only a `chapters` submit can be partial: a bulk submit arrives with the whole file, and the list
    it carries is the list that was just stored. The answer is ordered, because it doubles as the
    chapter list of the follow-up dispatch and a page fetch should walk the book forwards.
    """
    listed = payload.meta.get("chapters_list") or []
    if str(payload.mode) != "chapters" or not listed:
        return []
    have = {int(r["number"]) for r in repo.chapters_in_order(db, novel_id) if r["number"] is not None}
    out: list[int] = []
    for c in listed:
        n = c.get("number")
        if isinstance(n, int) and n not in have and n not in out:
            out.append(n)
    return out
