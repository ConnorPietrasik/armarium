"""Row helpers. Deliberately thin: SQL you can read, no ORM, no magic."""

from __future__ import annotations

import json
import random
import sqlite3
from dataclasses import dataclass
from urllib.parse import urlparse

from app.completion import completion
from app.db import DB, now
from app.quiet import OFF, QuietWindow

# --- novels ---------------------------------------------------------------


def site_id_of(adapter: object) -> str | None:
    """The site part of an adapter name: the guest reports `site@version`, the tables key on `site`."""
    return str(adapter or "").partition("@")[0].strip() or None


def create_novel(
    db: DB,
    url: str,
    *,
    title: str | None = None,
    author: str | None = None,
    source_lang: str = "zh",
    target_lang: str = "en",
    fix_rounds: int = 4,
    adapter_id: str | None = None,
    state: str = "queued",
) -> int:
    # The id is read back by url, never taken from `lastrowid`: that names the connection's last
    # insert of any table, and an ignored one leaves it pointing somewhere that is not this novel.
    db.write(
        "insert or ignore into novels(url, title, author, state, created_at, source_lang, target_lang, "
        "fix_rounds, adapter_id) values(?,?,?,?,?,?,?,?,?)",
        (url, title, author, state, now(), source_lang, target_lang, fix_rounds, site_id_of(adapter_id)),
    )
    row = db.conn.execute("select id from novels where url = ?", (url,)).fetchone()
    return int(row["id"])


SITE_PACE_JITTER = 0.25


def _next_allowed(at: float, gap_s: int) -> float:
    """When the next ask is allowed: the bound, plus noise, decided once and stored."""
    if gap_s <= 0:
        return at
    return at + gap_s * (1.0 + random.uniform(-SITE_PACE_JITTER, SITE_PACE_JITTER))


def release_site_wait(db: DB, url_or_host: str) -> bool:
    """Give a host back the bound it never spent."""
    host = site_host(url_or_host)
    if not host:
        return False
    db.write("update site_contacts set next_at = ? where host = ? and next_at > ?", (now(), host, now()))
    row = db.conn.execute("select next_at from site_contacts where host = ?", (host,)).fetchone()
    return row is not None and float(row["next_at"]) <= now() + 1.0


def site_wait_s(db: DB, host: str, gap_s: int, *, ts: float | None = None, quiet: QuietWindow = OFF) -> float:
    """Seconds until this site may be asked again. 0 means now: the quiet window and the owed gap, whichever outlasts the other."""
    gap_s = int(gap_s or 0)
    host = site_host(host)
    if not host:
        return 0.0
    at = float(ts if ts is not None else now())
    waits = []
    dark = quiet.wait_s(host, at)
    if dark > 0:
        waits.append(dark)
    if gap_s > 0:
        row = db.conn.execute("select last_at, next_at from site_contacts where host = ?", (host,)).fetchone()
        if row is not None:
            nxt = row["next_at"]
            owed = float(nxt) if nxt is not None else float(row["last_at"]) + gap_s
            waits.append(max(0.0, owed - at))
    return max(waits, default=0.0)


def claim_site(db: DB, host: str, gap_s: int, *, job_id: int | None = None, ts: float | None = None, quiet: QuietWindow) -> float:
    """Take this site's next slot, or say how long it is still owed — one transaction, so two
    workers cannot both see the slot free and both ask.

    `quiet` is said out loud rather than defaulted: a caller that skipped it would spend the
    window's slot without knowing there was a window.

    This is the ledger's only stamp: one claim is one ask, counted whether or not the request that
    follows ever leaves the box. A site in its dark period is refused before the write, so the window
    spends neither its slot nor the `last_at` a report reads as a contact.
    """
    host = site_host(host)
    gap_s = int(gap_s or 0)
    if not host:
        return 0.0
    at = float(ts) if ts is not None else now()
    dark = quiet.wait_s(host, at)
    if dark > 0:
        return dark
    if gap_s <= 0:
        return 0.0
    with db.write_transaction():
        row = db.conn.execute("select next_at from site_contacts where host = ?", (host,)).fetchone()
        if row is not None and row["next_at"] is not None and float(row["next_at"]) > at:
            return float(row["next_at"]) - at
        db.conn.execute(
            "insert into site_contacts(host, last_at, next_at, fetches, last_job_id) values(?,?,?,1,?) "
            "on conflict(host) do update set last_at = excluded.last_at, next_at = excluded.next_at, "
            "fetches = site_contacts.fetches + 1, last_job_id = excluded.last_job_id",
            (host, at, _next_allowed(at, gap_s), job_id),
        )
    return 0.0


