"""SQLite index + job queue.

The DB is the queue: workers claim a row atomically under BEGIN IMMEDIATE, so a crash
mid-chapter cannot corrupt a novel and replay is safe (every step is idempotent: the
blob is content-addressed, the row's "current" pointer is flipped last).

No caps live here. tokens_in/tokens_out are counters to be read, not enforced.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path

SCHEMA_VERSION = 1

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
  politeness_tier text not null default 'safe',
  fix_rounds integer not null default 4,
  tokens_in integer not null default 0,
  tokens_out integer not null default 0,
  adapter_id text,
  cover_path text,
  bulk_path text,                               -- whole-novel TXT as downloaded (bulk-first sites)
  bulk_sha256 text,
  bulk_bytes integer,
  last_read_number integer                      -- drives queue priority: reading now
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
  glossary_version integer,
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

create table if not exists glossary (
  id integer primary key,
  novel_id integer not null references novels(id) on delete cascade,
  term text not null,
  aliases_json text not null default '[]',
  target text,
  gender text not null default 'unknown',       -- male|female|neutral|unknown|evidence
  gender_evidence_chapter integer,
  role text, notes text,
  source text not null default 'auto',          -- auto|user
  locked integer not null default 0,
  glossary_version integer not null default 1,
  updated_at real not null,
  unique (novel_id, term)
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

create table if not exists synopses (
  id integer primary key,
  novel_id integer not null references novels(id) on delete cascade,
  chapter_id integer references chapters(id) on delete cascade,
  summary text
);

create table if not exists jobs (
  id integer primary key,
  type text not null,                           -- scrape|translate|review|fix|poll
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

create table if not exists pronoun_evidence (
  id integer primary key,
  novel_id integer not null references novels(id) on delete cascade,
  glossary_id integer references glossary(id) on delete cascade,
  chapter_id integer references chapters(id) on delete cascade,
  token text not null,                          -- 他|她|它
  context_excerpt text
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

# Columns added after the first release of the schema, backfilled by DB.migrate().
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
    ("agent_runs", "queue_job_id", "integer"),
    ("jobs", "not_before", "real"),
]

# A dev database may also be missing a table that was added after it was opened. `CREATE TABLE IF NOT
# EXISTS` in the schema covers that, but a table that arrived *with a column* keeps the old shape, and
# the failure is an `OperationalError: no such column` from a submit listener on a laptop — so the
# columns that were added to already-existing tables are listed above and re-checked here.


DEFAULT_SETTINGS: dict[str, object] = {
    "provider": {
        "base_url": "https://llm.pietrasik.top/v1",
        # Verified against the real router: llm.pietrasik.top serves "default" and
        # "Qwen3.8-Flash-Next"; "radiance" is the router's own name, not a model id.
        "model": "default",
        "api_key_env": "ARMARIUM_LLM_API_KEY",
        "extra_headers": {},
        "concurrency": 3,  # a setting, not a ceiling
        "run_window": None,  # e.g. {"start": "22:00", "end": "08:00"}
        # 0 = no client timeout. A thinking model with a whole window to fill can take
        # minutes per call, and a client that gives up mid-answer loses a chapter that was
        # going to answer; the worker's own shutdown and the retry loop are the bounds.
        "timeout_s": 1800,
        # off | auto | on. auto (the default) sends nothing and lets the model think; if it
        # spends the entire budget thinking and returns no text, the call is re-asked
        # without thinking and the chapter records that it happened. Measured on this
        # router with a real chapter: thinking on used 40 000/40 000 output tokens and
        # produced nothing, thinking_budget was ignored, only "do not think" translated
        # (16 s vs 46 s). The choice is the operator's, in the Settings panel.
        "thinking": "auto",
        # How roles are run: "chat" asks the router for one completion per role, "pi" hands each
        # role a directory and a tool set inside the scraper VM. `roles` below can name a runtime
        # per role, which is how the roles are cut over one at a time.
        # "pi" is what the app ships with, because it is what the design is: the roles read a job
        # directory, use tools and answer with files, and the loop has been run end to end through a
        # real guest to a chapter that finished `final`. "chat" stays as the escape hatch for a box
        # that is down — and a fresh install with no scraper VM parks its jobs with a visible reason
        # rather than quietly translating somewhere the design does not intend.
        "runtime": "pi",
        # How long the guest may keep one agent run before the app stops waiting for an answer
        # that will not come. Long by design: a chapter of translation with thinking on is minutes,
        # and the alternative (a short bound) fails the chapters that were going to work.
        "agent_timeout_s": 3600,
        # How many times a job may be sent again after a run goes silent. Each one is a model call
        # paid for, and a box that keeps dying is something to fix rather than something to retry:
        # past this bound the job is parked with the reason, for a human to read.
        "agent_redispatch": 2,
        # How many agent runs the box may have at once. The guest's own
        # `ARMARIUM_GUEST_CONCURRENCY` has to say the same number or the extra jobs queue inside
        # the box instead of the queue. The worker dispatches one job at a time today, so this is
        # the gate that makes a bigger number mean something when it stops being one - and the
        # reason to keep it at 1 while one model is loaded at a time: a second role's model would
        # evict the first from the GPU.
        "agent_concurrency": 1,
        # --- the adapter pipeline ---------------------------------------------------------------
        # How many draft -> execute -> review rounds a site gets before the novel is parked with the
        # findings attached. A model that cannot read a site is not improved by a fourth attempt, and a
        # loop that ends only when it succeeds is a loop that spends money forever.
        "adapter_rounds": 3,
        # How many pages the drafter is shown. This counts pages *kept*, not requests: a site whose
        # footer links all 404 should still deliver its chapters, and a drafter given one chapter page is
        # being asked to describe a book from a paragraph.
        "adapter_evidence_pages": 5,
        # How long one page walk may take. The walk *sleeps* between pages, so this is the tier's spacing
        # times the page count with room to spare — on `normal` (30-90 s apart) eight pages can take a
        # quarter of an hour. Set it lower than that and it does not save time, it delivers a shorter
        # draft and a report that says so. 0 means no wall-clock bound: the page count is the only stop.
        "adapter_evidence_budget_s": 900,
        # Which politeness tier an unfamiliar site gets while there is no adapter to ask. `safe` wants two
        # to six minutes before its first request and an hour after one, which buys the drafter a single
        # page; `aggressive` (10-25 s) is only something to point at a site you are on speaking terms
        # with. An unknown name is refused by the guest rather than silently retuned.
        "adapter_evidence_tier": "normal",
        # No output cap: a request asks for the context window minus its prompt. Name a
        # number here only if you want one; context_window=None learns the real value
        # from the router's own /models answer at preflight.
        "max_output_tokens": None,
        "context_window": None,
        # Which model answers per role, e.g. {"translator": {"model": "Qwen4-35B"},
        # "reviewer": {"model": "Qwen3.8-27B"}}. The fast model drafts, the thorough one
        # judges; what each is shown and how big its ask is stay shared. The librarian belongs here
        # too and should be pointed at the cheap model: it runs once per chapter and decides spellings
        # rather than writing prose.
        # `synopsis` is pinned to chat on purpose: it has no role brief, and a role with no brief must
        # not be handed a directory and told to work out what a synopsis is.
        "roles": {"synopsis": {"runtime": "chat"}},
    },
    "fix_rounds": 4,
    "politeness_tier": "safe",
    # One request per site per this many seconds, tracked in `site_contacts`, plus up to ±25% jitter
    # (see `repo.SITE_PACE_JITTER`): the operator set four minutes, and asked for it to be noisy rather
    # than metronomic. What this paces is *asking a site something*, not pages — a bulk download is one
    # ask for the whole novel, a re-poll is one, and a page crawl gets `scrape_batch` pages per ask.
    # Four minutes therefore feeds a 292-page book in twelve visible visits (~50 minutes) instead of
    # twelve days, which is the difference between a bound someone runs and a bound someone disables.
    # Zero is no pacing, which a test suite of a mock site needs to be able to say out loud.
    "site_request_gap_s": 240,
    # How many pages one visit to a site may fetch, so that a book with no whole-novel download
    # (a page-per-chapter site: 292 pages, one request each) is a queue of bounded visits instead of one
    # ten-hour job on a box that is designed to be disposable. It bounds *pages fetched*, never
    # chapters stored: a bulk file that already arrived is stored whole whatever this says, because
    # truncating it would lose the book and re-download it every hour forever. 0 = one visit fetches
    # everything the site lists.
    "scrape_batch": 25,
    # Seconds one visit may spend. Pages per visit is half the bound and the politeness tier is the
    # other half: 25 pages at the `safe` tier is seventy minutes of a call the app has already given up
    # on, so the guest stops itself here instead - and never has a second visit dispatched onto a host
    # the first is still fetching. Kept below the dispatch timeout, which waits this plus two minutes.
    "scrape_visit_budget_s": 420,
    # Previous chapters go into the prompt whole. Set a number to clip them.
    "context_chars": None,
    # The size of one translate ask, in English words. A long chapter is rendered in
    # segments of roughly this size — each call still sees the whole chapter and the
    # previous ones, and is asked for one delimited span — because output length is what
    # makes a translation drift, not input length. 0 = one call per chapter.
    "translate_chunk_words": 1500,
}


def now() -> float:
    return time.time()


@dataclass
class DB:
    """One connection, guarded: the API runs on several threads and the worker shares the
    process, so a transaction is a critical section here (BEGIN IMMEDIATE is what makes
    job claiming exclusive between processes)."""

    path: str
    conn: sqlite3.Connection
    lock: threading.RLock = field(default_factory=threading.RLock)
    #: The thread inside `transaction()`, or None. `write()` uses it to decide whether it owns the
    #: commit, and it is a thread *identity* rather than a boolean because a boolean cannot say whose
    #: transaction it is: a second thread that read "yes, a transaction is open" would join one it had
    #: no part in, and a rollback by the first thread would take the second's write with it.
    txn_owner: int | None = None

    @property
    def in_txn(self) -> bool:
        """True when *this* thread is inside `transaction()`."""
        return self.txn_owner == threading.get_ident()

    @classmethod
    def open(cls, path: str | Path) -> DB:
        p = Path(path)
        if str(p) != ":memory:":
            p.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(p), isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("pragma journal_mode = WAL")
        conn.execute("pragma foreign_keys = on")
        conn.execute("pragma busy_timeout = 5000")
        db = cls(str(p), conn)
        db.init()
        return db

    def migrate(self) -> None:
        """Add columns added since a dev database was created. Cheap and idempotent: the
        schema is one file, and a laptop database should never have to be thrown away."""
        for table, column, decl in ADDABLE_COLUMNS:
            have = {r["name"] for r in self.conn.execute(f"pragma table_info({table})")}
            if have and column not in have:
                self.conn.execute(f"alter table {table} add column {column} {decl}")

    def init(self) -> None:
        # executescript() commits on its own, so it never goes inside transaction().
        self.conn.executescript(SCHEMA)
        self.migrate()
        with self.transaction("immediate"):
            got = self.conn.execute("select value from meta where key = 'schema_version'").fetchone()
            if got is None:
                self.conn.execute(
                    "insert into meta(key, value) values('schema_version', ?)", (str(SCHEMA_VERSION),)
                )
            for k, v in DEFAULT_SETTINGS.items():
                self.conn.execute(
                    "insert or ignore into settings(key, value_json, updated_at) values(?,?,?)",
                    (k, json.dumps(v), now()),
                )

    @contextmanager
    def read(self):
        """A read that cannot be handed a stale snapshot.

        WAL gives a reader the database as of the last commit *before its own read transaction
        began*, and an open `BEGIN IMMEDIATE` (a job claim) keeps that snapshot pinned while it runs.
        A reader that starts inside it therefore sees a world in which work the claim committed
        milliseconds ago has not happened. `BEGIN IMMEDIATE` on the reader's side cannot share that
        snapshot: sqlite makes it wait for the writer, and the first read after it sees the commit.
        Cheap when there is no writer, and correct when there is.
        """
        with self.transaction("immediate"):
            yield

    @contextmanager
    def write_transaction(self):
        """`BEGIN IMMEDIATE`: the shape for a decision — read a row, change it, no race.

        Named for what it is for, because the other shape matters just as much. This one holds a
        *write* transaction open across everything nested inside it, and WAL readers are pinned to
        the snapshot from before it began. So nothing that waits for another machine belongs in it:
        claiming a job is the right use, and posting that job to the scraper VM from inside the claim
        is the wrong one — the box answers on another thread within milliseconds, and its answer
        cannot see the run row the claim wrote, so a finished translation comes back as "unknown
        job". Keep the transaction around the `update`, and let the handler run after it commits.
        """
        with self.transaction("immediate"):
            yield

    @contextmanager
    def transaction(self, mode: str = "deferred"):
        # The lock is taken *before* the transaction state is read or written, and that ordering is
        # the whole point. It used to be the other way round: this thread set `in_txn = False`, then
        # queued for the lock; another thread read that `False`, opened a transaction of its own, and
        # this one issued `begin` inside it — "cannot start a transaction within a transaction",
        # raised in whichever thread lost the race, and seen in the offline suite as a warning from a
        # thread nobody was watching while the mock VM posted an answer home.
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
        """The context in which this statement's transaction commits.

        Inside an explicit `db.transaction(...)` the caller's work commits as a unit, and opening a
        second one here would commit a job claim half-finished; `self.conn` then does nothing on
        exit except end the statement. Otherwise the lock plus `self.conn` is the whole unit of
        work, which is the point: a statement written by the worker must be visible to the submit
        listener's thread the moment it returns, and `execute()` alone waits for some later,
        unrelated commit — possibly in another thread. `RLock` is reentrant, so taking it here when
        the caller already holds it costs nothing.
        """
        return nullcontext() if self.in_txn else self._auto()

    @contextmanager
    def _auto(self):
        """The statement-level transaction `write()` opens when nobody else has one.

        `execute()` starts no transaction of its own here, so this is what makes a single statement
        durable. It is *deferred*, not immediate, on purpose: a write that has to wait behind an open
        `BEGIN IMMEDIATE` (a job claim) must not block for the claim's whole duration and must not
        die at `busy_timeout` — the claim will not read the row this write makes, and the worker is
        not waiting for it either. `pragma busy_timeout` still covers the write-lock handover.

        This is the property the scraper VM's answer depends on. The worker claims a job, writes an
        `agent_runs` row, and only then POSTs the job to the box; the box answers in milliseconds and
        the submit listener must find that row. If the claim's write transaction were still open —
        as it was when `claim()` wrapped the whole handler — WAL readers see the state from before it
        began, and the answer to a finished translation is "unknown job".
        """
        with self.transaction():
            yield

    @property
    def busy(self) -> bool:
        """True when this thread is inside `with db.lock:`.

        `with self.conn` commits on exit, so a helper called inside a caller's transaction must not
        open another one — `busy` is how it says "I am already inside, commit without me".
        """
        return self.lock._is_owned()

    def write(self, sql: str, params: tuple | list = ()) -> None:
        """One statement, committed, inside the connection lock. Every writer uses this.

        Three reasons, in ascending order of how much time they cost:

        * `execute()` alone leaves the statement in an open transaction that commits whenever the
          next `with db.conn:` happens to run — which may be in another thread, seconds later. A
          `pi` result posted back to the machine listener reads the run row the worker inserted a
          moment before; uncommitted means "unknown job", and the draft is thrown away.
        * Without the lock, two threads driving one connection raise "Recursive use of cursors not
          allowed", which arrives as an HTTP 500 on the listener and a chapter stuck in `queued`.
        * It makes "who may change the database" a single grep.
        """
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
        """A read takes the lock too, and that is not shyness about concurrency.

        The connection is shared and a write may be sitting inside an open transaction on another
        thread; reading in the middle of it hands the reader a half-applied database. Taking a lock
        we already hold costs nothing, and taking it when the writer is a *different* thread is what
        makes `set_setting` followed by `setting` mean something.
        """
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
    #
    # Every one of these helpers takes the connection lock and commits. The docstring on `DB` says
    # the API runs on several threads and the worker shares the process, and this module *is* the
    # most concurrent code in it: a `pi` result arrives on the submit listener's thread at the same
    # moment the worker is writing chapter state. Two threads driving one sqlite3 connection is a
    # "Recursive use of cursors not allowed" and an HTTP 500, which is a bug report that cannot be
    # reproduced, and one dropped event is a chapter whose history has a hole in it.

    def event(
        self, type_: str, message: str, novel_id: int | None = None, chapter_id: int | None = None
    ) -> None:
        # `or None`, because 0 means "not about a chapter" in the payload world (`int(x or 0)` is how
        # every job row is read) and `events.chapter_id` carries a foreign key. A run about a *host* —
        # the adapter pipeline — has no chapter to point at, and recording the sentence about it should
        # not be the thing that fails.
        self.write(
            "insert into events(novel_id, chapter_id, type, message, created_at) values(?,?,?,?,?)",
            (novel_id or None, chapter_id or None, type_, message, now()),
        )

    def recent_events(self, limit: int = 50, novel_id: int | None = None) -> list[sqlite3.Row]:
        if novel_id is None:
            return list(self.conn.execute("select * from events order by id desc limit ?", (limit,)))
        return list(
            self.conn.execute(
                "select * from events where novel_id = ? order by id desc limit ?", (novel_id, limit)
            )
        )
