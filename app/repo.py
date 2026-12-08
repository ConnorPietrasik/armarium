"""Row helpers. Deliberately thin: SQL you can read, no ORM, no magic.

Revisions and translations are immutable; "current" is a pointer column on the chapter.
That is what makes "rename this name everywhere later" cheap and a bad translation
recoverable.
"""

from __future__ import annotations

import hashlib
import json
import random
import sqlite3
from dataclasses import dataclass
from urllib.parse import urlparse

from app.db import DB, now

# --- novels ---------------------------------------------------------------


def create_novel(
    db: DB,
    url: str,
    *,
    title: str | None = None,
    author: str | None = None,
    source_lang: str = "zh",
    target_lang: str = "en",
    politeness_tier: str = "safe",
    fix_rounds: int = 4,
    adapter_id: str | None = None,
    state: str = "queued",
) -> int:
    created = db.insert(
        "insert or ignore into novels(url, title, author, state, created_at, source_lang, target_lang, "
        "politeness_tier, fix_rounds, adapter_id) values(?,?,?,?,?,?,?,?,?,?)",
        (url, title, author, state, now(), source_lang, target_lang, politeness_tier, fix_rounds, adapter_id),
    )
    if created:
        return created
    row = db.conn.execute("select id from novels where url = ?", (url,)).fetchone()
    return int(row["id"])


SITE_PACE_JITTER = 0.25


def _next_allowed(at: float, gap_s: int) -> float:
    """When the next ask is allowed: the bound, plus noise, decided once and stored.

    Two reasons this is computed at the moment of the contact instead of every time somebody asks how
    long is left. A wait that is re-drawn on every read is a moving goalpost - the operations table
    would change under the operator's eyes, and a job whose `not_before` had passed could be pushed back
    to waiting by a fresh draw, which is a queue that never drains while reporting that it is paced. And
    a request every 240 seconds exactly is the signature a site looks for; noise costs nothing and makes
    the crawl look like a reader.
    """
    if gap_s <= 0:
        return at
    return at + gap_s * (1.0 + random.uniform(-SITE_PACE_JITTER, SITE_PACE_JITTER))


def site_last_contact(db: DB, host: str) -> float | None:
    """When the guest was last told to fetch `host`, or None if it never has."""
    host = site_host(host)
    if not host:
        return None
    row = db.conn.execute("select last_at from site_contacts where host = ?", (host,)).fetchone()
    return float(row["last_at"]) if row else None


def release_site_wait(db: DB, url_or_host: str) -> bool:
    """Give a host back the bound it never spent.

    The ledger is written *before* the dispatch, deliberately: a scrape that dies halfway still woke the
    site, and a ledger that counts only successes lets a broken integration retry a site at the rate of its
    failures. But a refusal from the scraper box (400/401/422) is a different fact — no request ever left
    it, because the adapter was not loaded or the payload was wrong. Making the operator wait out a bug on
    our own machine teaches them the pace table is decorative, so the wait is given back. The fetch count
    stays: the app did decide to ask, and the history of that decision is what the operations view shows.
    """
    host = site_host(url_or_host)
    if not host:
        return False
    db.write("update site_contacts set next_at = ? where host = ? and next_at > ?", (now(), host, now()))
    row = db.conn.execute("select next_at from site_contacts where host = ?", (host,)).fetchone()
    return row is not None and float(row["next_at"]) <= now() + 1.0


def note_site_contact(
    db: DB, host: str, *, job_id: int | None = None, gap_s: int = 0, ts: float | None = None
) -> None:
    """Record that we are about to ask this site for something.

    Called *before* the request, not after it: a scrape that dies halfway still woke the site, and a
    ledger that only counts successes is a ledger that lets a failing integration retry forever at the
    rate of its failures, which is the exact opposite of what a pace bound is for.
    """
    host = site_host(host)
    if not host:
        return
    at = float(ts if ts is not None else now())
    db.write(
        "insert into site_contacts(host, last_at, next_at, fetches, last_job_id) values(?,?,?,1,?) "
        "on conflict(host) do update set last_at = excluded.last_at, next_at = excluded.next_at, "
        "fetches = site_contacts.fetches + 1, last_job_id = excluded.last_job_id",
        (host, at, _next_allowed(at, int(gap_s or 0)), job_id),
    )