def site_pace_report(db: DB, *, gap_s: int = 0, quiet: QuietWindow = OFF) -> list[dict]:
    """What the app last asked of each site, newest first - the ledger, for the operator."""
    rows = db.conn.execute("select * from site_contacts order by last_at desc limit 50").fetchall()
    out = []
    for r in rows:
        wait_s = site_wait_s(db, str(r["host"]), gap_s, quiet=quiet)
        out.append(
            {
                "host": r["host"],
                "last_at": float(r["last_at"]),
                "next_at": float(r["next_at"]) if r["next_at"] is not None else None,
                "fetches": int(r["fetches"]),
                "due_in_s": round(wait_s),
                "due": wait_s <= 0,
            }
        )
    return out


def site_host(value: str) -> str:
    """The netloc a URL asks for, lower case, and nothing else."""
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parsed = urlparse(text if "//" in text else f"//{text}")
    except ValueError:
        return ""
    try:
        return (parsed.hostname or "").lower()
    except ValueError:
        return ""


def get_novel(db: DB, novel_id: int) -> sqlite3.Row | None:
    return db.conn.execute("select * from novels where id = ?", (novel_id,)).fetchone()


def set_novel_state(
    db: DB,
    novel_id: int,
    state: str,
    *,
    error: str | None = None,
    progress: str | None = None,
    clear_error: bool = False,
) -> None:
    """Move the novel's row to `state`, optionally stamping a reason and a progress line."""
    db.write(
        "update novels set state = ?, error = case when ? then null else coalesce(?, error) end, "
        "progress = coalesce(?, progress) where id = ?",
        (state, 1 if clear_error else 0, error, progress, novel_id),
    )


def set_novel_archived(db: DB, novel_id: int, archived: bool) -> bool:
    """Take a novel off the shelf, or put it back. Returns False when there is no such novel."""
    if db.conn.execute("select 1 from novels where id = ?", (novel_id,)).fetchone() is None:
        return False
    db.write("update novels set archived = ? where id = ?", (1 if archived else 0, novel_id))
    return True


def set_novel_complete(db: DB, novel_id: int, complete: bool) -> bool:
    """Set the derived verdict by hand: the operator's override of a status the matcher read.
    Returns False when there is no such novel."""
    if db.conn.execute("select 1 from novels where id = ?", (novel_id,)).fetchone() is None:
        return False
    db.write("update novels set complete = ? where id = ?", (1 if complete else 0, novel_id))
    return True


def is_completed(status: str | None, complete: bool | None = None) -> int | None:
    """The verdict to store: the status words settle it when they say anything, `complete` answers for
    a status that says nothing, and None when neither does — so a verdict already stored survives.
    """
    said = completion(status)
    if said is not None:
        return int(said)
    return None if complete is None else int(bool(complete))


def set_novel_meta(
    db: DB,
    novel_id: int,
    *,
    title: str | None = None,
    author: str | None = None,
    synopsis: str | None = None,
    status: str | None = None,
    complete: bool | None = None,
) -> None:
    db.write(
        "update novels set title = coalesce(?, title), author = coalesce(?, author), "
        "synopsis = coalesce(?, synopsis), "
        "status = coalesce(?, status), complete = coalesce(?, complete) where id = ?",
        (
            title,
            author,
            synopsis,
            status,
            (None if complete is None else int(bool(complete))),
            novel_id,
        ),
    )


