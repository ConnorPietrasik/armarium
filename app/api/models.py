"""The API's response shapes: the wire's contract, written down.

Every model here is a VIEW of a payload a producer builds by hand — a `dict(row)`
over a sqlite row, a listing assembled in the route. They DESCRIBE and never
enforce: `responds()` documents with `responses` and never `response_model`, so
the producer's dict is the wire, key for key, and the tests check the pair against
real producer output. Three rules:

* `extra="forbid"` makes the check two-way — a producer emitting a key this file
  has not caught up with fails the suite. `Progress` alone opens what this file
  cannot close: a chapter's progress counts, keyed by states a novel happens to have.
* Required means the producer always emits it; a defaulted field means the row
  carries it only sometimes.
* The state vocabularies are `str` on purpose: every setter takes a bare `str`, so
  a `Literal` would promise a closed set the types do not back. The schema's own
  comment names the vocabulary; these comments do too.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

__all__ = [
    "Payload",
    "Error",
    "Ok",
    "Health",
    # shelf
    "Progress",
    "ChapterRow",
    "Event",
    "NovelRow",
    "Novel",
    "ProbedSite",
    "DraftSite",
    "NovelAdded",
    "ProbeFailed",
    "Archived",
    "Resumed",
    "MarkedIncomplete",
    "Paused",
    "Retranslated",
    "Seen",
    "Space",
    "Purged",
    # reading
    "ChapterRevision",
    "Translation",
    "Annotation",
    "Finding",
    "TranslationHistory",
    "Chapter",
    "PinnedName",
    "Names",
    "Current",
    "Note",
    # agents
    "RunArtifact",
    "AgentRun",
    "ChapterRuns",
    # adapters
    "AdapterRow",
    "Adapters",
    "Quarantined",
    # the markdown library
    "CastRow",
    "CastLibrary",
    "CastEntry",
    "CastCreated",
    "CastEdited",
    "CastText",
    "CastRebuilt",
    "CastRenamed",
    # operations
    "Job",
    "SitePace",
    "WorkerState",
    "Drain",
    "Queue",
    "QuietWindow",
    "Settings",
    "Preflight",
    "DoctorCheck",
    "DoctorReport",
    "Retried",
]


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Error(Payload):
    """What every refusal answers: `{"error": …}`, never FastAPI's `detail`."""

    error: str


class Ok(Payload):
    ok: bool


class WorkerState(Payload):
    """How fresh the queue is: `worker_loops` beside `worker_expected` because the
    age alone cannot say whether it is healthy."""

    worker_age_s: float | None
    worker_stale_s: float
    worker_loops: int
    worker_expected: int


class Health(WorkerState):
    """Liveness: the store's free gigabytes, the queue's freshness, and the one route
    the edge gate lets through."""

    ok: bool
    store_free_gb: float


# ---------------------------------------------------------------------- #
# the shelf                                                               #
# ---------------------------------------------------------------------- #


class Progress(Payload):
    """Chapters per state, plus the total. Open on purpose: a state this file has
    not heard of is still a count. `total` is the one key the producer always emits."""

    model_config = ConfigDict(extra="allow")

    total: int


class ChapterRow(Payload):
    """One chapter, as the novel's own listing carries it. `number` is null for an
    extra (番外). `state`: discovered, fetched, extracted, queued, translating,
    candidate, reviewing, fixer, final, rejected, stalled, failed."""

    id: int
    novel_id: int
    number: int | None
    kind: str
    title: str | None
    #: translated title, or null until the metadata job has run
    title_en: str | None
    state: str
    failure_reason: str | None
    current_translation: int | None
    current_revision: int | None
    url: str | None
    adapter_id: str | None
    content_hash: str | None
    word_count: int | None


class Event(Payload):
    """One line of the app's own history — what the stream pushes, too."""

    id: int
    novel_id: int | None
    chapter_id: int | None
    type: str
    message: str | None
    created_at: float


