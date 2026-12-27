"""Job queue over SQLite. Crash-safe claiming, reading-order priority, one chapter chain per
novel claimable at a time."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime

from app.db import DB, now
from app.repo import site_id_of

TYPES = (
    "scrape",
    "translate",
    "review",
    "fix",
    "library",
    "poll",
    "metadata",
    "adapter_draft",
    "adapter_review",
)
READING_PRIORITY = 0
# Metadata is quick — one model call per chunk, no guest run — so it goes before
# ordinary chapter work, but behind the chapter the reader is on.
METADATA_PRIORITY = 1
DEFAULT_PRIORITY = 5
AHEAD_OF_READER = 3
ARCHIVED_PREFIX = "archived:"
# `deploy/update.sh` sets this while it drains: `claim` refuses and `agent_dispatch.dispatch`
# refuses to record a run while it is in force, so nothing new is dispatched to the guest while
# the runs already out are posted back. A value whose `until` has passed is a stale flag from a
# killed update, not a drain, so the flag expires on its own.
DRAIN_KEY = "drain"
# Most claims a transient scrape/poll failure gets before it parks: `claim` reports the
# incremented count, so a job at this count has already had its last try.
SCRAPE_MAX_ATTEMPTS = 3
# Job types whose work is a guest run, bounded by `provider.agent_concurrency`. `metadata`
# runs in the worker process, so it is not bounded by the box and stays claimable when it is full.
GUEST_TYPES = ("translate", "review", "fix", "library", "adapter_draft", "adapter_review")
# Fallbacks for a provider setting that does not say: the same numbers `translate_contract`
# and `app.db.DEFAULT_SETTINGS` seed, so a box with no setting reads the same either way.
DEFAULT_AGENT_CONCURRENCY = 2
DEFAULT_AGENT_TIMEOUT_S = 3600.0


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
        # allowed past the job that is producing it. `claim` holds a follow-up until that job
        # finishes, so the early enqueue is harmless — it just waits, unclaimed.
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


def drain_flag(db: DB, *, ts: float | None = None) -> dict | None:
    """The hold's flag, read once, if it is in force at `ts`; else None.

    One read, so a caller reporting `until`/`by` cannot see a hold that was released
    between a draining check and a second read of the setting.
    """
    flag = db.setting(DRAIN_KEY)
    if not isinstance(flag, dict):
        return None
    until = flag.get("until")
    if not isinstance(until, (int, float)) or isinstance(until, bool):
        return None
    return flag if (ts if ts is not None else now()) < float(until) else None


def draining(db: DB, *, ts: float | None = None) -> bool:
    """True while an update's drain is in force: claims are held, not taken."""
    return drain_flag(db, ts=ts) is not None


def agent_loop_count(db: DB) -> int:
    """Agent loops to run: the `agent_concurrency` setting, one loop per run the box may hold,
    so the loops can always refill it.

    A loop only claims and dispatches, and the box decides how many runs exist, so there
    is no separate loop count: extra loops beyond the box only ever claimed work the
    dispatch gate refused. `metadata` needs no extra loop either — it stays claimable
    while the box is full, and outranks chapter work in the claim order."""
    try:
        provider = db.setting("provider")
    except sqlite3.Error, ValueError, TypeError:
        return DEFAULT_AGENT_CONCURRENCY
    if isinstance(provider, dict):
        try:
            n = int(provider.get("agent_concurrency") or 0)
        except TypeError, ValueError:
            n = 0
        if n > 0:
            return n
    return DEFAULT_AGENT_CONCURRENCY


def _agent_timeout_s(db: DB) -> float:
    """The guest run bound from the provider setting, or the default when it is unusable."""
    try:
        provider = db.setting("provider")
    except sqlite3.Error, ValueError, TypeError:
        return DEFAULT_AGENT_TIMEOUT_S
    if isinstance(provider, dict):
        try:
            bound = float(provider.get("agent_timeout_s") or 0)
        except TypeError, ValueError:
            bound = 0.0
        if bound > 0:
            return bound
    return DEFAULT_AGENT_TIMEOUT_S


