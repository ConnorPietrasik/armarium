"""SQLite index + job queue."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, field
from pathlib import Path

from app.quiet import QuietWindow

SCHEMA = """
create table if not exists novels (
  id integer primary key,
  url text not null unique,
  title text, author text, synopsis text,
  status text,                                  -- the site's own words: 已完结 / 连载中
  complete integer not null default 0,          -- derived: completed novels are never re-polled
  state text not null default 'queued',        -- queued|probing|scraping|translating|up-to-date|paused|blocked|drafting
  progress text,                                -- human-readable stage summary
  created_at real not null,
  last_poll real,
  poll_meta_recorded integer not null default 0,  -- bitmask of source fields a poll probe has recorded (title 1, author 2, synopsis 4); ingest stamps last_poll too, so that column cannot say this
  error text,
  source_lang text not null default 'zh',
  target_lang text not null default 'en',
  fix_rounds integer not null default 4,
  tokens_in integer not null default 0,
  tokens_out integer not null default 0,
  adapter_id text,
  bulk_path text,                               -- whole-novel TXT as downloaded (bulk-first sites)
  bulk_sha256 text,
  bulk_bytes integer,
  last_read_number integer,                      -- drives queue priority: reading now
  seen_chapter_id integer,                       -- newest chapter id looked at: everything above it is new
  library_path text,                             -- the hand-written library directory this novel owns
  archived integer not null default 0            -- off the shelf: hidden from the list, nothing runs for it
);

create table if not exists chapters (
  id integer primary key,
  novel_id integer not null references novels(id) on delete cascade,
  number integer,                               -- NULL for 番外/extras
  kind text not null default 'chapter',         -- chapter|extra|front|back|synopsis
  title text,
  state text not null default 'discovered',     -- discovered|fetched|extracted|queued|translating|candidate|reviewing|fixer|final|rejected|stalled|failed
                                                -- candidate: an agent draft is stored and waiting for its reviewer
  failure_reason text,
  current_translation integer references translations(id),
  current_revision integer references chapter_revisions(id),
  url text,
  adapter_id text,
  content_hash text,
  word_count integer,
  unique (novel_id, number, kind)
);

create table if not exists chapter_revisions (
  id integer primary key,
  chapter_id integer not null references chapters(id) on delete cascade,
  created_at real not null,
  raw_html_path text,
  extracted_text_path text,
  content_hash text not null,
  fetch_metadata_json text,
  adapter_version text,
  unique (chapter_id, content_hash)
);

create table if not exists translations (
  id integer primary key,
  chapter_id integer not null references chapters(id) on delete cascade,
  revision_id integer not null references chapter_revisions(id),
  created_at real not null,
  model text,
  prompt_version text,
  target_path text,
  completeness_ratio real,
  reviewer_verdict_json text,
  fix_rounds_used integer not null default 0,
  tokens_in integer not null default 0,
  tokens_out integer not null default 0,
  status text not null default 'candidate'      -- candidate|final|stalled
);

create table if not exists annotations (
  id integer primary key,
  translation_id integer not null references translations(id) on delete cascade,
  span_start integer not null,
  span_end integer not null,
  kind text not null,                           -- idiom|measure_word|cultural|wordplay|register|name
  note text
);

create table if not exists review_findings (
  id integer primary key,
  translation_id integer not null references translations(id) on delete cascade,
  iteration integer not null default 0,
  severity text not null,                       -- blocking|cosmetic
  kind text not null,                           -- omission|addition|hallucination|wrong_referent|wrong_name|wrong_gender|wrong_count|domestication|register|dropped_cultural|unannotated_wordplay
  span_start integer, span_end integer,
  detail text,
  resolved integer not null default 0
);