class NovelRow(Payload):
    """A novel on the shelf, with the two numbers the shelf is read by."""

    id: int
    url: str
    title: str | None
    author: str | None
    synopsis: str | None
    #: translated title/author/synopsis, or null until the metadata job has run
    title_en: str | None
    author_en: str | None
    synopsis_en: str | None
    #: the site's own words — 已完结 / 连载中
    status: str | None
    #: derived: a completed novel is scraped once and never polled again
    complete: int
    #: queued|probing|scraping|translating|up-to-date|paused|blocked|drafting
    state: str
    progress: Progress
    created_at: float
    last_poll: float | None
    #: bitmask of source fields a poll probe has recorded — title 1, author 2, synopsis 4 (ingest stamps `last_poll` too)
    poll_meta_recorded: int
    error: str | None
    source_lang: str
    target_lang: str
    fix_rounds: int
    tokens_in: int
    tokens_out: int
    adapter_id: str | None
    bulk_path: str | None
    bulk_sha256: str | None
    bulk_bytes: int | None
    #: the chapter being read now — it drives queue priority
    last_read_number: int | None
    #: newest chapter id looked at: everything above it is new
    seen_chapter_id: int | None
    library_path: str | None
    #: off the shelf: hidden from the list, nothing runs for it, nothing deleted
    archived: int
    new_chapters: int
    #: app.pipeline.anomaly.classify over the stored error
    alert: Literal["park", "flag", "failure"] | None


class Novel(NovelRow):
    """One novel, whole: its chapters in reading order and its own recent events."""

    new_chapters: int | None = None
    chapters: list[ChapterRow]
    events: list[Event]


class ProbedSite(Payload):
    """What the guest's probe found, as much of it as the caller is told."""

    title: str | None
    author: str | None
    #: how many chapter links the probe listed — not the chapters themselves
    chapters: int
    bulk_links: list[str]
    warnings: list[str]


class DraftSite(Payload):
    """A URL whose host no adapter claims: recorded as a draft awaiting a model."""

    site_id: str
    state: Literal["drafting"]
    host: str


class NovelAdded(Payload):
    """One route, three answers — flattened, because a codegen'd client merges a
    union into one class whose required fields no member satisfies: a probed host
    gets `probe`, an unclaimed host `adapter`, a box with no guest `note`.
    `novel_id` is the one key every branch emits."""

    novel_id: int
    probe: ProbedSite | None
    adapter: DraftSite | None = None
    note: str | None = None


class ProbeFailed(Payload):
    """The novel is recorded and queued, and the probe did not come back: 502 when
    the guest refused, 503 when it does not have the adapter loaded yet."""

    novel_id: int
    probe_error: str


class Archived(Payload):
    """Archiving is a flag, three consequences, and nothing deleted: the count is
    the jobs parked (or, un-archiving, re-queued)."""

    ok: bool
    archived: int
    jobs: int


class Resumed(Payload):
    ok: bool
    requeued: int


class MarkedIncomplete(Payload):
    """The operator's override of a completion verdict: the book polls again."""

    ok: bool
    complete: int


class Paused(Payload):
    """A person's stop: the state is set and the novel's chapter work and its
    `scrape`/`metadata` jobs are held from new claims; in-flight runs still drain.
    `held` is the ready work that just stopped being claimable — it is not work taken off
    the queue, it is work waiting on the resume."""

    ok: bool
    held: int


class Retranslated(Payload):
    """The novel is back to its scraped source: the translations, the runs, the jobs and the
    whole library (style.md included) are gone, and every chapter with stored source is
    re-queued. `kept` says what the act deliberately did not touch."""

    ok: bool
    novel_id: int
    title: str
    chapters: int
    queued: int
    translations: int
    runs: int
    library_files: int
    store_files: int
    store_bytes: int
    state: str
    metadata_queued: bool
    kept: list[str]


class Seen(Payload):
    """Opening a novel is looking at its shelf; this is where the badge resets."""

    ok: bool
    seen_chapter_id: int


