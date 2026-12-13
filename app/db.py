"""SQLite index + job queue."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path

SCHEMA_VERSION = 2

SCHEMA = """
create table if not exists novels (
  id integer primary key,
  url text not null unique,
  title text, author text, synopsis text,
  status text,                                  -- the site's own words: 已完结 / 连载中
  complete integer not null default 0,          -- derived: completed novels are never re-polled
  state text not null default 'queued',        -- queued|probing|scraping|translating|up-to-date|paused|blocked
  progress text,                                -- human-readable stage summary
  created_at real not null,
  last_poll real,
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

create table if not exists site_contacts (
  host text primary key,                         -- netloc of the site, lower case
  last_at real not null,                         -- when the guest was last told to fetch it
  next_at real,                                  -- when it may be asked again (the bound + jitter)
  fetches integer not null default 1,
  last_job_id integer
);

create table if not exists sessions (
  id integer primary key,
  kind text not null,                           -- adapter-authoring|scrape-batch
  novel_id integer references novels(id) on delete cascade,
  adapter_id text,
  pi_session_id text,
  state text not null default 'running',
  created_at real not null,
  finished_at real,
  exit_code integer,
  provenance_json text
);

create table if not exists events (
  id integer primary key,
  novel_id integer references novels(id) on delete cascade,
  chapter_id integer references chapters(id) on delete cascade,
  type text not null,
  message text,
  created_at real not null
);

create table if not exists allowlist (
  id integer primary key,
  domain text not null unique,
  note text,
  added_at real not null,
  applied_at real                               -- last time the guest confirmed it
);

create table if not exists settings (
  key text primary key,
  value_json text not null,
  updated_at real not null
);

create table if not exists adapters (
  id integer primary key,
  site_id text not null,
  adapter_version text not null,
  hosts_json text not null default '[]',
  state text not null default 'active',         -- active|quarantined|pinned-out|retired
  source text not null default 'repo',          -- repo|agent
  pi_session_id text,
  model text,
  created_at real not null,
  diff_path text,
  unique (site_id, adapter_version)
);

create table if not exists library_index (
  novel_id integer not null references novels(id) on delete cascade,
  term text not null,                            -- the source-language name
  target text,                                   -- the spelling the translation must use
  kind text not null default 'term',             -- person|place|org|technique|item|term|other
  literal text,                                  -- what the name means: 天材阁 → "Heavenly Material"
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
  state text not null default 'dispatched',     -- dispatched|done|refused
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

create table if not exists meta (key text primary key, value text);
"""

ADDABLE_COLUMNS: list[tuple[str, str, str]] = [
    ("site_contacts", "next_at", "real"),
    ("novels", "status", "text"),
    ("novels", "complete", "integer not null default 0"),
    ("novels", "bulk_path", "text"),
    ("novels", "bulk_sha256", "text"),
    ("novels", "bulk_bytes", "integer"),
    ("translations", "tokens_in", "integer not null default 0"),
    ("translations", "tokens_out", "integer not null default 0"),
    ("novels", "library_path", "text"),
    ("library_index", "kind", "text not null default 'term'"),
    ("library_index", "literal", "text"),
    ("novels", "archived", "integer not null default 0"),
    ("agent_runs", "queue_job_id", "integer"),
    ("jobs", "not_before", "real"),
]

DEFAULT_SETTINGS: dict[str, object] = {
    "provider": {
        "base_url": "https://llm.pietrasik.top/v1",
        "model": "default",
        "api_key_env": "ARMARIUM_LLM_API_KEY",
        "extra_headers": {},
        "concurrency": 3,
        "run_window": None,
        "timeout_s": 1800,
        "agent_timeout_s": 3600,
        "agent_redispatch": 2,
        "agent_concurrency": 2,
        # --- the adapter pipeline ---------------------------------------------------------------
        "adapter_rounds": 3,
        "adapter_evidence_pages": 5,
        "adapter_evidence_budget_s": 900,
        "max_output_tokens": None,
        "context_window": None,
        "roles": {},
    },
    "fix_rounds": 4,
    "site_request_gap_s": 240,
    "scrape_batch": 25,
    "scrape_visit_budget_s": 420,
}


def now() -> float:
    return time.time()


@dataclass
class DB:
    path: str
    conn: sqlite3.Connection
    lock: threading.RLock = field(default_factory=threading.RLock)
    txn_owner: int | None = None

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

    def _missing_columns(self) -> list[tuple[str, str, str]]:
        pending = []
        for table, column, decl in ADDABLE_COLUMNS:
            have = {r["name"] for r in self.conn.execute(f"pragma table_info({table})")}
            if have and column not in have:
                pending.append((table, column, decl))
        return pending

    def migrate(self) -> None:
        # The ui, submit and worker processes all open this file in the same second: unchecked, two
        # of them can both see a column missing and both add it, and the loser dies on boot with
        # "duplicate column name". The re-check under a write transaction is what makes it one.
        pending = self._missing_columns()
        if pending:
            with self.write_transaction():
                for table, column, decl in self._missing_columns():
                    self.conn.execute(f"alter table {table} add column {column} {decl}")

    def init(self) -> None:
        # executescript() commits on its own, so it cannot go inside transaction()
        self.conn.executescript(SCHEMA)
        self.migrate()
        with self.transaction("immediate"):
            got = self.conn.execute("select value from meta where key = 'schema_version'").fetchone()
            if got is None:
                self.conn.execute("insert into meta(key, value) values('schema_version', ?)", (str(SCHEMA_VERSION),))
            for k, v in DEFAULT_SETTINGS.items():
                self.conn.execute(
                    "insert or ignore into settings(key, value_json, updated_at) values(?,?,?)",
                    (k, json.dumps(v), now()),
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
            was, self.txn_owner = self.txn_owner, threading.get_ident()
            self.conn.execute(f"begin {mode}")
            try:
                yield
            except BaseException:
                self.conn.execute("rollback")
                raise
            else:
                self.conn.execute("commit")
            finally:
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
        """`write()` when the caller wants the new rowid."""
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