def _box_full(db: DB, *, ts: float) -> bool:
    """True while the guest already holds `agent_concurrency` runs inside their bound.

    Unusable values fall back to the same defaults the dispatch gate uses, so the
    pre-filter and the gate agree; an unreadable setting leaves the gate to decide."""
    try:
        provider = db.setting("provider")
    except sqlite3.Error, ValueError, TypeError:
        return False
    if not isinstance(provider, dict):
        return False
    try:
        room = int(provider.get("agent_concurrency") or 0)
    except TypeError, ValueError:
        room = 0
    if room <= 0:
        room = DEFAULT_AGENT_CONCURRENCY
    try:
        bound = float(provider.get("agent_timeout_s") or 0)
    except TypeError, ValueError:
        bound = 0.0
    row = db.conn.execute(
        "select count(*) n from agent_runs where state = 'dispatched' and dispatched_at >= ?",
        (ts - (bound or DEFAULT_AGENT_TIMEOUT_S),),
    ).fetchone()
    return int(row["n"]) >= room


def claim(
    db: DB,
    worker: str,
    types: tuple[str, ...] | None = None,
    *,
    window: dict | None = None,
    ts: float | None = None,
    held_types: frozenset[str] = frozenset(),
) -> Job | None:
    """Take the highest-priority, lowest-chapter-number job. None = queue empty.

    `held_types` names job types the caller vetoes — the model gate's unserved roles, resolved
    by the caller *outside* this transaction, so a question to a router never holds the write
    lock. A vetoed type's rows keep their attempts and stay `ready`, and the claim takes the
    next type in order, so a held type does not hold the jobs behind it.
    """
    if window and window_blocks(window, ts if ts is not None else now()):
        return None
    if types and any(t in GUEST_TYPES for t in types) and _box_full(db, ts=ts if ts is not None else now()):
        # Claiming a guest job the dispatch gate will refuse only burns an attempt and
        # assembles a job spec to throw away; leave it ready and take the in-process
        # work instead. The dispatch gate still decides atomically — this is a pre-filter.
        types = tuple(t for t in types if t not in GUEST_TYPES) or None
        if types is None:
            return None
    where = "j.state = 'ready' and (j.not_before is null or j.not_before <= ?)"
    # A held state holds the novel's chapter work and its `metadata` work, and `scrape`
    # work except when `blocked`: a stop the scrape loop slips past resets the state to
    # `scraping` and dispatches to the guest, so there is no quiet window to drain and
    # retranslate in. `blocked` is the exception — the parked scrape job retried after the
    # site unblocks is how the block clears, so holding it would strand the retry. Polls
    # keep their own gate (`poll_due` never queues one, `handle_poll` finishes one queued
    # before the hold). Adapter jobs stay exempt: `drafting` is the adapter pipeline's
    # working state, and holding its jobs would deadlock the draft.
    held = ",".join("?" for _ in POLL_HELD_STATES)
    scrape_held = ",".join("?" for _ in SCRAPE_HELD_STATES)
    where += (
        " and not (exists (select 1 from novels n where n.id = j.novel_id and ("
        f"((j.chapter_id is not null or j.type = 'metadata') and n.state in ({held})) "
        f"or (j.type = 'scrape' and n.state in ({scrape_held})))) )"
    )
    # A metadata follow-up queued behind a claimed run is not claimable until
    # that run finishes: two loops must not translate the same novel at once.
    where += (
        " and not (j.type = 'metadata' and exists ("
        "select 1 from jobs sibling where sibling.type = 'metadata' "
        "and sibling.novel_id = j.novel_id and sibling.chapter_id is null "
        "and sibling.state = 'claimed' and sibling.id <> j.id))"
    )
    # Likewise a scrape/poll follow-up is not claimable while another scrape/poll for
    # the same novel is claimed: the producing visit enqueues its follow-up from ingest,
    # before the dispatch that produced it returns, and claiming it early only burned
    # attempts on the site gate while the first visit was still fetching. It waits,
    # ready, and is claimed once the visit in hand finishes.
    where += (
        " and not (j.type in ('scrape', 'poll') and j.novel_id is not null and exists ("
        "select 1 from jobs sibling where sibling.type in ('scrape', 'poll') "
        "and sibling.novel_id = j.novel_id "
        "and sibling.state = 'claimed' and sibling.id <> j.id))"
    )
    # One librarian at a time per chapter: a second filing is not claimed while another
    # filing for the same chapter is in hand, or while a librarian run for it is still
    # inside its bound on the guest — the run in flight files the chapter's current draft
    # when it is dispatched, so a second filing only duplicates it. Past the bound the
    # claim goes through and `silent_run_guard` decides: wait, re-dispatch or park.
    where += (
        " and not (j.type = 'library' and j.chapter_id is not null and ("
        "exists (select 1 from jobs sibling where sibling.type = 'library' "
        "and sibling.chapter_id = j.chapter_id and sibling.state = 'claimed' and sibling.id <> j.id) "
        "or exists (select 1 from agent_runs lr where lr.chapter_id = j.chapter_id "
        "and lr.role = 'librarian' and lr.state in ('dispatched', 'running') and lr.dispatched_at >= ?)))"
    )
    # A chapter's work waits for the chapters before it in reading order, one chain at a time:
    # the brief a chapter's agent is given is assembled at dispatch — the library it sees, the
    # names already decided, the previous chapters — so claiming chapter N+1 while chapter N is
    # unsettled is how two chapters get decided against different libraries. A chapter is
    # settled once it is `final` and its librarian has filed: the latest librarian run `done`,
    # and no filing queued or claimed. Everything else holds the chapters behind it — textless,
    # mid-chain, and stalled, failed or rejected alike, the last of these until a person takes
    # it on. The queue keeps the whole plan; only the frontier is claimable.
    where += (
        " and not (j.chapter_id is not null and j.type in ('translate', 'review', 'fix', 'library') and exists ("
        "select 1 from chapters earlier where earlier.novel_id = j.novel_id "
        "and ((earlier.number is null), coalesce(earlier.number, 0), earlier.id) "
        "    < ((c.number is null), coalesce(c.number, 0), c.id) "
        "and ( earlier.state <> 'final' "
        "  or exists (select 1 from jobs filing where filing.chapter_id = earlier.id "
        "    and filing.type = 'library' and filing.state in ('ready', 'claimed')) "
        "  or (select lr.state from agent_runs lr where lr.chapter_id = earlier.id "
        "    and lr.role = 'librarian' order by lr.dispatched_at desc limit 1) is not 'done' "
        ")))"
    )
    args: list = [
        now() if ts is None else ts,
        *POLL_HELD_STATES,
        *SCRAPE_HELD_STATES,
        (now() if ts is None else ts) - _agent_timeout_s(db),
    ]
    if types:
        where += " and type in (" + ",".join("?" for _ in types) + ")"
        args += list(types)
    if held_types:
        where += " and j.type not in (" + ",".join("?" for _ in held_types) + ")"
        args += sorted(held_types)
    with db.write_transaction():
        # Inside the transaction, so a hold set between the check and the claim cannot be
        # slipped past: the claim and the hold decision are one atomic step.
        if draining(db, ts=ts):
            return None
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
    # `attempts` was just incremented: report the count this claim made, not the row's old one.
    return replace(Job.row(row), attempts=int(row["attempts"] or 0) + 1)