def site_wait_s(db: DB, host: str, gap_s: int, *, ts: float | None = None) -> float:
    """Seconds until this site may be asked again. 0 means now."""
    gap_s = int(gap_s or 0)
    if gap_s <= 0:
        return 0.0
    host = site_host(host)
    if not host:
        return 0.0
    row = db.conn.execute("select last_at, next_at from site_contacts where host = ?", (host,)).fetchone()
    if row is None:
        return 0.0
    at = float(ts if ts is not None else now())
    nxt = row["next_at"]
    if nxt is None:
        # A row written before `next_at` existed (a dev database that has not been migrated yet): the
        # unbounced bound is still a bound, so fall back to it rather than letting old rows be due now.
        return max(0.0, float(row["last_at"]) + gap_s - at)
    return max(0.0, float(nxt) - at)


def site_pace_report(db: DB, *, gap_s: int = 0) -> list[dict]:
    """What the app last asked of each site, newest first - the ledger, for the operator.

    `gap_s` comes from the caller (the setting) rather than being read here, so the report and the
    gate that decide the same job cannot disagree about what "due" means.
    """
    rows = db.conn.execute("select * from site_contacts order by last_at desc limit 50").fetchall()
    out = []
    for r in rows:
        wait_s = site_wait_s(db, str(r["host"]), gap_s)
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
    """The netloc a URL asks for, lower case, and nothing else.

    The *site* is what the bound is about, and a site is a host: two URLs on one host are one site
    being asked twice. Credentials and ports are dropped because neither changes whose server answers.
    """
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
    db: DB, novel_id: int, state: str, *, error: str | None = None, progress: str | None = None
) -> None:
    db.write(
        "update novels set state = ?, error = coalesce(?, error), progress = coalesce(?, progress) where id = ?",
        (state, error, progress, novel_id),
    )


# The site's own vocabulary for "this is finished". A completed novel is scraped once and
# never re-polled: there is nothing new to fetch, and re-fetching is how you get blocked.
COMPLETED_STATUSES = ("已完结", "完结", "完本", "已完成", "completed", "finished")


def is_completed(status: str | None, complete: bool | None = None) -> int:
    if complete is not None:
        return int(bool(complete))
    text = (status or "").strip().lower()
    return int(any(word in text for word in COMPLETED_STATUSES))


def set_novel_meta(
    db: DB,
    novel_id: int,
    *,
    title: str | None = None,
    author: str | None = None,
    synopsis: str | None = None,
    cover_path: str | None = None,
    status: str | None = None,
    complete: bool | None = None,
) -> None:
    db.write(
        "update novels set title = coalesce(?, title), author = coalesce(?, author), "
        "synopsis = coalesce(?, synopsis), cover_path = coalesce(?, cover_path), "
        "status = coalesce(?, status), complete = coalesce(?, complete) where id = ?",
        (
            title,
            author,
            synopsis,
            cover_path,
            status,
            (None if complete is None else int(bool(complete))),
            novel_id,
        ),
    )


def add_tokens(db: DB, novel_id: int, tokens_in: int, tokens_out: int) -> None:
    """Counters only — nothing in this app throttles on them."""
    db.write(
        "update novels set tokens_in = tokens_in + ?, tokens_out = tokens_out + ? where id = ?",
        (tokens_in, tokens_out, novel_id),
    )