def novel_progress(db: DB, novel_id: int) -> dict:
    rows = db.conn.execute("select state, count(*) n from chapters where novel_id = ? group by state", (novel_id,)).fetchall()
    out = {r["state"]: r["n"] for r in rows}
    out["total"] = sum(out.values())
    return out


def mark_seen(db: DB, novel_id: int) -> int:
    """Say this novel has been looked at as far as its newest chapter. 0 when there are none yet."""
    newest = db.conn.execute("select max(id) newest from chapters where novel_id = ?", (novel_id,)).fetchone()["newest"]
    seen = int(newest) if newest is not None else 0
    db.write("update novels set seen_chapter_id = ? where id = ?", (seen, novel_id))
    return seen


def new_chapters(db: DB, novel_id: int) -> int:
    """Chapters that arrived since this novel was last looked at.

    Chapter ids grow with arrival and a re-probe upserts rather than re-inserts, so the id alone says
    what is new. A novel never looked at has nothing to be new against, so it reports none.
    """
    row = db.conn.execute(
        "select count(*) n from chapters c join novels v on v.id = c.novel_id "
        "where c.novel_id = ? and v.seen_chapter_id is not null and c.id > v.seen_chapter_id",
        (novel_id,),
    ).fetchone()
    return int(row["n"])


# --- chapters + revisions -------------------------------------------------


def upsert_chapter(
    db: DB,
    novel_id: int,
    *,
    number: int | None,
    title: str | None,
    url: str | None = None,
    kind: str = "chapter",
    adapter_id: str | None = None,
) -> tuple[int, bool]:
    """Idempotent on (novel_id, number, kind): re-probing a novel never duplicates or re-opens a finished chapter."""
    row = db.conn.execute("select * from chapters where novel_id = ? and number is ? and kind = ?", (novel_id, number, kind)).fetchone()
    if row:
        db.write("update chapters set title = ?, url = ? where id = ?", (title, url, row["id"]))
        return int(row["id"]), False
    return db.insert(
        "insert into chapters(novel_id, number, kind, title, url, state, adapter_id) values(?,?,?,?,?,'discovered',?)",
        (novel_id, number, kind, title, url, site_id_of(adapter_id)),
    ), True


def set_chapter_state(db: DB, chapter_id: int, state: str, reason: str | None = None) -> None:
    db.write("update chapters set state = ?, failure_reason = ? where id = ?", (state, reason, chapter_id))


def get_chapter(db: DB, chapter_id: int) -> sqlite3.Row | None:
    return db.conn.execute("select * from chapters where id = ?", (chapter_id,)).fetchone()


# --- metadata translations ---------------------------------------------------


def metadata_translation(db: DB, novel_id: int, chapter_id: int, field: str) -> sqlite3.Row | None:
    """One translated metadata field. `chapter_id` 0 is the novel itself."""
    return db.conn.execute(
        "select * from metadata_translations where novel_id = ? and chapter_id = ? and field = ?",
        (int(novel_id), int(chapter_id), field),
    ).fetchone()


def set_metadata_translation(db: DB, novel_id: int, chapter_id: int, field: str, *, target_text: str) -> None:
    db.write(
        "insert into metadata_translations(novel_id, chapter_id, field, target_text) values(?,?,?,?) "
        "on conflict(novel_id, chapter_id, field) do update set target_text = excluded.target_text",
        (int(novel_id), int(chapter_id), field, target_text),
    )


def delete_metadata_translation(db: DB, novel_id: int, chapter_id: int, field: str) -> int:
    """Drop one stored translation. Returns how many rows went (0 or 1)."""
    return db.changed(
        "delete from metadata_translations where novel_id = ? and chapter_id = ? and field = ?",
        (int(novel_id), int(chapter_id), field),
    )


def chapters_in_order(db: DB, novel_id: int, states: tuple[str, ...] | None = None) -> list[sqlite3.Row]:
    if states:
        marks = ",".join("?" for _ in states)
        return list(
            db.conn.execute(
                f"select * from chapters where novel_id = ? and state in ({marks}) order by (number is null), number, id",
                (novel_id, *states),
            )
        )
    return list(db.conn.execute("select * from chapters where novel_id = ? order by (number is null), number, id", (novel_id,)))