class Space(Payload):
    """What purging would reclaim, for a confirmation dialog that means something."""

    novel_id: int
    archived: int
    bytes: int
    mb: float
    store_files: int
    store_bytes: int
    #: bytes per store kind (raw|txt|translations|…)
    by_kind: dict[str, int]
    library_files: int
    library_bytes: int
    chapters: int


class Purged(Payload):
    """The one act that destroys stored bytes, and what it was worth."""

    ok: Literal[True]
    novel_id: int
    title: str
    bytes: int
    mb: float
    files: int
    by_kind: dict[str, int]
    chapters: int
    agent_runs: int
    library_files: int
    library_path: str
    events: int
    kept: list[str]


# ---------------------------------------------------------------------- #
# reading                                                                 #
# ---------------------------------------------------------------------- #


class ChapterRevision(Payload):
    """One stored copy of a chapter's source bytes. `fetch_metadata_json` is the
    JSON *column as stored*, not re-encoded; `raw_html_path` is null when a bulk
    download kept no page of its own."""

    id: int
    chapter_id: int
    created_at: float
    raw_html_path: str | None
    extracted_text_path: str | None
    content_hash: str
    fetch_metadata_json: str | None
    adapter_version: str | None


class Translation(Payload):
    """One candidate — or the final — English text of a chapter. `status`:
    candidate, final, stalled."""

    id: int
    chapter_id: int
    revision_id: int
    created_at: float
    model: str | None
    prompt_version: str | None
    target_path: str | None
    completeness_ratio: float | None
    reviewer_verdict_json: str | None
    fix_rounds_used: int
    tokens_in: int
    tokens_out: int
    status: str


class Annotation(Payload):
    """A span of the English text, marked up. `kind`: idiom, measure_word, cultural,
    wordplay, register, name."""

    id: int
    translation_id: int
    span_start: int
    span_end: int
    kind: str
    note: str | None


class Finding(Payload):
    """What a reviewer found wrong with a candidate. `severity`: blocking, cosmetic.
    `kind`: omission, addition, hallucination, wrong_referent, wrong_name,
    wrong_gender, wrong_count, domestication, register, dropped_cultural,
    unannotated_wordplay. `resolved` is the fixer's, not the reviewer's."""

    id: int
    translation_id: int
    iteration: int
    severity: str
    kind: str
    span_start: int | None
    span_end: int | None
    detail: str | None
    resolved: int


class TranslationHistory(Payload):
    """Every candidate this chapter has had, oldest first — the reading view's
    "what changed". The verdict column is the raw JSON text, as stored."""

    id: int
    created_at: float
    model: str | None
    status: str
    fix_rounds_used: int
    reviewer_verdict_json: str | None


class Chapter(Payload):
    """One chapter, whole: the row, its current source revision, and everything
    hanging off its current translation. The four translation fields arrive
    together, and not at all until there is a current translation."""

    id: int
    novel_id: int
    number: int | None
    kind: str
    title: str | None
    #: translated title, or null until the metadata job has run
    title_en: str | None
    state: str
    failure_reason: str | None
    current_translation: int | None
    current_revision: int | None
    url: str | None
    adapter_id: str | None
    content_hash: str | None
    word_count: int | None
    revision: ChapterRevision | None
    translation: Translation | None = None
    annotations: list[Annotation] = []
    findings: list[Finding] = []
    history: list[TranslationHistory] = []


class PinnedName(Payload):
    """A cast entry whose English spelling appears in this text. They come longest
    first (`length` is the spelling's own length), so a client can nest them
    without re-sorting."""

    term: str
    target: str
    literal: str
    kind: str
    role: str
    slug: str
    length: int


class Names(Payload):
    names: list[PinnedName]


class Current(Payload):
    """Promoting one candidate to the chapter's current translation. `previous`
    is the id it displaced, or null when there was none."""

    ok: bool
    previous: int | None


class Note(Payload):
    """One annotation across a whole novel, keyed by chapter number — the
    cultural-notes screen. `span_end` is not here: the screen lists the marks,
    it does not re-render the text."""

    kind: str
    span_start: int
    note: str | None
    chapter: int | None
    translation_id: int