def novel_progress(db: DB, novel_id: int) -> dict:
    rows = db.conn.execute(
        "select state, count(*) n from chapters where novel_id = ? group by state", (novel_id,)
    ).fetchall()
    out = {r["state"]: r["n"] for r in rows}
    out["total"] = sum(out.values())
    return out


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
    """Idempotent on (novel_id, number, kind): re-probing a novel never duplicates or
    re-opens a finished chapter."""
    row = db.conn.execute(
        "select * from chapters where novel_id = ? and number is ? and kind = ?", (novel_id, number, kind)
    ).fetchone()
    if row:
        db.write("update chapters set title = ?, url = ? where id = ?", (title, url, row["id"]))
        return int(row["id"]), False
    # `db.insert` commits here: a chapter discovered by the worker must be visible to the API's
    # thread the moment this returns, and the tuple is the answer to "did this probe open anything?"
    return db.insert(
        "insert into chapters(novel_id, number, kind, title, url, state, adapter_id) "
        "values(?,?,?,?,?,'discovered',?)",
        (novel_id, number, kind, title, url, adapter_id),
    ), True


def set_chapter_state(db: DB, chapter_id: int, state: str, reason: str | None = None) -> None:
    db.write("update chapters set state = ?, failure_reason = ? where id = ?", (state, reason, chapter_id))


def get_chapter(db: DB, chapter_id: int) -> sqlite3.Row | None:
    return db.conn.execute("select * from chapters where id = ?", (chapter_id,)).fetchone()


def chapters_in_order(db: DB, novel_id: int, states: tuple[str, ...] | None = None) -> list[sqlite3.Row]:
    if states:
        marks = ",".join("?" for _ in states)
        return list(
            db.conn.execute(
                f"select * from chapters where novel_id = ? and state in ({marks}) "
                "order by (number is null), number, id",
                (novel_id, *states),
            )
        )
    return list(
        db.conn.execute(
            "select * from chapters where novel_id = ? order by (number is null), number, id", (novel_id,)
        )
    )


def next_unfinished(db: DB, novel_id: int) -> sqlite3.Row | None:
    """Reading order, always lowest unfinished chapter number first."""
    return db.conn.execute(
        "select * from chapters where novel_id = ? and state not in ('final','rejected') "
        "and number is not null order by number limit 1",
        (novel_id,),
    ).fetchone()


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
    # Same content scraped twice is the same revision, and a new one commits on its own.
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


def set_current_revision(
    db: DB, chapter_id: int, revision_id: int, *, content_hash: str, word_count: int
) -> None:
    db.write(
        "update chapters set current_revision = ?, content_hash = ?, word_count = ? where id = ?",
        (revision_id, content_hash, word_count, chapter_id),
    )


def get_revision(db: DB, revision_id: int) -> sqlite3.Row | None:
    return db.conn.execute("select * from chapter_revisions where id = ?", (revision_id,)).fetchone()


def duplicate_hashes(db: DB, novel_id: int) -> list[sqlite3.Row]:
    return list(
        db.conn.execute(
            "select content_hash, count(*) n, group_concat(id) ids from chapters "
            "where novel_id = ? and content_hash is not null group by content_hash having n > 1",
            (novel_id,),
        )
    )


# --- translations / annotations / findings --------------------------------


def add_translation(
    db: DB,
    chapter_id: int,
    revision_id: int,
    *,
    model: str,
    prompt_version: str,
    glossary_version: int | None,
    target_path: str,
    status: str = "candidate",
    fix_rounds_used: int = 0,
    completeness_ratio: float | None = None,
) -> int:
    return db.insert(
        "insert into translations(chapter_id, revision_id, created_at, model, prompt_version, glossary_version, "
        "target_path, completeness_ratio, fix_rounds_used, status) values(?,?,?,?,?,?,?,?,?,?)",
        (
            chapter_id,
            revision_id,
            now(),
            model,
            prompt_version,
            glossary_version,
            target_path,
            completeness_ratio,
            fix_rounds_used,
            status,
        ),
    )


def set_current_translation(
    db: DB, chapter_id: int, translation_id: int, verdict: dict | None = None
) -> None:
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
    db.write_many(
        "insert into annotations(translation_id, span_start, span_end, kind, note) values(?,?,?,?,?)", rows
    )
    return len(rows)


