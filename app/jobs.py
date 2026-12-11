"""Job queue over SQLite. Crash-safe claiming, reading-order priority."""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime

from app.db import DB, now

TYPES = (
    "scrape",
    "translate",
    "review",
    "fix",
    "library",
    "poll",
    "adapter_draft",
    "adapter_review",
)
READING_PRIORITY = 0
DEFAULT_PRIORITY = 5
AHEAD_OF_READER = 3
ARCHIVED_PREFIX = "archived:"


@dataclass(frozen=True)
class Job:
    id: int
    type: str
    novel_id: int | None
    chapter_id: int | None
    payload: dict
    attempts: int = 0

    @classmethod
    def row(cls, r: sqlite3.Row) -> Job:
        return Job(
            int(r["id"]),
            str(r["type"]),
            r["novel_id"],
            r["chapter_id"],
            json.loads(r["payload_json"]),
            int(r["attempts"] or 0),
        )


def priority_for(db: DB, novel_id: int | None, chapter_number: int | None) -> int:
    if novel_id is None:
        return DEFAULT_PRIORITY
    row = db.conn.execute("select last_read_number from novels where id = ?", (novel_id,)).fetchone()
    if (
        row
        and row["last_read_number"] is not None
        and chapter_number is not None
        and chapter_number <= row["last_read_number"] + AHEAD_OF_READER
    ):
        return READING_PRIORITY
    return DEFAULT_PRIORITY


def enqueue(
    db: DB,
    type_: str,
    *,
    novel_id: int | None = None,
    chapter_id: int | None = None,
    payload: dict | None = None,
    priority: int | None = None,
) -> int | None:
    """Idempotent per (type, chapter), or per (type, novel) for a job that has no chapter."""
    if type_ not in TYPES:
        raise ValueError(f"unknown job type {type_!r}")
    if chapter_id is not None:
        dup = db.conn.execute(
            "select id from jobs where type = ? and chapter_id = ? and state in ('ready','claimed')",
            (type_, chapter_id),
        ).fetchone()
        if dup:
            return None
    elif novel_id is not None:
        # 'ready' only: a claimed job is mid-flight, and the follow-up a visit queues has to be
        # allowed past the job that is producing it.
        dup = db.conn.execute(
            "select id from jobs where type = ? and novel_id = ? and chapter_id is null and state = 'ready'",
            (type_, novel_id),
        ).fetchone()
        if dup:
            return None
    if priority is None:
        number = None
        if chapter_id is not None:
            c = db.conn.execute("select number from chapters where id = ?", (chapter_id,)).fetchone()
            number = c["number"] if c else None
        priority = priority_for(db, novel_id, number)
    return db.insert(
        "insert into jobs(type, novel_id, chapter_id, payload_json, priority, state, created_at) values(?,?,?,?,?,'ready',?)",
        (type_, novel_id, chapter_id, json.dumps(payload or {}, ensure_ascii=False), priority, now()),
    )


def claim(
    db: DB,
    worker: str,
    types: tuple[str, ...] | None = None,
    *,
    window: dict | None = None,
    ts: float | None = None,
) -> Job | None:
    """Take the highest-priority, lowest-chapter-number job. None = queue empty."""
    if window and window_blocks(window, ts if ts is not None else now()):
        return None
    where = "j.state = 'ready' and (j.not_before is null or j.not_before <= ?)"
    args: list = [now() if ts is None else ts]
    if types:
        where += " and type in (" + ",".join("?" for _ in types) + ")"
        args += list(types)
    with db.write_transaction():
        row = db.conn.execute(
            f"select j.* from jobs j left join chapters c on c.id = j.chapter_id "
            f"where {where} order by j.priority asc, (c.number is null) asc, c.number asc, "
            f"j.created_at asc limit 1",
            tuple(args),
        ).fetchone()
        if row is None:
            return None
        claimed = db.changed(
            "update jobs set state='claimed', claimed_by=?, claimed_at=?, attempts=attempts+1 where id = ? and state = 'ready'",
            (worker, now(), row["id"]),
        )
    if claimed != 1:
        return None
    return Job.row(row)


def wait(db: DB, job_id: int, *, until: float, reason: str) -> None:
    """Put a claimed row back to `ready` at a future moment, with the reason visible while it waits."""
    db.write(
        "update jobs set state = 'ready', claimed_by = null, claimed_at = null, last_error = ?, not_before = ? where id = ?",
        (reason[:400], float(until), job_id),
    )


def row(db: DB, job_id: int) -> dict | None:
    """One queue row, payload decoded."""
    r = db.conn.execute("select * from jobs where id = ?", (job_id,)).fetchone()
    if r is None:
        return None
    d = dict(r)
    d["payload"] = json.loads(d.get("payload_json") or "{}")
    return d