def add_revision(
    db: DB,
    chapter_id: int,
    *,
    raw_html_path: str | None,
    extracted_text_path: str | None,
    content_hash: str,
    fetch_metadata: dict,
    adapter_version: str | None,
) -> int:
    row = db.conn.execute(
        "select id from chapter_revisions where chapter_id = ? and content_hash = ?",
        (chapter_id, content_hash),
    ).fetchone()
    if row:
        return int(row["id"])
    return db.insert(
        "insert into chapter_revisions(chapter_id, created_at, raw_html_path, extracted_text_path, "
        "content_hash, fetch_metadata_json, adapter_version) values(?,?,?,?,?,?,?)",
        (
            chapter_id,
            now(),
            raw_html_path,
            extracted_text_path,
            content_hash,
            json.dumps(fetch_metadata, ensure_ascii=False),
            adapter_version,
        ),
    )


def set_current_revision(db: DB, chapter_id: int, revision_id: int, *, content_hash: str, word_count: int) -> None:
    db.write(
        "update chapters set current_revision = ?, content_hash = ?, word_count = ? where id = ?",
        (revision_id, content_hash, word_count, chapter_id),
    )


def get_revision(db: DB, revision_id: int) -> sqlite3.Row | None:
    return db.conn.execute("select * from chapter_revisions where id = ?", (revision_id,)).fetchone()


# --- translations / annotations / findings --------------------------------


def add_translation(
    db: DB,
    chapter_id: int,
    revision_id: int,
    *,
    model: str,
    prompt_version: str,
    target_path: str,
    status: str = "candidate",
    fix_rounds_used: int = 0,
    completeness_ratio: float | None = None,
) -> int:
    return db.insert(
        "insert into translations(chapter_id, revision_id, created_at, model, prompt_version, "
        "target_path, completeness_ratio, fix_rounds_used, status) values(?,?,?,?,?,?,?,?,?)",
        (
            chapter_id,
            revision_id,
            now(),
            model,
            prompt_version,
            target_path,
            completeness_ratio,
            fix_rounds_used,
            status,
        ),
    )


def copy_tokens(db: DB, from_translation_id: int, to_translation_id: int) -> None:
    """Carry a candidate's token counts onto the object it is re-rendered from."""
    db.write(
        "update translations set tokens_in = (select tokens_in from translations where id = ?), "
        "tokens_out = (select tokens_out from translations where id = ?) where id = ?",
        (from_translation_id, from_translation_id, to_translation_id),
    )


def set_current_translation(db: DB, chapter_id: int, translation_id: int, verdict: dict | None = None) -> None:
    db.write("update chapters set current_translation = ? where id = ?", (translation_id, chapter_id))
    if verdict is not None:
        db.write(
            "update translations set reviewer_verdict_json = ? where id = ?",
            (json.dumps(verdict, ensure_ascii=False), translation_id),
        )


def get_translation(db: DB, translation_id: int) -> sqlite3.Row | None:
    return db.conn.execute("select * from translations where id = ?", (translation_id,)).fetchone()


def set_translation_status(db: DB, translation_id: int, status: str, verdict: dict | None = None) -> None:
    if verdict is None:
        db.write("update translations set status = ? where id = ?", (status, translation_id))
    else:
        db.write(
            "update translations set status = ?, reviewer_verdict_json = ? where id = ?",
            (status, json.dumps(verdict, ensure_ascii=False), translation_id),
        )


def set_translation_tokens(db: DB, translation_id: int, tokens_in: int, tokens_out: int) -> None:
    """What this candidate cost to get to where it is. A counter to read, never a cap."""
    db.write(
        "update translations set tokens_in = ?, tokens_out = ? where id = ?",
        (tokens_in, tokens_out, translation_id),
    )