def annotations_for(db: DB, translation_id: int) -> list[sqlite3.Row]:
    return list(
        db.conn.execute(
            "select * from annotations where translation_id = ? order by span_start", (translation_id,)
        )
    )


# --- agent runs ------------------------------------------------------------------------
# An agent run is the only kind of work in this system whose input is not reproducible from the
# database: a `pi` run reads whichever library files exist at that moment, and then the library
# moves on. So the run keeps its own row — what was dispatched, what came back, what the contract
# refused and why — beside the pointers it moved.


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
    """Record the dispatch. `insert or replace` because the same chapter dispatched twice is the same
    job: the id is a hash of the files, and a second run is a retry of the first, not a new job.

    `queue_job_id` is what lets the *answer* close the queue row. A dispatch is not a finished job —
    the worker is free the moment the guest accepts it — so without this pointer the row would go back
    to `ready` and the translator would run again, and again, until something failed the contract.
    """
    db.write(
        "insert or replace into agent_runs(job_id, role, novel_id, chapter_id, revision_id, "
        "library_digest, job_path, queue_job_id, state, dispatched_at) values(?,?,?,?,?,?,?,?,'dispatched',?)",
        (job_id, role, novel_id, chapter_id, revision_id, library_digest, job_path, queue_job_id, now()),
    )


def get_agent_run(db: DB, job_id: str) -> dict | None:
    """One run, decoded, as a dict.

    A dict and not a `sqlite3.Row` because the callers are the submit listener and the operations
    view, both of which read *optional* columns: a guest may answer a run whose novel is not recorded,
    and `row.get("novel_id")` on a Row raises `AttributeError` — a `None` that arrives as a 500.
    """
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
            reason[:500],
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


def runs_in_flight(db: DB, within_s: float) -> list[dict]:
    """Agent runs the box may still be working on, newest first.

    `within_s` bounds the list: a run that has been silent for longer than the agent timeout is not
    in flight, it is lost, and counting it would let one dead guest block the queue forever.
    """
    rows = db.conn.execute(
        "select * from agent_runs where state = 'dispatched' and dispatched_at >= ? "
        "order by dispatched_at desc",
        (now() - within_s,),
    ).fetchall()
    return [dict(r) for r in rows]


def latest_agent_run_for_novel(db: DB, novel_id: int, role: str) -> dict | None:
    """The newest run of this role for this novel, whatever chapter it was about — or none.

    The adapter roles have no chapter: a drafted adapter belongs to a host, and the novel row is what
    carries the URL that led there. Chapter-keyed guards cannot see those runs at all, which would let
    the worker dispatch the same draft twice and pay for it twice. Same decoding as
    `latest_agent_run`, for the same reason.
    """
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
    """The newest run of this role on this chapter, decoded and as a dict.

    `dict` for the same reason as `get_agent_run`: the callers read optional columns, and a
    `sqlite3.Row` has no `.get()`."""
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
        "insert into review_findings(translation_id, iteration, severity, kind, span_start, span_end, detail) "
        "values(?,?,?,?,?,?,?)",
        rows,
    )
    return len(rows)


def findings_for(
    db: DB, translation_id: int, iteration: int | None = None, unresolved_only: bool = False
) -> list[sqlite3.Row]:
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


# --- glossary -------------------------------------------------------------


def set_novel_library(db: DB, novel_id: int, path: str) -> None:
    """Record where a novel's markdown library lives. The database owns this path, not the
    directory name: a novel gets renamed, the library does not move."""
    db.write("update novels set library_path = ? where id = ?", (path, int(novel_id)))


def novel_library(db: DB, novel_id: int) -> str:
    row = db.conn.execute("select library_path from novels where id = ?", (int(novel_id),)).fetchone()
    return str((row and row["library_path"]) or "")