create table if not exists jobs (
  id integer primary key,
  type text not null,                           -- a job type belongs in jobs.TYPES and app.worker.PURPOSES
  novel_id integer references novels(id) on delete cascade,
  chapter_id integer references chapters(id) on delete cascade,
  payload_json text not null default '{}',
  priority integer not null default 5,          -- lower first; 0 = the novel being read
  state text not null default 'ready',          -- ready|claimed|done|failed|parked
  claimed_by text, claimed_at real,
  attempts integer not null default 0,
  last_error text,
  not_before real,                               -- hold the row out of `claim` until this moment
  created_at real not null,
  finished_at real
);
create index if not exists jobs_claim on jobs (state, priority, type);
-- The chapter gate in `jobs.claim` and the dedup in `jobs.enqueue` both probe by chapter,
-- type and state: "what work does this chapter still owe?"
create index if not exists jobs_chapter on jobs (chapter_id, type, state);

create table if not exists site_contacts (
  host text primary key,                         -- netloc of the site, lower case
  last_at real not null,                         -- when the guest was last told to fetch it
  next_at real,                                  -- when it may be asked again (the bound + jitter)
  fetches integer not null default 1,
  last_job_id integer
);

create table if not exists events (
  id integer primary key,
  novel_id integer references novels(id) on delete cascade,
  chapter_id integer references chapters(id) on delete cascade,
  type text not null,
  message text,
  created_at real not null
);

create table if not exists settings (
  key text primary key,
  value_json text not null,
  updated_at real not null
);

create table if not exists adapters (
  id integer primary key,
  site_id text not null unique,                 -- one adapter per site: a new version replaces the row
  adapter_version text not null,
  hosts_json text not null default '[]',
  state text not null default 'active',         -- active|quarantined
  source text not null default 'manual',         -- manual|agent
  pi_session_id text,
  model text,
  created_at real not null,
  diff_path text
);

create table if not exists library_index (
  novel_id integer not null references novels(id) on delete cascade,
  term text not null,                            -- the source-language name
  target text,                                   -- the spelling the translation must use
  kind text not null,                             -- person|place|org|technique|item; always named by the writer
  literal text,                                  -- what the name means, when the target does not say it: 明野 → "bright field"
  aliases_json text not null default '',         -- comma joined: what else the chapter calls them
  slug text not null,                            -- cast/<slug>.md, the file that owns this entry
  gender text not null default 'unknown',
  role text,
  locked integer not null default 0,             -- mirrored from the file: a human owns it
  first_seen integer, last_seen integer,
  mentions integer not null default 0,           -- counters live here, never in a locked file
  sha256 text,                                   -- the file's bytes when this row was written
  path text,
  updated_at real not null,
  primary key (novel_id, term)
);
create index if not exists library_index_slug on library_index (novel_id, slug);

-- One row per agent run: what was dispatched, what came back, what was refused, and where the
-- evidence is. `job_id` is the digest of the job directory, so "the same chapter against the same
-- library" is the same row and a retry does not silently pay for the run twice.
-- `problems_json` is the contract's refusal in the operator's own words, which is the only answer
-- to "the chapter says failed, what did the agent do wrong".
create table if not exists agent_runs (
  job_id text primary key,
  role text not null,
  novel_id integer,
  chapter_id integer,
  -- Deliberately *not* foreign keys. A run row records what was sent and what came back, and that
  -- record has to survive a forged job id: a result naming a chapter that does not exist must be
  -- refused with a sentence, and an enforced reference here turns that refusal into an
  -- `IntegrityError` and an HTTP 500 on a listener whose only job is to say why. The identity check
  -- in `agent_result.accept` is what actually holds this — it compares the envelope against the run
  -- row the app wrote at dispatch time, before any of these columns are trusted.
  revision_id integer,
  library_digest text,
  job_path text,                                -- the job directory, as JSON, in the object store
  events_path text,                             -- pi's own JSONL: tool calls, retries, usage
  state text not null default 'dispatched',     -- dispatched|done|refused|timeout
  queue_job_id integer,                         -- the jobs row this run answers: closed by the answer
  translation_id integer references translations(id) on delete set null,
  files_json text not null default '[]',        -- what came back, before it was accepted or ignored
  problems_json text not null default '[]',
  directives_json text not null default '[]',   -- the draft's `> note:` / `> new:` lines
  reason text,
  tokens_in integer not null default 0,
  tokens_out integer not null default 0,
  reasoning_tokens integer not null default 0,
  dispatched_at real not null,
  finished_at real
);
create index if not exists agent_runs_chapter on agent_runs (chapter_id, role, dispatched_at);
-- A job id is a claim about a queued job, and `agent_runs` references it. A reference to a column
-- that is not declared unique is rejected by sqlite (`foreign key on ... is not unique`), and every
-- insert into that table then fails with a bare "FOREIGN KEY constraint failed" — which on the
-- submit listener means an HTTP 500 where the answer should have been "no such job". `id` is the
-- rowid and therefore already unique; this index is what lets sqlite believe it.
create unique index if not exists jobs_id on jobs (id);