def set_payload(db: DB, job_id: int, payload: dict) -> None:
    """Rewrite a row's payload."""
    db.write("update jobs set payload_json = ? where id = ?", (json.dumps(payload), job_id))


def finish(db: DB, job_id: int, *, ok: bool, error: str | None = None, park: bool = False) -> None:
    state = "done" if ok else ("parked" if park else "failed")
    db.write(
        "update jobs set state = ?, last_error = ?, finished_at = ?, claimed_by = null, not_before = null where id = ?",
        (state, error, now(), job_id),
    )


def park(db: DB, job_id: int, reason: str) -> None:
    """Park a row whose *handler* decided retrying is pointless."""
    db.write(
        "update jobs set state = 'parked', last_error = ?, finished_at = ?, claimed_by = null where id = ?",
        (reason[:400], now(), job_id),
    )


def park_ready_for_novel(db: DB, novel_id: int, reason: str) -> int:
    """Park what is waiting for one novel, and nothing that is in flight."""
    return db.changed(
        "update jobs set state = 'parked', claimed_by = null, finished_at = ?, last_error = ? where novel_id = ? and state = 'ready'",
        (now(), reason[:400], novel_id),
    )


def requeue_archived(db: DB, novel_id: int) -> int:
    """Un-do exactly what `park_ready_for_novel` did for an archive, and no more."""
    return db.changed(
        "update jobs set state = 'ready', claimed_by = null, finished_at = null, last_error = null, "
        "not_before = null where novel_id = ? and state = 'parked' and last_error like ?",
        (novel_id, f"{ARCHIVED_PREFIX}%"),
    )


def release_stale(db: DB, older_than_s: float) -> int:
    return db.changed(
        "update jobs set state = 'ready', claimed_by = null, not_before = null where state = 'claimed' and claimed_at < ?",
        (now() - older_than_s,),
    )


def release_claims_by(db: DB, claimed_by: str) -> int:
    """Give back the jobs *this* worker was holding when it last died."""
    return db.changed(
        "update jobs set state = 'ready', claimed_by = null, not_before = null where state = 'claimed' and claimed_by = ?",
        (claimed_by,),
    )


def requeue_failed(db: DB, novel_id: int | None = None, chapter_id: int | None = None) -> int:
    return db.changed(
        "update jobs set state = 'ready', claimed_by = null, finished_at = null, last_error = null, "
        "not_before = null where state in ('failed','parked')"
        + (" and novel_id = ?" if novel_id is not None else "")
        + (" and chapter_id = ?" if chapter_id is not None else ""),
        tuple(x for x in (novel_id, chapter_id) if x is not None),
    )


def queue(db: DB, limit: int = 200, state: str | None = None) -> list[dict]:
    q = "select j.*, c.number chapter_number, c.state chapter_state from jobs j left join chapters c on c.id = j.chapter_id "
    args: list = []
    if state:
        q += "where j.state = ? "
        args.append(state)
    q += "order by j.state, j.priority asc, (c.number is null) asc, c.number asc, j.created_at asc limit ?"
    args.append(limit)
    out = []
    for row in db.conn.execute(q, tuple(args)):
        d = dict(row)
        d["payload"] = json.loads(d.pop("payload_json") or "{}")
        out.append(d)
    return out


def counts(db: DB) -> dict[str, int]:
    return {r["state"]: int(r["n"]) for r in db.conn.execute("select state, count(*) n from jobs group by state")}


# --- run window -----------------------------------------------------------


def _hm(s: str) -> int:
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def window_blocks(window: dict, ts: float) -> bool:
    """True when the clock is outside [start, end) — a window that crosses midnight works."""
    start, end = window.get("start"), window.get("end")
    if not start or not end:
        return False
    lt = datetime.fromtimestamp(ts)
    minutes = lt.hour * 60 + lt.minute
    lo, hi = _hm(start), _hm(end)
    return (minutes < lo or minutes >= hi) if lo <= hi else (minutes < lo and minutes >= hi)


POLL_INTERVAL_S = 24 * 3600


def poll_due(db: DB, *, interval: int = POLL_INTERVAL_S, ts: float | None = None) -> list[sqlite3.Row]:
    now = ts if ts is not None else time.time()
    return list(
        db.conn.execute(
            "select * from novels where complete = 0 and archived = 0 "
            "and state not in ('paused', 'blocked') "
            "and (last_poll is null or last_poll < ?) order by coalesce(last_poll, created_at)",
            (now - interval,),
        )
    )