# ---------------------------------------------------------------------- #
# agents                                                                  #
# ---------------------------------------------------------------------- #


class RunArtifact(Payload):
    """One file a run left in the store. `present` false is a 410 on the artifact
    route, not an empty body."""

    name: str
    path: str
    present: bool
    bytes: int


class AgentRun(Payload):
    """One agent run: what was dispatched, what came back, what was refused.
    `state`: dispatched, done, refused. `problems` is open — the guest writes those
    records, so this file cannot close their keys. `files`/`problems`/`directives`
    are the run's JSON columns parsed; `artifacts` is what the route added."""

    job_id: str
    role: str
    novel_id: int | None
    chapter_id: int | None
    revision_id: int | None
    library_digest: str | None
    job_path: str | None
    events_path: str | None
    state: str
    queue_job_id: int | None
    translation_id: int | None
    reason: str | None
    tokens_in: int
    tokens_out: int
    reasoning_tokens: int
    dispatched_at: float
    finished_at: float | None
    files: list[Any] = []
    problems: list[dict[str, Any]] = []
    directives: list[Any] = []
    artifacts: list[RunArtifact] = []


class ChapterRuns(Payload):
    chapter_id: int
    runs: list[AgentRun]


# ---------------------------------------------------------------------- #
# adapters                                                                #
# ---------------------------------------------------------------------- #


class AdapterRow(Payload):
    """The one adapter this system runs for one site. `state`: active, quarantined.
    `source`: manual, agent. `run` is the drafting session's id, truncated to 12.
    `digest` is empty when the row points at nothing the store holds.

    Nothing here says whether this process has executed it. `in_guest` is what the scraper VM says it
    holds for that digest, and `None` when the VM could not be asked.
    """

    site_id: str
    version: str
    state: str
    hosts: list[str]
    source: str
    model: str | None
    run: str
    created_at: float
    digest: str
    stored: bool
    novels: int
    in_guest: bool | None


class Adapters(Payload):
    #: every site the table knows, quarantined ones included
    adapters: list[AdapterRow]


class Quarantined(Payload):
    """Out of service. `changed` is 0 when it was already out of service."""

    site_id: str
    state: Literal["quarantined"]
    changed: int
    version: str | None
    note: str


# ---------------------------------------------------------------------- #
# the markdown library                                                    #
# ---------------------------------------------------------------------- #


class CastRow(Payload):
    """One cast entry as the listing carries it. `locked` names the fields a human
    has decided. `mentions` is a counter and lives in the index, never in the file."""

    slug: str
    term: str
    target: str | None
    aliases: list[str]
    gender: str | None
    role: str | None
    kind: str | None
    literal: str | None
    locked: list[str]
    words: int
    mentions: int
    first_seen: int | None
    last_seen: int | None
    sha256: str | None


class CastLibrary(Payload):
    """A novel's library: every entry, the two files that are not one entry each,
    and the vocabularies the screens pick from. `broken` is a file that could not
    be read — the index is rebuilt around it, never over it."""

    path: str
    #: what `kind` may be: person|place|org|technique|item (a named thing only)
    kinds: list[str]
    #: what `locked` may name
    lockable: list[str]
    #: the sections an agent writes (who)
    agent_slots: list[str]
    slot_words: int
    entries: list[CastRow]
    broken: list[str]
    style: str
    open_questions: str


class CastEntry(CastRow):
    """One entry, whole — with the vocabulary to edit it and the body to send back.
    `sections` is the agent-written body split by slot, `extra` the front-matter
    keys this file does not know."""

    path: str
    kinds: list[str]
    lockable: list[str]
    sections: dict[str, str]
    over_budget: bool
    entry_words: int
    body: str
    extra: dict[str, Any]


class CastCreated(Payload):
    ok: bool
    slug: str
    sha256: str


class CastEdited(Payload):
    ok: bool
    slug: str
    sha256: str
    #: the fields a human has now decided, after this edit
    locked: list[str]


class CastText(Payload):
    """style.md and open-questions.md — the two library files that are not entries."""

    ok: bool
    path: str