-- Translated novel/chapter metadata, beside the source rows it translates. `chapter_id` 0 is the
-- novel itself. A stored row is done, whatever the source now says: a source edit is redone by
-- the operator (the redo button), not detected.
-- `chapter_id` cannot be a plain foreign key: the 0 sentinel has no chapters row. The
-- triggers below enforce the same rule a FK would (a nonzero chapter_id must be a chapter
-- of this novel, and deleting a chapter clears its rows), for every writer.
create table if not exists metadata_translations (
  novel_id integer not null references novels(id) on delete cascade,
  chapter_id integer not null default 0,         -- 0 = the novel itself; the novel cascade clears these
  field text not null,                       -- title|author|synopsis (novel), title (chapter)
  target_text text not null,
  primary key (novel_id, chapter_id, field)
);
create trigger if not exists metadata_translations_chapter_exists_ins
  before insert on metadata_translations
  when new.chapter_id <> 0 and not exists (
    select 1 from chapters where id = new.chapter_id and novel_id = new.novel_id
  )
  begin select raise(abort, 'metadata_translations: no such chapter for this novel'); end;
create trigger if not exists metadata_translations_chapter_exists_upd
  before update of novel_id, chapter_id on metadata_translations
  when new.chapter_id <> 0 and not exists (
    select 1 from chapters where id = new.chapter_id and novel_id = new.novel_id
  )
  begin select raise(abort, 'metadata_translations: no such chapter for this novel'); end;
create trigger if not exists metadata_translations_chapter_delete
  after delete on chapters
  begin delete from metadata_translations where chapter_id = old.id; end;