def add_annotations(db: DB, translation_id: int, anns: list[dict]) -> int:
    rows = [(translation_id, a["span_start"], a["span_end"], a["kind"], a.get("note", "")) for a in anns]
    db.write_many("insert into annotations(translation_id, span_start, span_end, kind, note) values(?,?,?,?,?)", rows)
    return len(rows)


def annotations_for(db: DB, translation_id: int) -> list[sqlite3.Row]:
    return list(db.conn.execute("select * from annotations where translation_id = ? order by span_start", (translation_id,)))


# --- agent runs ------------------------------------------------------------------------


def record_agent_dispatch(
    db: DB,
    *,
    job_id: str,
    role: str,
    novel_id: int | None,
    chapter_id: int | None,
    revision_id: int | None,
    library_digest: str,
    job_path: str,
    queue_job_id: int | None = None,
) -> None:
    db.write(
        "insert or replace into agent_runs(job_id, role, novel_id, chapter_id, revision_id, "
        "library_digest, job_path, queue_job_id, state, dispatched_at) values(?,?,?,?,?,?,?,?,'dispatched',?)",
        (job_id, role, novel_id, chapter_id, revision_id, library_digest, job_path, queue_job_id, now()),
    )


def get_agent_run(db: DB, job_id: str) -> dict | None:
    """One run, decoded, as a dict."""
    row = db.conn.execute("select * from agent_runs where job_id = ?", (job_id,)).fetchone()
    if row is None:
        return None
    d = dict(row)
    for key in ("files_json", "problems_json", "directives_json"):
        d[key[: -len("_json")]] = json.loads(d.pop(key) or "[]")
    return d


def finish_agent_run(
    db: DB,
    job_id: str,
    *,
    state: str,
    reason: str = "",
    events_path: str = "",
    translation_id: int | None = None,
    files: list[str] | None = None,
    problems: list[dict] | None = None,
    directives: list[dict] | None = None,
    usage: dict | None = None,
) -> None:
    u = usage or {}
    db.write(
        "update agent_runs set state = ?, reason = ?, events_path = coalesce(?, events_path), "
        "translation_id = coalesce(?, translation_id), files_json = ?, problems_json = ?, "
        "directives_json = ?, tokens_in = ?, tokens_out = ?, reasoning_tokens = ?, finished_at = ? "
        "where job_id = ?",
        (
            state,
            reason,
            events_path or None,
            translation_id,
            json.dumps(files or [], ensure_ascii=False),
            json.dumps(problems or [], ensure_ascii=False),
            json.dumps(directives or [], ensure_ascii=False),
            int(u.get("tokens_in") or 0),
            int(u.get("tokens_out") or 0),
            int(u.get("reasoning_tokens") or 0),
            now(),
            job_id,
        ),
    )


def close_dispatched_before(db: DB, cutoff: float, *, reason: str, ts: float) -> list[dict]:
    """Close every run still `dispatched` or `running` before `cutoff`, and answer with the ones that went.

    The state move is conditional and inside one transaction: a guest that posted back between the
    read and the write keeps its `done` row, and only what this actually closed is handed back to
    the queue by the caller.
    """
    out: list[dict] = []
    with db.write_transaction():
        rows = db.conn.execute(
            "select * from agent_runs where state in ('dispatched', 'running') and dispatched_at < ?", (cutoff,)
        ).fetchall()
        for row in rows:
            n = db.changed(
                "update agent_runs set state = 'timeout', reason = ?, finished_at = ? where job_id = ? "
                "and state in ('dispatched', 'running')",
                (reason, ts, row["job_id"]),
            )
            if n == 1:
                out.append(dict(row))
    return out


def agent_runs(db: DB, novel_id: int | None = None, *, limit: int = 50) -> list[dict]:
    sql = "select * from agent_runs"
    args: list = []
    if novel_id is not None:
        sql += " where novel_id = ?"
        args.append(novel_id)
    sql += " order by dispatched_at desc limit ?"
    args.append(limit)
    out = []
    for row in db.conn.execute(sql, args):
        d = dict(row)
        for key in ("files_json", "problems_json", "directives_json"):
            d[key[: -len("_json")]] = json.loads(d.pop(key) or "[]")
        out.append(d)
    return out