def wait(db: DB, job_id: int, *, until: float, reason: str) -> None:
    """Put a claimed row back to `ready` at a future moment, with the reason visible while it waits.

    Only a row the caller still holds: a kill hands a chapter back and another loop can claim it
    before the loop that was inside the run gets here, and pulling that row back would put a second
    loop inside the same chapter.
    """
    db.write(
        "update jobs set state = 'ready', claimed_by = null, claimed_at = null, last_error = ?, not_before = ? "
        "where id = ? and state = 'claimed'",
        (reason, float(until), job_id),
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
        (reason, now(), job_id),
    )


def park_ready_for_novel(db: DB, novel_id: int, reason: str) -> int:
    """Park what is waiting for one novel, and nothing that is in flight."""
    return db.changed(
        "update jobs set state = 'parked', claimed_by = null, finished_at = ?, last_error = ? where novel_id = ? and state = 'ready'",
        (now(), reason, novel_id),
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
        "update jobs set state = 'ready', claimed_by = null, claimed_at = null, not_before = null "
        "where state = 'claimed' and claimed_at < ?",
        (now() - older_than_s,),
    )


def renew_claims(db: DB, worker: str, *, ts: float | None = None) -> int:
    """Say "still working on these", so another loop's stale sweep leaves them alone.

    Without it a job older than the sweep is handed to a second worker while the first is
    still inside it, and both write the same chapter.
    """
    return db.changed(
        "update jobs set claimed_at = ? where state = 'claimed' and claimed_by = ?",
        (now() if ts is None else ts, worker),
    )