def glossary_rows(db: DB, novel_id: int) -> list[sqlite3.Row]:
    return list(db.conn.execute("select * from glossary where novel_id = ? order by term", (novel_id,)))


def glossary_version(db: DB, novel_id: int) -> int:
    row = db.conn.execute(
        "select coalesce(max(glossary_version), 0) v from glossary where novel_id = ?", (novel_id,)
    ).fetchone()
    return int(row["v"])


def upsert_glossary(
    db: DB,
    novel_id: int,
    term: str,
    *,
    target: str | None = None,
    aliases: list[str] | None = None,
    gender: str | None = None,
    role: str | None = None,
    notes: str | None = None,
    source: str = "auto",
    locked: bool | None = None,
    bump_version: bool = True,
) -> int:
    """Agents never rewrite a locked entry: the update is skipped entirely for those
    unless the caller is the user (source='user')."""
    row = db.conn.execute(
        "select * from glossary where novel_id = ? and term = ?", (novel_id, term)
    ).fetchone()
    version = glossary_version(db, novel_id)
    if row and row["locked"] and source != "user":
        return int(row["id"])
    if row:
        new_version = version + 1 if bump_version else version
        db.write(
            "update glossary set target = coalesce(?, target), aliases_json = coalesce(?, aliases_json), "
            "gender = coalesce(?, gender), role = coalesce(?, role), notes = coalesce(?, notes), "
            "source = ?, locked = coalesce(?, locked), glossary_version = ?, updated_at = ? where id = ?",
            (
                target,
                json.dumps(aliases, ensure_ascii=False) if aliases is not None else None,
                gender,
                role,
                notes,
                source if row["source"] != "user" else "user",
                locked,
                new_version,
                now(),
                row["id"],
            ),
        )
        return int(row["id"])
    return db.insert(
        "insert into glossary(novel_id, term, aliases_json, target, gender, role, notes, source, locked, "
        "glossary_version, updated_at) values(?,?,?,?,?,?,?,?,?,?,?)",
        (
            novel_id,
            term,
            json.dumps(aliases or [], ensure_ascii=False),
            target,
            gender or "unknown",
            role,
            notes,
            source,
            1 if locked else 0,
            version + 1 if version else 1,
            now(),
        ),
    )


def rename_term(db: DB, novel_id: int, term: str, new_target: str) -> dict:
    """The reader changed their mind about a name. Cheap half (re-render the stored
    target text of final chapters) is done here; the expensive half (re-queue through
    reviewer/fixer) is expressed as jobs so nothing silently re-translates."""
    row = db.conn.execute(
        "select * from glossary where novel_id = ? and term = ?", (novel_id, term)
    ).fetchone()
    if not row:
        return {"ok": False, "reason": f"no glossary entry for {term!r}"}
    db.write(
        "update glossary set target = ?, source = 'user', glossary_version = ?, updated_at = ? where id = ?",
        (new_target, glossary_version(db, novel_id) + 1, now(), row["id"]),
    )
    return {"ok": True, "glossary_id": int(row["id"]), "term": term, "target": new_target}


# --- pronoun evidence -----------------------------------------------------


def add_pronoun_evidence(
    db: DB, novel_id: int, chapter_id: int | None, glossary_id: int | None, token: str, excerpt: str
) -> None:
    db.write(
        "insert into pronoun_evidence(novel_id, glossary_id, chapter_id, token, context_excerpt) "
        "values(?,?,?,?,?)",
        (novel_id, glossary_id, chapter_id, token, excerpt),
    )


def pronoun_index(db: DB, novel_id: int) -> list[sqlite3.Row]:
    return list(
        db.conn.execute(
            "select glossary_id, token, count(*) n from pronoun_evidence where novel_id = ? "
            "group by glossary_id, token order by glossary_id, token",
            (novel_id,),
        )
    )


# --- synopses -------------------------------------------------------------


def add_synopsis(db: DB, novel_id: int, chapter_id: int | None, summary: str) -> None:
    db.write(
        "insert into synopses(novel_id, chapter_id, summary) values(?,?,?)", (novel_id, chapter_id, summary)
    )


