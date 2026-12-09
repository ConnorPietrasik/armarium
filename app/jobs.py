"""Job queue over SQLite. Crash-safe claiming, reading-order priority.

Claiming is `begin immediate` + a guarded UPDATE: two workers can ask at the same
moment and exactly one gets the row. A worker that dies mid-job leaves a claimed row
that `release_stale` returns to the queue — replaying a chapter is safe because blobs
are content-addressed and the chapter's `current_*` pointers flip only at the end.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime

from app.db import DB, now

# Every job type the queue is allowed to hold. `library` is in it because a final chapter queues the
# librarian itself (see `agent_result._queue_librarian`) and a type missing here makes `enqueue` raise
# inside the reviewer's own submit call — which is how a chapter that finished correctly answers an
# error three layers away from the missing word.
TYPES = (
    "scrape",
    "translate",
    "review",
    "fix",
    "library",
    "poll",
    # The adapter pipeline (`app/adapter_loop.py`). Both are agent jobs with no chapter: they are
    # answered by the submit listener, which closes the row. `check` is deliberately absent — running
    # a drafted adapter over its evidence needs no model, so it happens inside the answer handler
    # rather than as a queue row that a worker would claim only to call a function.
    "adapter_draft",
    "adapter_review",
)
READING_PRIORITY = 0
DEFAULT_PRIORITY = 5
# How far ahead of the reader's position the same novel keeps its boost.
AHEAD_OF_READER = 3
# What an archived novel's parked jobs say in `last_error`, and the only thing `requeue_archived`
# matches on. A prefix rather than a lookup table so the reason stays readable in the operations view.
ARCHIVED_PREFIX = "archived:"


@dataclass(frozen=True)
class Job:
    id: int
    type: str
    novel_id: int | None
    chapter_id: int | None
    payload: dict
    # How many times the queue handed this row out *before* this claim: 0 the first time, 1 on the
    # first go round again. `claim` increments the column, so a handler that needs to ask "have we
    # already retried this?" does not have to guess — which is how a silent agent run is re-sent a
    # bounded number of times and then parked for a human instead of spending a model call forever.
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
    """Idempotent per (type, chapter): a re-probe or a retried poll never doubles the queue."""
    if type_ not in TYPES:
        raise ValueError(f"unknown job type {type_!r}")
    if chapter_id is not None:
        dup = db.conn.execute(
            "select id from jobs where type = ? and chapter_id = ? and state in ('ready','claimed')",
            (type_, chapter_id),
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
        "insert into jobs(type, novel_id, chapter_id, payload_json, priority, state, created_at) "
        "values(?,?,?,?,?,'ready',?)",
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
    """Take the highest-priority, lowest-chapter-number job. None = queue empty.

    `window` is the provider run window ({"start": "22:00", "end": "08:00"}); outside it
    the jobs stay ready — a convenience for overnight runs, never a lost job.
    """
    if window and window_blocks(window, ts if ts is not None else now()):
        return None
    # `not_before` is the queue's own clock: a row released by `wait()` is ready but not due, and a
    # worker that ignored it would re-claim a paced scrape every two seconds and call the queue busy.
    where = "j.state = 'ready' and (j.not_before is null or j.not_before <= ?)"
    args: list = [now() if ts is None else ts]
    if types:
        where += " and type in (" + ",".join("?" for _ in types) + ")"
        args += list(types)
    # The claim is the transaction; the handler is not. `db.write_transaction()` takes the
    # connection lock *and* holds a write transaction open, and anything nested inside it inherits
    # that: `handle()` dispatches a `pi` job to the scraper VM over a socket, the VM answers into the
    # submit listener within milliseconds, and the listener then needs the run row the dispatch just
    # wrote. Uncommitted, that answer is "unknown job" and a finished translation is thrown away. So
    # the update is checked and committed here, in a write transaction that contains no I/O, and the
    # job is returned only after it is durable.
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
            "update jobs set state='claimed', claimed_by=?, claimed_at=?, attempts=attempts+1 "
            "where id = ? and state = 'ready'",
            (worker, now(), row["id"]),
        )
    if claimed != 1:
        # Another worker got it between the select and the update. The loop tries again.
        return None
    return Job.row(row)


def wait(db: DB, job_id: int, *, until: float, reason: str) -> None:
    """Put a claimed row back to `ready` at a future moment, with the reason visible while it waits.

    Not a failure and not a park: the work is right and the clock is not. `last_error` carries the
    sentence because that is the column the operations view reads for "why has this not moved", and
    `not_before` is what keeps the row out of `claim()` until it is worth trying again - the
    alternative is a worker that re-dispatches a paced scrape every pass and reads as a busy queue.
    """
    db.write(
        "update jobs set state = 'ready', claimed_by = null, claimed_at = null, last_error = ?, "
        "not_before = ? where id = ?",
        (reason[:400], float(until), job_id),
    )


def row(db: DB, job_id: int) -> dict | None:
    """One queue row, payload decoded.

    Needed by the answer side of the adapter pipeline: the run comes back to the submit listener, which
    has a dispatch record pointing at the queue row, and the row's payload is the only place the
    evidence path and the round number live.
    """
    r = db.conn.execute("select * from jobs where id = ?", (job_id,)).fetchone()
    if r is None:
        return None
    d = dict(r)
    # `payload_json`, decoded: the column is named for what it holds so a `select *` cannot be confused
    # with a typed row, and `Job` (the dataclass every handler is handed) calls the same thing
    # `payload`. Both names appear here on purpose.
    d["payload"] = json.loads(d.get("payload_json") or "{}")
    return d


def set_payload(db: DB, job_id: int, payload: dict) -> None:
    """Rewrite a row's payload.

    One use, and it is worth stating: the first thing the adapter-drafting worker does is fetch the
    evidence, which can take ten paced minutes, and the path to those bytes has to outlive the run.
    The row is the only place that belongs to the job, so the path goes into its payload — and round
    two is then shown the same pages round one failed on, instead of a second set of requests to a
    site that has already been asked politely.
    """
    db.write("update jobs set payload_json = ? where id = ?", (json.dumps(payload), job_id))


def finish(db: DB, job_id: int, *, ok: bool, error: str | None = None, park: bool = False) -> None:
    """Close a queue row. `park` is a *decision*, not a status: a row is parked only when the code
    that failed says retrying cannot help (bad config, an unknown role, a token the VM rejects)."""
    state = "done" if ok else ("parked" if park else "failed")
    db.write(
        "update jobs set state = ?, last_error = ?, finished_at = ?, claimed_by = null, "
        "not_before = null where id = ?",
        (state, error, now(), job_id),
    )


def park(db: DB, job_id: int, reason: str) -> None:
    """Park a row whose *handler* decided retrying is pointless.

    Separate from `finish(ok=False)` because the two failures are different machines' problems: the
    worker's crash path parks nothing (an exception is retried until it stops being one), while a
    refusal — "this box has no `pi`", "that role has no brief" — is a fact about the world that a
    retry cannot change. Both end up `parked`; this is the one a handler reaches for.
    """
    db.write(
        "update jobs set state = 'parked', last_error = ?, finished_at = ?, claimed_by = null where id = ?",
        (reason[:400], now(), job_id),
    )


def park_ready_for_novel(db: DB, novel_id: int, reason: str) -> int:
    """Park what is waiting for one novel, and nothing that is in flight.

    Archiving a novel must not throw away work that is already being paid for, so `claimed` rows are left
    alone: the worker finishes them and posts them home as usual. What this stops is the work that has not
    started, which is the only kind an archive can still prevent.
    """
    return db.changed(
        "update jobs set state = 'parked', claimed_by = null, finished_at = ?, last_error = ? "
        "where novel_id = ? and state = 'ready'",
        (now(), reason[:400], novel_id),
    )


def requeue_archived(db: DB, novel_id: int) -> int:
    """Un-do exactly what `park_ready_for_novel` did for an archive, and no more.

    `requeue_failed` would also wake jobs a reviewer parked as unfixable, and a chapter that stalled on a
    blocking finding restarting itself because somebody un-archived the novel is a surprise nobody asked
    for. So the match is on the reason this module writes, not on the state alone.
    """
    return db.changed(
        "update jobs set state = 'ready', claimed_by = null, finished_at = null, last_error = null, "
        "not_before = null where novel_id = ? and state = 'parked' and last_error like ?",
        (novel_id, f"{ARCHIVED_PREFIX}%"),
    )


def release_stale(db: DB, older_than_s: float) -> int:
    return db.changed(
        "update jobs set state = 'ready', claimed_by = null, not_before = null "
        "where state = 'claimed' and claimed_at < ?",
        (now() - older_than_s,),
    )


def release_claims_by(db: DB, claimed_by: str) -> int:
    """Give back the jobs *this* worker was holding when it last died.

    `release_stale` waits an hour, and rightly so: a job in flight is a job somebody is paying for, and
    a second worker taking it over while the first is still running would pay twice. But the process
    that claimed them is gone and `claimed_by` names it, so a restart does not have to wait out the
    hour for its own rows. Without this, a deploy that happened mid-chapter left the queue looking busy
    and running nothing for an hour, which reads as a hung system and invites exactly the manual
    `requeue_failed` that double-translates a chapter.
    """
    return db.changed(
        "update jobs set state = 'ready', claimed_by = null, not_before = null "
        "where state = 'claimed' and claimed_by = ?",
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
    # `payload` as a decoded object: the operations view shows the queue to a human, and
    # `{"from_agent": "1e2b0981"}` on a fix job is the difference between "this fix came from that
    # review" and a row of numbers. A `Row` cannot carry a decoded column, so the list is dicts.
    q = (
        "select j.*, c.number chapter_number, c.state chapter_state from jobs j "
        "left join chapters c on c.id = j.chapter_id "
    )
    args: list = []
    if state:
        q += "where j.state = ? "
        args.append(state)
    # Same order claim() uses, so the UI list is literally "what runs next".
    q += "order by j.state, j.priority asc, (c.number is null) asc, c.number asc, j.created_at asc limit ?"
    args.append(limit)
    out = []
    for row in db.conn.execute(q, tuple(args)):
        d = dict(row)
        # Decoded here because the queue list is the operations view's main table, and `payload_json`
        # is where "which review asked for this fix" and "which URL to scrape" live.
        d["payload"] = json.loads(d.pop("payload_json") or "{}")
        out.append(d)
    return out


def counts(db: DB) -> dict[str, int]:
    return {
        r["state"]: int(r["n"]) for r in db.conn.execute("select state, count(*) n from jobs group by state")
    }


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


POLL_INTERVAL_S = 24 * 3600  # the daily re-poll, for ongoing novels only


def poll_due(db: DB, *, interval: int = POLL_INTERVAL_S, ts: float | None = None) -> list[sqlite3.Row]:
    """Novels the site might have added a chapter to. A completed novel is never in this
    list: bulk-once, and it is only re-scraped when someone clicks it. Nor is an archived one:
    taking a novel off the shelf is how the operator says "stop asking that site about this"."""
    now = ts if ts is not None else time.time()
    return list(
        db.conn.execute(
            "select * from novels where complete = 0 and archived = 0 "
            "and state not in ('paused', 'blocked') "
            "and (last_poll is null or last_poll < ?) order by coalesce(last_poll, created_at)",
            (now - interval,),
        )
    )