def chapter_agent_runs(db: DB, chapter_id: int, *, limit: int = 40) -> list[dict]:
    """Every run this chapter has had, newest first, JSON columns parsed — the rows themselves."""
    rows = db.conn.execute(
        "select * from agent_runs where chapter_id = ? order by dispatched_at desc limit ?",
        (chapter_id, limit),
    ).fetchall()
    out = []
    for row in rows:
        d = dict(row)
        for key in ("files_json", "problems_json", "directives_json"):
            d[key[: -len("_json")]] = json.loads(d.pop(key) or "[]")
        out.append(d)
    return out


def runs_in_flight(db: DB, within_s: float) -> list[dict]:
    """Agent runs the box may still be working on, newest first."""
    rows = db.conn.execute(
        "select * from agent_runs where state = 'dispatched' and dispatched_at >= ? order by dispatched_at desc",
        (now() - within_s,),
    ).fetchall()
    return [dict(r) for r in rows]


def latest_agent_run_for_novel(db: DB, novel_id: int, role: str) -> dict | None:
    """The newest run of this role for this novel, whatever chapter it was about — or none."""
    row = db.conn.execute(
        "select * from agent_runs where novel_id = ? and role = ? order by dispatched_at desc limit 1",
        (novel_id, role),
    ).fetchone()
    if row is None:
        return None
    d = dict(row)
    for key in ("files_json", "problems_json", "directives_json"):
        d[key[: -len("_json")]] = json.loads(d.pop(key) or "[]")
    return d


def latest_agent_run(db: DB, chapter_id: int, role: str) -> dict | None:
    """The newest run of this role on this chapter, decoded and as a dict."""
    row = db.conn.execute(
        "select * from agent_runs where chapter_id = ? and role = ? order by dispatched_at desc limit 1",
        (chapter_id, role),
    ).fetchone()
    if row is None:
        return None
    d = dict(row)
    for key in ("files_json", "problems_json", "directives_json"):
        d[key[: -len("_json")]] = json.loads(d.pop(key) or "[]")
    return d


def add_findings(db: DB, translation_id: int, iteration: int, findings: list[dict]) -> int:
    rows = [
        (
            translation_id,
            iteration,
            f["severity"],
            f["kind"],
            f.get("span_start"),
            f.get("span_end"),
            f.get("detail", ""),
        )
        for f in findings
    ]
    db.write_many(
        "insert into review_findings(translation_id, iteration, severity, kind, span_start, span_end, detail) values(?,?,?,?,?,?,?)",
        rows,
    )
    return len(rows)


def findings_for(db: DB, translation_id: int, iteration: int | None = None, unresolved_only: bool = False) -> list[sqlite3.Row]:
    q = "select * from review_findings where translation_id = ?"
    args: list = [translation_id]
    if iteration is not None:
        q += " and iteration = ?"
        args.append(iteration)
    if unresolved_only:
        q += " and resolved = 0"
    return list(db.conn.execute(q + " order by iteration, id", tuple(args)))


def resolve_findings(db: DB, translation_id: int, iteration: int) -> None:
    db.write(
        "update review_findings set resolved = 1 where translation_id = ? and iteration = ?",
        (translation_id, iteration),
    )


# --- the library: where a novel's files live ------------------------------


def set_novel_library(db: DB, novel_id: int, path: str) -> None:
    db.write("update novels set library_path = ? where id = ?", (path, int(novel_id)))


def novel_library(db: DB, novel_id: int) -> str:
    row = db.conn.execute("select library_path from novels where id = ?", (int(novel_id),)).fetchone()
    return str((row and row["library_path"]) or "")


# --- adapters -------------------------------------------------------------


def adapter_rows(db: DB) -> list[sqlite3.Row]:
    return list(db.conn.execute("select * from adapters order by site_id, created_at"))


def active_adapter(db: DB, site_id: str) -> sqlite3.Row | None:
    site_id = site_id_of(site_id)
    if site_id is None:
        return None
    return db.conn.execute(
        "select * from adapters where site_id = ? and state = 'active' order by created_at desc limit 1",
        (site_id,),
    ).fetchone()