def recent_synopses(db: DB, novel_id: int, limit: int = 3) -> list[sqlite3.Row]:
    return list(
        db.conn.execute(
            "select * from synopses where novel_id = ? order by id desc limit ?", (novel_id, limit)
        )
    )[::-1]


# --- allowlist ------------------------------------------------------------


def allowlist_rows(db: DB) -> list[sqlite3.Row]:
    return list(db.conn.execute("select * from allowlist order by domain"))


def allowlist_add(db: DB, domain: str, note: str = "") -> bool:
    domain = domain.strip().lower().lstrip(".")
    before = db.conn.execute("select 1 from allowlist where domain = ?", (domain,)).fetchone()
    db.write("insert or ignore into allowlist(domain, note, added_at) values(?,?,?)", (domain, note, now()))
    db.event("allowlist", f"add {domain}" if not before else f"add {domain} (already present)")
    return not before


def allowlist_remove(db: DB, domain: str) -> bool:
    gone = db.changed("delete from allowlist where lower(domain) = ?", (domain.strip().lower(),))
    db.event("allowlist", f"remove {domain} ({gone})")
    return bool(gone)


# --- adapters -------------------------------------------------------------


def adapter_rows(db: DB) -> list[sqlite3.Row]:
    """Every adapter the app knows about, active or not. The registry is what is loaded; this is what
    was decided, and the doctor's whole job is the difference between the two."""
    return list(db.conn.execute("select * from adapters order by site_id, created_at"))


def active_adapter(db: DB, site_id: str) -> sqlite3.Row | None:
    return db.conn.execute(
        "select * from adapters where site_id = ? and state = 'active' order by created_at desc limit 1",
        (site_id,),
    ).fetchone()


def set_adapter_state(db: DB, site_id: str, state: str) -> int:
    return db.changed(
        "update adapters set state = ? where site_id = ? and state = 'active'", (state, site_id)
    )


def record_adapter(
    db: DB,
    site_id: str,
    adapter_version: str,
    *,
    hosts: tuple[str, ...] = (),
    state: str = "active",
    source: str = "repo",
    pi_session_id: str | None = None,
    model: str | None = None,
    diff_path: str | None = None,
) -> int:
    # One site, one active adapter. Installing a second source for a site retires the first, because two
    # active rows for one `site_id` is two digests for one site and `materialize()` can only write one file:
    # the last writer wins, the guest is pushed whichever digest the sync happened to read, and the operator
    # reading `GET /api/adapters` sees two rows that cannot both be true. The superseded object stays in the
    # store, as everything else does — this moves a pointer, it does not delete a fact.
    db.write(
        "update adapters set state = 'superseded' where site_id = ? and state in ('active', 'candidate')",
        (site_id,),
    )
    db.write(
        "insert or ignore into adapters(site_id, adapter_version, hosts_json, state, source, pi_session_id, "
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
    row = db.conn.execute(
        "select id from adapters where site_id = ? and adapter_version = ?", (site_id, adapter_version)
    ).fetchone()
    return int(row["id"])


def set_novel_adapter(db: DB, novel_id: int, site_id: str) -> None:
    """Record which adapter owns this novel, on the novel.

    Rule: every dispatch names its adapter, and the novel row is where a scrape job that arrives an hour
    later — a poll, a follow-up visit, a human pressing Scrape — finds the name. A novel whose adapter is
    only remembered in the job that created it dispatches probes with a name and scrapes without one,
    which is the shape where a site works at 21:00 and fails at 21:05.
    """
    db.write("update novels set adapter_id = ? where id = ?", (site_id, novel_id))


# --- misc ----------------------------------------------------------------


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass
class NovelRow:
    id: int
    state: str
    title: str | None

    @classmethod
    def of(cls, row: sqlite3.Row) -> NovelRow:
        return cls(int(row["id"]), str(row["state"]), row["title"])