class CastRebuilt(Payload):
    novel_id: int
    path: str
    entries: int
    broken: list[str]
    #: index rows whose file is gone
    stale_removed: list[str]


class CastRenamed(Payload):
    """The spelling changed, and the book followed it: `re_rendered` re-rendered
    on the spot, `requeued` needing the agent, `unchanged` with no occurrence,
    `annotations_dropped` the marks that could not be carried across."""

    ok: Literal[True]
    slug: str
    term: str
    previous_target: str
    target: str
    sha256: str
    re_rendered: list[int]
    requeued: list[int]
    unchanged: list[int]
    spellings: list[str]
    annotations_dropped: int


# ---------------------------------------------------------------------- #
# operations                                                              #
# ---------------------------------------------------------------------- #


class Job(Payload):
    """One queued job. `type`: scrape, translate, review, fix, library, poll,
    metadata, adapter_draft, adapter_review. `state`: ready, claimed, done, failed, parked.
    `priority` is lower-first and 0 is the novel being read right now; `payload`
    is the JSON column parsed; `chapter_number`/`chapter_state` are the joined
    chapter."""

    id: int
    type: str
    novel_id: int | None
    chapter_id: int | None
    priority: int
    state: str
    claimed_by: str | None
    claimed_at: float | None
    attempts: int
    last_error: str | None
    not_before: float | None
    created_at: float
    finished_at: float | None
    chapter_number: int | None
    chapter_state: str | None
    payload: dict[str, Any]


class SitePace(Payload):
    """What the app last asked of one site — the ledger the pacer runs on. `due`
    is whether it may be asked again now; `due_in_s` is how long until."""

    host: str
    last_at: float
    next_at: float | None
    fetches: int
    due_in_s: int
    due: bool


class Drain(Payload):
    """An update's hold on the queue, and how much of it is left.

    While the hold is in force no loop claims, and the loops go on beating while the jobs go on
    waiting — which from the outside is exactly what a queue that has stopped looks like.
    `left_s` is the difference: a hold counting down is an update, one that never appears and a
    queue that never moves is a fault.
    """

    held: bool
    left_s: float | None
    by: str | None


class Queue(WorkerState):
    counts: dict[str, int]
    jobs: list[Job]
    sites: list[SitePace]
    drain: Drain


class QuietWindow(Payload):
    """When a site is dark: an opening hour in `tz`, and a length long enough to shape
    the day — `mean_s`/`spread_s`/`open_jitter_s` are half-widths. Every field is
    optional because a stored row carries what an operator wrote and nothing more;
    `PUT /api/settings` refuses a key outside this set."""

    enabled: bool | None = None
    start: str | None = None
    tz: str | None = None
    mean_s: float | None = None
    spread_s: float | None = None
    open_jitter_s: float | None = None


class Settings(Payload):
    """The operator's settings. `provider` is open (a key travels as an env-var
    name); `preflight` is the last probe's result, or null when it has not run."""

    provider: dict[str, Any]
    fix_rounds: int | None
    site_request_gap_s: int | None
    scrape_batch: int | None
    scrape_visit_budget_s: int | None
    quiet_window: QuietWindow | None
    preflight: Preflight | None = None


class Preflight(Payload):
    """Whether the configured model is actually loaded, and how fast it answered.
    `roles` is every model this provider will call, by role; `providers` is the
    per-provider probe result, keyed by provider id."""

    ok: bool
    reason: str
    models: list[str]
    roles: dict[str, str]
    providers: dict[str, dict[str, Any]] = {}
    latency_ms: int | None
    checked_at: float


class DoctorCheck(Payload):
    """One finding. `state`: ok|warn|fail|skip — a skipped check is not a pass."""

    name: str
    state: Literal["ok", "warn", "fail", "skip"]
    detail: str


class DoctorReport(Payload):
    state: Literal["ok", "warn", "fail"]
    checks: list[DoctorCheck]


class Retried(Payload):
    """The chapter is back to `extracted` and a translate job is queued."""

    ok: bool