def set_adapter_state(db: DB, site_id: str, state: str) -> int:
    site_id = site_id_of(site_id)
    if site_id is None:
        return 0
    return db.changed("update adapters set state = ? where site_id = ? and state = 'active'", (state, site_id))


def adapter_row(db: DB, site_id: str) -> sqlite3.Row | None:
    """The site's one adapter: the version in service, or the one taken out of service."""
    site_id = site_id_of(site_id)
    if site_id is None:
        return None
    return db.conn.execute("select * from adapters where site_id = ?", (site_id,)).fetchone()


def adapter_for_host(db: DB, host: str) -> sqlite3.Row | None:
    """The one adapter row whose hosts cover this host, subdomains included.

    An adapter in service wins over one taken out of service, so a quarantined narrow row does not
    close a host a broader in-service row still reads. Hosts compare case-insensitively, and within
    each the most specific (longest) declared host wins, so a narrower row is not shadowed.
    """
    host = (host or "").lower()
    if not host:
        return None
    best: sqlite3.Row | None = None
    best_len = -1
    closed: sqlite3.Row | None = None
    closed_len = -1
    for row in adapter_rows(db):
        try:
            hosts = [str(h).lower().lstrip(".") for h in json.loads(row["hosts_json"] or "[]")]
        except ValueError:
            continue
        covering = [h for h in hosts if host == h or host.endswith("." + h)]
        if not covering:
            continue
        longest = max(map(len, covering))
        if str(row["state"]) != "active":
            if longest > closed_len:
                closed, closed_len = row, longest
        elif longest > best_len:
            best, best_len = row, longest
    return best if best is not None else closed


def adapter_path_held(db: DB, path: str) -> bool:
    """True while some row still points at this store object: the store is content-addressed, so a second site can hold the same one."""
    return db.conn.execute("select 1 from adapters where diff_path = ? limit 1", (path,)).fetchone() is not None


def novels_on_adapter(db: DB, site_id: str) -> int:
    """How many novels are recorded against this site."""
    site_id = site_id_of(site_id)
    if site_id is None:
        return 0
    row = db.conn.execute("select count(*) from novels where adapter_id = ?", (site_id,)).fetchone()
    return int(row[0] or 0)


def record_adapter(
    db: DB,
    site_id: str,
    adapter_version: str,
    *,
    hosts: tuple[str, ...] = (),
    state: str = "active",
    source: str = "manual",
    pi_session_id: str | None = None,
    model: str | None = None,
    diff_path: str | None = None,
) -> tuple[int, str | None]:
    """The site's one row: the version it held is deleted and this one takes its place.

    Returns the row id and the store object the replaced row pointed at, if there was one.
    """
    site_id = site_id_of(site_id)
    if site_id is None:
        raise ValueError("adapter needs a site id")
    with db.write_transaction():
        held = adapter_row(db, site_id)
        replaced = str(held["diff_path"] or "") if held else ""
        if held is not None:
            db.changed("delete from adapters where id = ?", (int(held["id"]),))
        row_id = db.insert(
            "insert into adapters(site_id, adapter_version, hosts_json, state, source, pi_session_id, "
            "model, created_at, diff_path) values(?,?,?,?,?,?,?,?,?)",
            (
                site_id,
                adapter_version,
                json.dumps(list(hosts)),
                state,
                source,
                pi_session_id,
                model,
                now(),
                diff_path,
            ),
        )
        return int(row_id), replaced or None


def set_novel_adapter(db: DB, novel_id: int, site_id: str) -> None:
    """Record which adapter owns this novel, on the novel."""
    db.write("update novels set adapter_id = ? where id = ?", (site_id_of(site_id), novel_id))


# --- misc ----------------------------------------------------------------


@dataclass
class NovelRow:
    id: int
    state: str
    title: str | None

    @classmethod
    def of(cls, row: sqlite3.Row) -> NovelRow:
        return cls(int(row["id"]), str(row["state"]), row["title"])