def release_slot_claims(db: DB, pattern: str, *, alive: Callable[[str], bool] | None = None) -> int:
    """Give back the claims a `LIKE pattern` matches whose owner is gone.

    Scoped to the slot so a loop taking over never touches another purpose's, slot's or host's
    in-flight job — and to owners that are provably dead (`alive`), so a sibling process
    working the same slot on the same host keeps the job it is inside.
    """
    rows = db.conn.execute(
        "select id, claimed_by from jobs where state = 'claimed' and claimed_by like ? escape '\\'",
        (pattern,),
    ).fetchall()
    ids = [int(r["id"]) for r in rows if alive is None or not alive(str(r["claimed_by"]))]
    if not ids:
        return 0
    marks = ",".join("?" * len(ids))
    return db.changed(
        f"update jobs set state = 'ready', claimed_by = null, claimed_at = null, not_before = null "
        f"where state = 'claimed' and id in ({marks})",
        tuple(ids),
    )


def redo(db: DB, job_id: int, *, reason: str, not_before: float | None = None) -> int:
    """Hand one row back to the queue from the state a dispatch left it in, for work that runs again.

    A dispatched run closes its queue row when it is *sent*, so the row of a run the guest never
    answered for is `done` while the chapter has no answer at all. Only `done` and `claimed` rows
    are handed back: a row already `ready`, `failed` or `parked` has been decided by someone else,
    and re-queueing it would clobber that decision. `attempts` is kept: it is what bounds how many
    times the guest gets to be silent about one chapter. `not_before` delays the next claim, for a
    hand-back whose cause may still be in force.
    """
    return db.changed(
        "update jobs set state = 'ready', claimed_by = null, claimed_at = null, finished_at = null, "
        "last_error = ?, not_before = ? where id = ? and state in ('done', 'claimed')",
        (reason, float(not_before) if not_before is not None else None, job_id),
    )


def requeue_failed(db: DB, novel_id: int | None = None, chapter_id: int | None = None) -> int:
    return db.changed(
        "update jobs set state = 'ready', claimed_by = null, finished_at = null, last_error = null, "
        "not_before = null where state in ('failed','parked')"
        + (" and novel_id = ?" if novel_id is not None else "")
        + (" and chapter_id = ?" if chapter_id is not None else ""),
        tuple(x for x in (novel_id, chapter_id) if x is not None),
    )


def requeue_failed_scrapes(db: DB, *, max_attempts: int = SCRAPE_MAX_ATTEMPTS) -> int:
    """Hand back scrape/poll jobs that failed on a guest dispatch or probe.

    A dispatch that fails while the stack is going down (the guest cannot post
    home, so it answers 502) used to land in `failed` for ever: `claim` never
    sees it again, a completed novel is never polled, and only a manual resume
    revived it. The scrape loop's first pass requeues these, bounded by
    attempts so a job that keeps failing stays failed for a person: only a job
    still below the bound has a claim left. Parked jobs and other types are
    left alone: those are decisions, not accidents.
    """
    return db.changed(
        "update jobs set state = 'ready', claimed_by = null, claimed_at = null, "
        "finished_at = null, last_error = null, not_before = null where type in ('scrape', 'poll') "
        "and state = 'failed' and attempts < ? "
        "and (last_error like 'dispatch:%' or last_error like 'poll probe:%')",
        (max_attempts,),
    )


def queue(db: DB, limit: int = 200, state: str | None = None) -> list[dict]:
    q = "select j.*, c.number chapter_number, c.state chapter_state from jobs j left join chapters c on c.id = j.chapter_id "
    args: list = []
    if state:
        q += "where j.state = ? "
        args.append(state)
    # Live and broken work first, done last: the panel renders a capped slice of this, and
    # alphabetical order put every `done` row ahead of the `failed` ones it exists to show.
    q += (
        "order by case j.state when 'claimed' then 0 when 'ready' then 1 when 'failed' then 2 "
        "when 'parked' then 3 else 4 end, j.priority asc, (c.number is null) asc, "
        "c.number asc, j.created_at asc limit ?"
    )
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


def is_hm(value) -> bool:
    """A real `HH:MM` clock time: the only shape a run-window bound may take."""
    if not isinstance(value, str):
        return False
    parts = value.split(":")
    if len(parts) != 2:
        return False
    try:
        h, m = int(parts[0]), int(parts[1])
    except ValueError:
        return False
    return 0 <= h <= 23 and 0 <= m <= 59