"""

DEFAULT_SETTINGS: dict[str, object] = {
    "provider": {
        "providers": {
            "default": {
                "base_url": "https://llm.pietrasik.top/v1",
                "model": "default",
                "extra_headers": {},
                "run_window": None,
                "timeout_s": 1800,
                "max_output_tokens": None,
                "context_window": None,
            }
        },
        "roles": {},
        "agent_timeout_s": 3600,
        "agent_redispatch": 2,
        "agent_concurrency": 2,
        # How many more drafts a chapter whose shape was refused gets. A bound on the operator's book
        # and not on the model, and `SHAPE_RETRIES` is the fallback when a row predates it.
        "shape_retries": 2,
        # How many more filings a refused librarian gets. `LIBRARIAN_RETRIES` is the fallback
        # when a row predates it.
        "librarian_retries": 2,
        # --- the adapter pipeline ---------------------------------------------------------------
        "adapter_rounds": 3,
        "adapter_evidence_pages": 5,
        # How many pages one draft's top-up may ask the site for. The same shape of bound, and
        # `TOPUP_PAGES` is the fallback when a row predates it.
        "adapter_topup_pages": 24,
        # A walk renders every page, and one render can take the browser's whole timeout: the budget
        # has to cover the pages it bounds, or a slow site reads as a cut-off one.
        "adapter_evidence_budget_s": 7200,
    },
    "fix_rounds": 4,
    "site_request_gap_s": 240,
    "scrape_batch": 50,
    "scrape_visit_budget_s": 3600,
    "quiet_window": asdict(QuietWindow()),
}

# One-time migration, run in `init()` before the marker is set: a DB seeded before the pacing
# change holds the old `scrape_batch`/`scrape_visit_budget_s` defaults. Only rows still at those
# old values move to the new defaults, so an operator's own choice survives; the marker stops
# it running again after the operator picks a value of their own (even an old one).
SCRAPE_DEFAULTS_MIGRATION = "scrape_defaults_v2"
OLD_SCRAPE_DEFAULTS = {"scrape_batch": 25, "scrape_visit_budget_s": 420}
PROVIDER_MIGRATION = "provider_v2"


# Retention for the rows the app is done with: a floor on age and a cap on rows, and whichever is
# crossed first retires the row. The floor is the month an operator reads back; the cap is the bound
# on a box that will not stop writing, and 200k rows is a few tens of MB rather than a library.
RETAIN_FLOOR_S = 30 * 24 * 3600.0
RETAIN_CAP_ROWS = 200_000
# The three job types that grow with time instead of with the shelf: one row per ask, for as long
# as the book stays up. The other six are the size of the library and are read by a decision — see
# `prune_history`.
PRUNE_JOB_TYPES = ("poll", "scrape", "metadata")


def now() -> float:
    return time.time()


@dataclass
class DB:
    path: str
    conn: sqlite3.Connection
    lock: threading.RLock = field(default_factory=threading.RLock)
    txn_owner: int | None = None
    txn_depth: int = 0

    @property
    def in_txn(self) -> bool:
        """True when *this* thread is inside `transaction()`."""
        return self.txn_owner == threading.get_ident()

    @classmethod
    def open(cls, path: str | Path, *, attempts: int = 20) -> DB:
        """Open and initialise, retrying a file another process is still opening.

        The ui, submit and worker processes all open this file in the same second, and the WAL
        conversion one of them attempts can meet the others mid-flight and fail on the spot;
        retrying with a small backoff lets the loser wait out the winner instead of dying on boot.
        """
        p = Path(path)
        if str(p) != ":memory:":
            p.parent.mkdir(parents=True, exist_ok=True)
        for attempt in range(1, attempts + 1):
            try:
                return cls._connect(p)
            except sqlite3.OperationalError as e:
                if "locked" not in str(e).lower() or attempt == attempts:
                    raise
                time.sleep(0.05 * attempt)
        raise RuntimeError("unreachable")

    @classmethod
    def _connect(cls, p: Path) -> DB:
        conn = sqlite3.connect(str(p), isolation_level=None, check_same_thread=False)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("pragma busy_timeout = 5000")
            conn.execute("pragma journal_mode = WAL")
            conn.execute("pragma foreign_keys = on")
            db = cls(str(p), conn)
            db.init()
        except BaseException:
            # A failed open must not leave the connection behind: `open` retries, and every
            # attempt that dies mid-pragma would otherwise hold a descriptor until GC.
            conn.close()
            raise
        return db

    def init(self) -> None:
        # executescript() commits on its own, so it cannot go inside transaction()
        self.conn.executescript(SCHEMA)
        # The check must be inside the immediate transaction: the ui, submit and worker
        # processes open a legacy file in the same second, and only one may add the column.
        with self.transaction("immediate"):
            if "poll_meta_recorded" not in {r[1] for r in self.conn.execute("pragma table_info(novels)")}:
                self.conn.execute("alter table novels add column poll_meta_recorded integer not null default 0")
        with self.transaction("immediate"):
            for k, v in DEFAULT_SETTINGS.items():
                self.conn.execute(
                    "insert or ignore into settings(key, value_json, updated_at) values(?,?,?)",
                    (k, json.dumps(v), now()),
                )
            if self.conn.execute("select 1 from settings where key = ?", (SCRAPE_DEFAULTS_MIGRATION,)).fetchone() is None:
                for key, old in OLD_SCRAPE_DEFAULTS.items():
                    row = self.conn.execute("select value_json from settings where key = ?", (key,)).fetchone()
                    try:
                        current = json.loads(row["value_json"]) if row else None
                    except ValueError:
                        current = None
                    if current == old:
                        self.conn.execute(
                            "update settings set value_json = ?, updated_at = ? where key = ?",
                            (json.dumps(DEFAULT_SETTINGS[key]), now(), key),
                        )
                self.conn.execute(
                    "insert into settings(key, value_json, updated_at) values(?,?,?)",
                    (SCRAPE_DEFAULTS_MIGRATION, json.dumps(True), now()),
                )
            if self.conn.execute("select 1 from settings where key = ?", (PROVIDER_MIGRATION,)).fetchone() is None:
                row = self.conn.execute("select value_json from settings where key = 'provider'").fetchone()
                try:
                    current = json.loads(row["value_json"]) if row else None
                except ValueError:
                    current = None
                if isinstance(current, dict) and "providers" not in current:
                    from app.llm import normalize_provider_settings

                    migrated = normalize_provider_settings(current)
                    if migrated != current:
                        self.conn.execute(
                            "update settings set value_json = ?, updated_at = ? where key = 'provider'",
                            (json.dumps(migrated), now()),
                        )
                self.conn.execute(
                    "insert into settings(key, value_json, updated_at) values(?,?,?)",
                    (PROVIDER_MIGRATION, json.dumps(True), now()),
                )

    @contextmanager
    def read(self):
        """A read that cannot be handed a stale snapshot."""
        with self.transaction("immediate"):
            yield

    @contextmanager
    def write_transaction(self):
        """`BEGIN IMMEDIATE`: the shape for a decision — read a row, change it, no race."""
        with self.transaction("immediate"):
            yield

    @contextmanager
    def transaction(self, mode: str = "deferred"):
        with self.lock:
            if self.txn_owner == threading.get_ident():
                # Nested on the owning thread: a savepoint, not a second BEGIN.
                # The outer transaction's lock governs; the inner one rolls back alone.
                # The depth only moves once the savepoint exists, so a failed
                # SAVEPOINT leaves the bookkeeping as it was.
                name = f"armarium_sp_{self.txn_depth}"
                self.conn.execute(f"SAVEPOINT {name}")
                self.txn_depth += 1
                try:
                    yield
                except BaseException:
                    self.conn.execute(f"ROLLBACK TO SAVEPOINT {name}")
                    self.conn.execute(f"RELEASE SAVEPOINT {name}")
                    raise
                else:
                    self.conn.execute(f"RELEASE SAVEPOINT {name}")
                finally:
                    self.txn_depth -= 1
                return
            # The owner/depth are only claimed once BEGIN has landed: a failed
            # BEGIN must not leave this thread believing it owns a transaction.
            self.conn.execute(f"begin {mode}")
            was, self.txn_owner = self.txn_owner, threading.get_ident()
            self.txn_depth = 1
            try:
                yield
            except BaseException:
                self.conn.execute("rollback")
                raise
            else:
                self.conn.execute("commit")
            finally:
                self.txn_depth = 0
                self.txn_owner = was

    def close(self) -> None:
        self.conn.close()

    # --- settings ---------------------------------------------------------

    def _own(self):
        """The context in which this statement's transaction commits."""
        return nullcontext() if self.in_txn else self._auto()

    @contextmanager
    def _auto(self):
        """The statement-level transaction `write()` opens when nobody else has one."""
        with self.transaction():
            yield

    @property
    def busy(self) -> bool:
        """True when this thread is inside `with db.lock:`."""
        return self.lock._is_owned()

    def write(self, sql: str, params: tuple | list = ()) -> None:
        """One statement, committed, inside the connection lock. Every writer uses this."""
        with self._own():
            self.conn.execute(sql, params)

    def changed(self, sql: str, params: tuple | list = ()) -> int:
        """`write()` when the caller wants a row count: `update … where …` and `delete`."""
        with self._own():
            return self.conn.execute(sql, params).rowcount

    def write_many(self, sql: str, rows: list[tuple]) -> None:
        """`write()` for a batch. Same rules; used by findings and annotations."""
        with self._own():
            self.conn.executemany(sql, rows)

    def insert(self, sql: str, params: tuple | list = ()) -> int:
        """`write()` when the caller needs the new rowid."""
        with self._own():
            return self.conn.execute(sql, params).lastrowid

    def setting(self, key: str):
        """A read takes the lock too, and that is not shyness about concurrency."""
        with self.lock:
            row = self.conn.execute("select value_json from settings where key = ?", (key,)).fetchone()
            return json.loads(row["value_json"]) if row else DEFAULT_SETTINGS.get(key)

    def set_setting(self, key: str, value) -> None:
        self.write(
            "insert into settings(key, value_json, updated_at) values(?,?,?) "
            "on conflict(key) do update set value_json = excluded.value_json, "
            "updated_at = excluded.updated_at",
            (key, json.dumps(value), now()),
        )

    # --- events -----------------------------------------------------------

    def event(self, type_: str, message: str, novel_id: int | None = None, chapter_id: int | None = None) -> None:
        self.write(
            "insert into events(novel_id, chapter_id, type, message, created_at) values(?,?,?,?,?)",
            (novel_id or None, chapter_id or None, type_, message, now()),
        )

    def recent_events(self, limit: int = 50, novel_id: int | None = None) -> list[sqlite3.Row]:
        if novel_id is None:
            return list(self.conn.execute("select * from events order by id desc limit ?", (limit,)))
        return list(self.conn.execute("select * from events where novel_id = ? order by id desc limit ?", (novel_id, limit)))

    def prune_history(self, *, floor_s: float | None = None, cap_rows: int | None = None, ts: float | None = None) -> dict[str, int]:
        """Retire what grows with time rather than with the library, and say how many rows went.

        The event log, and the finished asks to a site: a poll is enqueued every interval for as long
        as the book is on the shelf, a metadata job on every ingest, and a site that keeps
        failing writes an event per try. Whichever
        bound is crossed retires the row, and the cap is the harder of the two — a row past the cap
        goes even when it is young.

        Nothing else is a candidate, and that is deliberate: a chapter is translated once, so
        `translate` and `library` rows and every `agent_runs` row are the size of the shelf, and
        decisions are read off them. `agent_result` counts `translate` rows to bound shape retries
        and `library` rows to send the librarian once per chapter, and `_review_number` counts done
        reviewer runs — retiring one of those is how a chapter ends up translated a second time. Live
        work stays (`ready`/`claimed`); every terminal state of the three ask types goes when it is
        old or past the cap, `done` and `parked` and `failed` alike — a parked or failed ask a month
        old is a dead row, and keeping it only makes `_enqueue_metadata` treat a superseded failure
        as the newest record. The one hold that is not dead is an archive's: `park_ready_for_novel`
        parks with an `archived:` reason and un-archiving reverses exactly that, so those stay.
        """
        floor = RETAIN_FLOOR_S if floor_s is None else floor_s
        cap = RETAIN_CAP_ROWS if cap_rows is None else cap_rows
        cutoff = (now() if ts is None else ts) - floor
        marks = ",".join("?" * len(PRUNE_JOB_TYPES))
        terminal = f"state in ('done', 'parked', 'failed') and type in ({marks}) and not (state = 'parked' and coalesce(last_error, '') like 'archived:%')"
        with self.write_transaction():
            return {
                "events": self.changed(
                    "delete from events where created_at < ? or id not in (select id from events order by id desc limit ?)",
                    (cutoff, max(0, int(cap))),
                ),
                "jobs": self.changed(
                    f"delete from jobs where {terminal} and (finished_at < ? "
                    f"or id not in (select id from jobs where {terminal} order by id desc limit ?))",
                    (*PRUNE_JOB_TYPES, cutoff, *PRUNE_JOB_TYPES, max(0, int(cap))),
                ),
            }