def window_blocks(window: dict, ts: float) -> bool:
    """True when the clock is outside [start, end) — a window that crosses midnight works.

    The provider's, for agent work only: it says when the router will serve, and a novel site has no
    opinion about it. Scraping is bounded by `app.quiet.QuietWindow` instead. A window that is
    present but malformed blocks rather than raising or dispatching outside it: the settings are
    the operator's to fix, and deferring is what a bad bound is for.
    """
    if not isinstance(window, dict):
        return True
    start, end = window.get("start"), window.get("end")
    if not start and not end:
        return False
    if not start or not end:
        return True
    if not is_hm(start) or not is_hm(end):
        return True
    lt = datetime.fromtimestamp(ts)
    minutes = lt.hour * 60 + lt.minute
    lo, hi = _hm(start), _hm(end)
    return (minutes < lo or minutes >= hi) if lo <= hi else (minutes < lo and minutes >= hi)


# A week, because that is what a poll costs and what it buys. The chapters a serial published since
# the last poll are fetched in one visit either way, so weekly fetches the same pages as daily and
# pays the "is anything new" probe a seventh as often. What it gives up is latency: a book can be up
# to nine days behind. For a library that is being built ahead of a reader, that is the cheaper side
# to be on — and `site_request_gap_s` is what stops a library of novels on one site from turning a
# poll pass into hours of scrape-loop time.
POLL_INTERVAL_S = 7 * 24 * 3600
# Each novel gets its own share of two days either side, fixed for the life of the row. Without it a
# first pass probes every novel it has at once, and every novel of one serial comes due together.
POLL_JITTER_S = 2 * 24 * 3600
# States a poll must not run for: `drafting` has no adapter row yet, `failed` waits on a person
# (resume moves it back), and `paused`/`blocked` are a person's stop. `probing` is not here: it
# passes to the adapter gate, which skips it only if its named adapter is not yet in service.
# `handle_poll` holds the same states, so a poll queued before the state changed is
# skipped there instead of probed. `claim` holds the same states for chapter-scoped and
# novel-scoped work (`scrape`, `metadata`): a person's stop must stop the agent and
# scrape loops too, or a paused book keeps translating under the old policy and there is no
# quiet window to drain and retranslate in.
POLL_HELD_STATES = ("paused", "blocked", "drafting", "failed")

# States that hold a `scrape` job: `blocked` is not among them, because the parked scrape
# job retried after the site unblocks is how a block clears (see `claim`).
SCRAPE_HELD_STATES = ("paused", "drafting", "failed")


def poll_offset(novel_id: int) -> float:
    """This novel's share of the jitter, stable across restarts so nothing has to be stored."""
    return ((novel_id * 2654435761) % (2 * POLL_JITTER_S + 1)) - POLL_JITTER_S


def poll_at(row: sqlite3.Row, *, interval: int = POLL_INTERVAL_S) -> float:
    """When this novel's next poll falls due. 0.0 when the site has never been asked about it."""
    last = row["last_poll"]
    if last is None:
        return 0.0
    return float(last) + interval + poll_offset(int(row["id"]))


def poll_due(db: DB, *, interval: int = POLL_INTERVAL_S, ts: float | None = None) -> list[sqlite3.Row]:
    """Novels whose next poll is due and that do not already have one queued or in flight.

    A novel the site marks 完结 is never here: it is scraped once in bulk and never polled again.
    Neither is a held state (`POLL_HELD_STATES`), nor a novel whose named adapter has no row yet
    or is out of service: polling either would only fail on the guest's "no adapter matches" and,
    since a failed probe never stamps `last_poll`, re-queue itself on every pass. A novel with
    no `adapter_id` is still due: the guest matches it by host. The named adapter is matched by
    site, so a `site@version` stored by the guest still counts.
    """
    now = ts if ts is not None else time.time()
    held = ",".join("?" for _ in POLL_HELD_STATES)
    rows = db.conn.execute(
        f"select * from novels where complete = 0 and archived = 0 and state not in ({held}) "
        # Widened by the jitter: an early poll is due before `interval` has passed.
        "and (last_poll is null or last_poll < ?) "
        "and not exists (select 1 from jobs j where j.novel_id = novels.id and j.type = 'poll' "
        "                and j.state in ('ready', 'claimed')) "
        "order by coalesce(last_poll, created_at)",
        (*POLL_HELD_STATES, now - max(0, interval - POLL_JITTER_S)),
    ).fetchall()
    active = {r["site_id"] for r in db.conn.execute("select site_id from adapters where state = 'active'")}

    def _in_service(r: sqlite3.Row) -> bool:
        site_id = site_id_of(r["adapter_id"])
        return site_id is None or site_id in active

    return sorted(
        (r for r in rows if now >= poll_at(r, interval=interval) and _in_service(r)),
        key=lambda r: poll_at(r, interval=interval),
    )
