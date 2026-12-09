"""The app <-> translation-agent contract: one job directory in, one set of files out.

`app/scrape_contract.py` is the same idea for scraping, and for the same reason: the mock VM and
the real guest must not be allowed to grow two definitions of a wire format while every offline
test stays green. This module is executable documentation — the mock assembles and answers with
exactly this code, and the real guest runner will read the same directory shape back.

A job is a directory, not a prompt. Everything the agent needs is a file (`chapter.md`,
`index.md`, `library/cast/*.md`), because a tool-using agent reads what it needs instead of
having a whole cast pasted into its context, and because a directory can be kept beside the run's
JSONL log and answer "what was it actually shown" months later.

Two rules hold the security story together, and both are here rather than in a prompt:

* **Nothing writable leaves the app.** The library is copied in read-only, the real one is not in
  the VM at all, and what comes back is a *proposal* that `read_back` refuses on paths, size, and
  the deterministic checks below. The app stays the only writer of SQLite, the object store and
  the library files.
* **The checks are deterministic.** Untranslated CJK, a leaked marker, a paragraph that vanished,
  a locked name spelled a second way: none of these need a model to notice, and a reviewer model's
  opinion about them is not evidence. The ones that need judgement come from the reviewer role.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from app import agent_config
from app.library import index as library_index
from app.library.layout import CAST as _CAST_DIR_NAME
from app.library.layout import Library

# Job types that name an agent role one-for-one. `translate` is a translator run and `review` is a
# reviewer run; the *runtime* says whether that run is a completion or an agent, so a role is cut
# over by settings and not by a code change. `library` is the librarian run: it is not asked for by a
# human pressing a button but queued by the chapter loop when a chapter becomes `final`, because the
# names a chapter learned are worth filing while the chapter is still the freshest thing anyone knows
# about them. `synopsis` has no job type and no brief, so it is not a role; a novel's synopsis is
#: scraped site text (`novels.synopsis`), and a chapter-level summary an agent writes is a library file.
JOB_ROLE = {
    "translate": "translator",
    "review": "reviewer",
    "fix": "fixer",
    "library": "librarian",
    # The adapter pipeline. One job type per role, because `JOB_ROLE` is a one-for-one map and a job
    # type that could be either of two roles is a job the worker cannot assemble. The check step of the
    # same pipeline is `adapter_check`, and it has no role: it runs code, not a model.
    "adapter_draft": "adapter_drafter",
    "adapter_review": "adapter_reviewer",
}

# What each role is asked to produce. `out/library/` is a directory because the librarian proposes
# whole files; the app decides whether any of them are true. The prefix is a directory *mirror* of the
# one the role was shown (`library/`), so a proposed path is the path it read, and the digest it was
# shown is the digest the write is checked against — a file a human edited during the run is refused,
# not overwritten.
LIBRARY_IN = "library/"
LIBRARY_OUT = "out/library/"
#: what a drafted adapter arrives as, and what the drafter's account of it is
ADAPTER_OUT = "out/adapter.py"
ADAPTER_REPORT = "out/report.md"
ROLE_OUTPUTS: dict[str, list[str]] = {
    "translator": ["draft.md"],
    "reviewer": ["findings.md"],
    "fixer": ["draft.md"],
    "librarian": [LIBRARY_OUT],
    # A drafted adapter and a report on what it decided. The report is not decoration: the reviewer
    # reads it against the pages, and "every selector here is quoted from a page I was given" is a
    # claim that can be checked line by line only if the claim is written down.
    "adapter_drafter": [ADAPTER_OUT, ADAPTER_REPORT],
    # The adapter reviewer answers in the same shape as the translation reviewer, so one parser, one
    # UI list, and one meaning of the word `blocking`.
    "adapter_reviewer": ["findings.md"],
}

#: The roles that build a site adapter rather than translate a chapter. Named because three places
#: branch on it - the submit listener, the worker, and the UI's account of what is running.
ADAPTER_ROLES = ("adapter_drafter", "adapter_reviewer")

# The library directory inside a job. Named here because three documents describe it — the index
# line ("read cast/<term>.md"), the role briefs (`library/`) and `assemble()` — and they must agree.
CAST_DIR = f"library/{_CAST_DIR_NAME}/"
# What pi 1.8.0 declares. `bash` is in pi's default selection and is deliberately absent here: this
# is the list the contract gate checks role allowlists against, so a tool a future pi adds does not
# become available to a translator by accident.
PI_TOOLS = frozenset({"read", "grep", "find", "ls", "edit", "write"})
# Files the app puts in the job directory. Anything else the agent wrote is not read.
INPUT_FILES = (
    "brief.md",
    "chapter.md",
    "index.md",
    "style.md",
    "job.json",
    "findings.md",
    "checks.json",
    ADAPTER_OUT,
    "pages/",
    "examples/",
    "contract/",
    "samples/",
    "previous/",
)

#: The one input whose absence makes a run worthless, per role. The guest refuses before it forks: a
#: translator with no chapter is a wasted spend, and an adapter drafter with no pages is a model
#: inventing selectors out of the shape of its own expectations. A trailing "/" means a directory.
ROLE_REQUIRED_INPUT = {
    "translator": "chapter.md",
    "reviewer": "chapter.md",
    "fixer": "chapter.md",
    "librarian": "chapter.md",
    "adapter_drafter": "pages/",
    "adapter_reviewer": "pages/",
}


def required_input(role: str) -> str:
    """What a role must be shown, or the run should never have started."""
    return ROLE_REQUIRED_INPUT.get(role, "brief.md")


def has_required_input(role: str, files: dict) -> bool:
    need = required_input(role)
    if need.endswith("/"):
        return any(str(name).startswith(need) for name in files)
    return bool(str(files.get(need) or "").strip())


# The one sentence in `check_dispatch` that is information rather than a refusal, and the prefix the
# app's own file-level check appends names to. The library may legitimately move while an agent runs;
# the draft is still the answer to the names it was shown, and both facts belong beside it.
LIBRARY_MOVED = "the library moved during the run"

MAX_SOURCE_BYTES = 2_000_000
MAX_FILE_BYTES = 1_000_000
MAX_LIBRARY_FILES = 800
# The segment fence. The app strips a leaked marker out of a returned file, and a marker it forgets
# to strip is a line of `<<<TRANSLATE-BEGIN>>>` sitting in a chapter a human will read — so the two
# strings live here, next the code that removes them, and the mock guest and the mock router import
# them rather than typing them again.
SEGMENT_BEGIN = "<<<TRANSLATE-BEGIN>>>"
SEGMENT_END = "<<<TRANSLATE-END>>>"
MARKERS = (SEGMENT_BEGIN, SEGMENT_END)
_MARKED = re.compile(rf"{re.escape(SEGMENT_BEGIN)}[\s\S]*?{re.escape(SEGMENT_END)}")
_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff]")
# The lines a role appends to declare something it had to decide. They are data for the librarian,
# not prose for the reader, so they are read out of the file and never reach a stored candidate.
DIRECTIVE = re.compile(r"^>\s*(note|new|unclear)\s*:\s*(.+)$", re.M)


# The one place that knows which guest endpoint takes a job and which app listener takes the
# answer. The scrape path grew these strings in three files and drifted once; one owner, three
# callers (the mock, the guest, the worker).
DISPATCH_PATH = "/guest/translate"
SUBMIT_PATH = "/machine/translate"
# A run that has not answered in this long is not a slow agent, it is a lost one: the worker's
# stale-claim release only helps if a dispatch that never came back is *expected* to happen. Kept
# deliberately short as a floor — the shipped default in `provider.agent_timeout_s` is much larger,
# because a thinking model on a whole chapter is minutes and a bound that fails the chapters that
# were going to work is worse than no bound.
DEFAULT_TIMEOUT_S = 900
# How many times a silent job may be sent again before a human is asked. Two, per the operator:
# one retry is too few for a box that is merely busy, and "forever" is how a dead guest spends the
# evening.
DEFAULT_REDISPATCH = 2
# How many agent runs one box runs at a time, until the operator says otherwise.
DEFAULT_CONCURRENCY = 1


class Contract(Exception):
    """A job that cannot be assembled, or a result that will not be accepted."""


@dataclass
class Job:
    """What one agent run is shown. `files` is a relative path -> content map; `library_digest`
    says which version of the library it was, so a candidate can be replayed later."""

    role: str
    novel_id: int
    chapter_id: int
    revision_id: int
    files: dict[str, str] = field(default_factory=dict)
    #: The chapter as the app stored it, for the deterministic checks. Deliberately *not* a file in
    #: `files`: `chapter.md` is what the agent sees and could in principle come back edited, and
    #: "the draft matches the source paragraph for paragraph" is worth nothing if the source it is
    #: compared against came from the same untrusted directory. Being outside `files` and inside
    #: `identity()` means the stored job proves the app compared against what it sent.
    source: str = ""
    #: Who owns each name, so an agent never has to guess whether `青云宗` is already decided.
    #: `targets` is the spelling, `locked` is who may change it: "human" fields outrank a model.
    targets: dict[str, str] = field(default_factory=dict)
    locked: dict[str, list[str]] = field(default_factory=dict)
    library_digest: str = ""
    #: `path -> sha256` for every library file that travelled with the job. `digest()` covers the
    #: bytes the agent was shown and cannot change; this says which version of the library they
    #: were, which is the other half of "replay this chapter a year from now".
    file_digests: dict[str, str] = field(default_factory=dict)
    names: tuple[str, ...] = ()

    def write_to(self, target: str | Path) -> Path:
        """Lay the job out on disk. Used by the mock, by tests, and by the app when it keeps a copy
        of what an agent was given — which is the only way to answer, after a bad chapter, what the
        agent actually read."""
        root = Path(target)
        root.mkdir(parents=True, exist_ok=True)
        for rel, text in sorted(self.files.items()):
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        return root

    def identity(self) -> str:
        """The run's id: the job digest with the revision folded in.

        `digest()` deliberately does not include `revision_id`, because the revision is not
        information the agent is given — it is where the answer must be attached when it comes
        back. A job id has to cover both or the submit listener cannot tell which chapter revision
        a returned draft belongs to.
        """
        h = hashlib.sha256(self.digest().encode())
        h.update(f"\0r{self.revision_id}".encode())
        return h.hexdigest()

    def digest(self) -> str:
        """A hash of everything the agent was given — and of the source the answer will be checked
        against. Two runs of the same chapter against a different library are different runs, and so
        is the same library with a re-scraped chapter."""
        h = hashlib.sha256()
        for rel in sorted(self.files):
            h.update(rel.encode())
            h.update(b"\0")
            h.update(self.files[rel].encode())
            h.update(b"\0")
        h.update(b"source\0")
        h.update(self.source.encode())
        return h.hexdigest()


def dispatch_payload(job: Job, *, provider: dict, submit_to: str, tools: list[str]) -> dict:
    """What the app sends to the guest. A job id is the *job digest*, not a row id: two runs of
    the same chapter against the same library are the same run, and the guest can say "I already
    did that one" instead of paying for it twice."""
    if not submit_to:
        raise Contract("no submit address: the guest has nowhere to send the result")
    if not tools:
        raise Contract(f"role {job.role} has no tools; agent-config/roles.json is wrong")
    return {
        "job_id": job.identity(),
        "role": job.role,
        "novel_id": job.novel_id,
        "chapter_id": job.chapter_id,
        "revision_id": job.revision_id,
        "library_digest": job.library_digest,
        "files": job.files,
        # The names and their decided spellings, as data as well as in `index.md`: the app checks the
        # draft against these numbers when it comes back, and it must check them against what the
        # agent was shown rather than against an index that has moved on since.
        "names": list(job.names),
        "targets": job.targets,
        "locked": job.locked,
        # The chapter as the app stored it, in the payload and *not* in `files`: it is the yardstick
        # the returned draft is measured against, and a yardstick the guest could edit is not one.
        # `Job.digest` covers it, so the job id proves which text the answer was checked against.
        "source": job.source,
        "tools": list(tools),
        "expects": ROLE_OUTPUTS.get(job.role, []),
        # The role brief, as a file path *inside the guest image*. The app does not tell the guest
        # what a translator's instructions are; it names the file the image was built with.
        "system_prompt": f"{agent_config.GUEST_ROOT}/roles/{job.role}.md",
        "provider": {k: v for k, v in provider.items() if "key" not in str(k).lower()},
        "submit_to": submit_to,
        "timeout_s": int(provider.get("agent_timeout_s") or DEFAULT_TIMEOUT_S),
    }


def result_payload(job: Job, files: dict[str, str], *, events: list | None = None) -> dict:
    """What the guest posts back. `events` is pi's own JSONL as data: the tool calls, the retries
    and the token counts are the difference between "the draft is bad" and "the draft is bad
    because it never read a library file", and a month from now nobody can re-run the chapter to
    find out."""
    return {
        "job_id": job.identity(),
        "role": job.role,
        "novel_id": job.novel_id,
        "chapter_id": job.chapter_id,
        "revision_id": job.revision_id,
        "library_digest": job.library_digest,
        "files": files,
        "events": events or [],
    }


def check_result(data: dict) -> dict:
    """Validate a submitted result's *shape* before anything reads its contents.

    A rejected job is a POST like any other: the app must not raise on a missing key, must not
    believe a `chapter_id` it was not given, and must not accept a result for a job it never sent.
    Everything here is a fact about the envelope; whether the draft is any good is `read_back`'s
    problem, and the app's authority to refuse it is `check_dispatch`.
    """
    if not isinstance(data, dict):
        raise Contract("a result must be an object")
    out = dict(data)
    for key in ("job_id", "role", "chapter_id"):
        if out.get(key) in (None, ""):
            raise Contract(f"result has no {key}")
    out["role"] = str(out["role"])
    if out["role"] not in ROLE_OUTPUTS:
        raise Contract(f"result claims to be a {out['role']!r} run; the app dispatches no such role")
    for key in ("novel_id", "chapter_id", "revision_id"):
        try:
            out[key] = int(out.get(key) or 0)
        except (TypeError, ValueError) as e:
            raise Contract(f"result's {key} is not a number: {out.get(key)!r}") from e
    files = out.get("files")
    if not isinstance(files, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in files.items()
    ):
        raise Contract("result.files must be an object of path -> text")
    events = out.get("events") or []
    if not isinstance(events, list):
        raise Contract("result.events must be a list")
    out["files"], out["events"] = files, events
    return out


def check_dispatch(stored, result: dict) -> list[str]:
    """Why this result is not the one the app asked for, or nothing.

    `stored` is the dispatch row and `result` the validated envelope. The job id is a hash of the
    files *and* the revision, so a matching id proves the guest ran what was sent — and the stored
    job directory makes that check re-computable here, months later, without the guest.
    """
    problems: list[str] = []
    if str(stored["job_id"]) != str(result["job_id"]):
        problems.append(
            f"job_id {str(result['job_id'])[:12]} is not the dispatched job {str(stored['job_id'])[:12]}"
        )
    if str(stored["role"]) != str(result["role"]):
        problems.append(f"result is a {result['role']} run; the job was a {stored['role']} run")
    if int(stored["chapter_id"] or 0) != int(result["chapter_id"]):
        problems.append(
            f"result is for chapter {result['chapter_id']}, the job was for {stored['chapter_id']}"
        )
    if int(stored["revision_id"] or 0) != int(result.get("revision_id") or 0):
        problems.append(
            f"result is for revision {result.get('revision_id')}, the job was for {stored['revision_id']}"
        )
    if str(stored["library_digest"] or "") and str(stored["library_digest"]) != str(
        result.get("library_digest") or ""
    ):
        problems.append(LIBRARY_MOVED)
    return problems


def stored_job(job_json: str, *, job_id: str) -> tuple[Job, str]:
    """Rebuild the job from the directory that was stored at dispatch time.

    The id is re-checked here rather than by the caller, and it is checked against the *bytes that
    were sent*: an app that re-assembled the job from today's library would be verifying its own
    arithmetic instead of verifying the guest. Returns the job and the chapter's source text, which
    is in the directory and is what `read_back` compares paragraph counts against.
    """
    try:
        payload = json.loads(job_json)
    except ValueError as e:
        raise Contract(f"the stored job is not readable: {e}") from e
    files = {str(k): str(v) for k, v in (payload.get("files") or {}).items()}
    job = Job(
        role=str(payload.get("role") or ""),
        novel_id=int(payload.get("novel_id") or 0),
        chapter_id=int(payload.get("chapter_id") or 0),
        revision_id=int(payload.get("revision_id") or 0),
        files=files,
        library_digest=str(payload.get("library_digest") or ""),
        names=tuple(str(n) for n in payload.get("names") or ()),
        targets={str(k): str(v) for k, v in (payload.get("targets") or {}).items()},
        locked={str(k): [str(x) for x in v] for k, v in (payload.get("locked") or {}).items()},
        source=str(payload.get("source") or ""),
    )
    if not job.role or job.role not in ROLE_OUTPUTS:
        raise Contract(f"stored job has role {job.role!r}")
    if job.identity() != job_id:
        raise Contract(
            f"the stored job is not the run being answered ({job.identity()[:12]} ≠ {job_id[:12]})"
        )
    return job, files.get("chapter.md", "")


# What pi 1.8.0 actually reports, per pi's own docs/json.md and docs/message-types.md: usage hangs
# off the *assistant message* (`message_end.message.usage`, cumulatively also on `message_update`),
# with `input / output / cacheRead / cacheWrite / reasoning / totalTokens`. There is no `messageUsage`
# key and `turn_end` carries `message` + `toolResults`, so a reader that adds up `turn_end.messageUsage`
# reports zero for a run that cost real money — which is exactly what happened on the first live
# chapter, while every offline test stayed green because the mock had invented that key. `turn_end`
# is deliberately *not* counted: its `message` is the same assistant message `message_end` finished,
# and counting both would bill the turn twice.
USAGE_ERROR_STOPS = ("error", "aborted")


def usage(events: list) -> dict:
    """Add up pi's own usage records. A counter to read, never a cap — but the operator cannot read
    what was never kept, and reasoning tokens are the number that explains a slow chapter.

    Summed over every assistant message in the run, because a run is several model calls (one per
    turn, and a tool-using turn re-sends the whole context each time). The last message's usage is
    not the run's cost; it is the last call's.

    `tokens_in` counts cached input as spent: a cache read is billed (cheaper, but not free), and a
    number that quietly excludes it under-reports the invoice. `cache_tokens` is kept beside it so
    the split stays visible.
    """
    raw_in = cached = tokens_out = reasoning = errors = 0
    tools: list[str] = []
    counted = False
    for e in events:
        if not isinstance(e, dict):
            continue
        etype = e.get("type")
        if etype == "message_end":
            message = e.get("message") or {}
            if str(message.get("role") or "") != "assistant":
                continue
            use = message.get("usage") or {}
            if use:
                counted = True
                raw_in += int(use.get("input") or 0)
                cached += int(use.get("cacheRead") or 0) + int(use.get("cacheWrite") or 0)
                tokens_out += int(use.get("output") or 0)
                reasoning += int(use.get("reasoning") or 0)
            if str(message.get("stopReason") or "") in USAGE_ERROR_STOPS:
                errors += 1
        elif etype == "auto_retry_start":
            # pi's own account of a call that failed and was re-asked; each one is a paid attempt.
            errors += 1
        elif etype == "tool_execution_end":
            tools.append(str(e.get("toolName") or ""))
    if not counted:
        # A stream that ends before any assistant message completes (killed, or a provider that died
        # mid-call) still carries the cumulative usage of the call in flight on `message_update`.
        # The last one is the only number there is, and zero would be a lie about a paid run.
        for e in reversed(events):
            use = (e.get("usage") or {}) if isinstance(e, dict) and e.get("type") == "message_update" else {}
            if use:
                raw_in = int(use.get("input") or 0)
                cached = int(use.get("cacheRead") or 0) + int(use.get("cacheWrite") or 0)
                tokens_out = int(use.get("output") or 0)
                reasoning = int(use.get("reasoning") or 0)
                break
    return {
        "tokens_in": raw_in + cached,
        "tokens_out": tokens_out,
        "reasoning_tokens": reasoning,
        "cache_tokens": cached,
        "errors": errors,
        "tools": tools,
    }


def _collect_errors(node, out: list) -> None:
    """Every `errorMessage` in pi's own stream, with the model and level the call named.

    Walked rather than matched on an event type: the field sits on `message_end.message`, on
    `turn_end.message`, and on the messages inside `agent_end`, and a stream that moves it between those
    is not a stream whose reader should be surprised by it.
    """
    if isinstance(node, dict):
        err = node.get("errorMessage")
        if isinstance(err, str) and err.strip():
            out.append((str(node.get("model") or ""), str(node.get("thinkingLevel") or ""), err.strip()))
        for value in node.values():
            _collect_errors(value, out)
    elif isinstance(node, list):
        for value in node:
            _collect_errors(value, out)


def model_error(events: list) -> str:
    """The endpoint's own sentence for a call it refused, or "" when the stream holds none.

    A router that rejects a request does not make `pi` fail. It answers the call with a 400, pi files it
    as an assistant message whose `stopReason` is `error` and whose `errorMessage` is the provider's body,
    and the process then **exits 0** having spent zero tokens. To everything above that, the model simply
    had nothing to say: measured 2026-12-09 on image 0.2.9, where `reasoning_effort: medium` is not a word
    this fleet's chat templates take, every chapter came back "no draft.md came back" and the one sentence
    that explained it was in a file the guest deletes on a run it did not think had failed.

    So the sentence is read out of the stream and sent home with the answer. The last one wins: the last
    call is the one that ended the run, and a run that retried has already said the earlier ones.
    """
    found: list = []
    _collect_errors(events, found)
    if not found:
        return ""
    model, level, err = found[-1]
    # The facts first and the provider's body last: this string is cut to 400 characters on its way into
    # the database, and a measured 400 body is ~330 of them. Summary-then-quote survives that; a count that
    # arrives as "4 calls refus" does not.
    who = "; ".join(
        x
        for x in (
            f"model {model}" if model else "",
            f"thinking level {level}" if level else "",
            f"{len(found)} calls refused" if len(found) > 1 else "",
        )
        if x
    )
    return f"the endpoint refused the model's call ({who}): {err[:340]}"


def job_meta(job: Job, *, provider: dict) -> str:
    return json.dumps(
        {
            "role": job.role,
            "novel_id": job.novel_id,
            "chapter_id": job.chapter_id,
            "revision_id": job.revision_id,
            "names": list(job.names),
            "targets": job.targets,
            "locked": job.locked,
            "library_digest": job.library_digest,
            "library_files": job.file_digests,
            "expects": ROLE_OUTPUTS.get(job.role, []),
            "provider": provider,
        },
        indent=1,
        sort_keys=True,
    )


def assemble(
    db,
    *,
    role: str,
    novel_id: int,
    chapter_id: int,
    source: str,
    style_text: str,
    library: Library,
    prev: list[str] | None = None,
    draft: str = "",
    findings: str = "",
    index_rows: list[dict] | None = None,
    provider: dict | None = None,
    task_note: str = "",
    revision_id: int = 0,
) -> Job:
    """Build the directory for one role's run out of the app's own state.

    The index is built here rather than pasted in whole: `index_block()` is a pointer list — name,
    English, kind, and which file to read — and the agent opens the files it needs. That is the
    whole reason the library replaced the cast dump.
    """
    if role not in ROLE_OUTPUTS:
        raise Contract(f"no such agent role: {role!r}")
    if not source.strip():
        raise Contract("an empty chapter is not a job")
    if len(source.encode()) > MAX_SOURCE_BYTES:
        raise Contract(f"chapter is {len(source.encode())} bytes; the limit is {MAX_SOURCE_BYTES}")

    rows = index_rows if index_rows is not None else library_index.occurring(db, novel_id, source)
    files: dict[str, str] = {
        "chapter.md": source,
        "index.md": library_index.index_block(rows) or "(no names decided for this novel yet)",
        "style.md": style_text or "",
    }
    for n, text in enumerate((prev or [])[:2], start=1):
        files[f"prev-{n}.md"] = text
    if role in ("reviewer", "fixer", "librarian"):
        files["draft.md"] = draft
    if role in ("fixer", "librarian"):
        files["findings.md"] = findings

    names: list[str] = []
    locked: dict[str, list[str]] = {}
    file_digests: dict[str, str] = {}
    library_digest = hashlib.sha256(role.encode()).hexdigest()[:16]
    entries, broken = library.read_all()
    slugs = {str(r.get("slug") or "") for r in rows}
    for path, entry, digest in entries:
        if len(files) > MAX_LIBRARY_FILES:
            raise Contract(f"library has more than {MAX_LIBRARY_FILES} entries; index a subset")
        if slugs and path.stem not in slugs:
            continue  # not named in this chapter: the agent gets the pointer list, not the cast
        # `library/cast/<term>.md`, and *not* `library/<term>.md`: the index line tells the agent to
        # "read cast/qingyun-zong.md", the role brief documents `library/cast/`, and the librarian
        # proposes `cast/*.md` — one shape, or an agent that obeys the brief cannot find a file.
        rel = f"{CAST_DIR}{path.name}"
        files[rel] = path.read_text(encoding="utf-8")
        file_digests[f"{CAST_DIR}{path.name}"] = digest
        if entry.locked:
            # The file is what owns a decision, so the lock list comes from the file and not from the
            # index mirror: the index says "someone decided", the entry says *which fields*.
            locked[entry.term] = list(entry.locked)
        library_digest = _mix(library_digest, digest)
        names.append(entry.term)
    for note in broken:
        # A file the app could not read is not a reason to fail the chapter: the agent runs with
        # what there is, and the operator hears about it in the event log instead.
        db.event("library", f"unreadable entry, skipped for this job: {note}", novel_id, chapter_id)

    job = Job(
        role=role,
        novel_id=novel_id,
        chapter_id=chapter_id,
        revision_id=revision_id,
        files=files,
        source=source,
        library_digest=library_digest,
        file_digests=dict(file_digests),
        names=tuple(dict.fromkeys(names)),
        targets={
            str(r["term"]): str(r["target"])
            for r in rows
            if str(r.get("term") or "") and str(r.get("target") or "")
        },
        locked=locked,
    )
    files["brief.md"] = brief(job, task_note=task_note)
    files["job.json"] = job_meta(job, provider=provider or {})
    return job


def brief(job: Job, *, task_note: str = "") -> str:
    """The task card: this job's facts. The role's instructions are pi's system prompt
    (`agent-config/roles/<role>.md`), which is why this is short and why the smoke test passes the
    brief the same way the runner will."""
    lines = [
        f"# {job.role} task: chapter {job.chapter_id} of novel {job.novel_id}",
        "",
        "Everything you have is in this directory. Read `brief.md`'s file list in your instructions",
        "before you open anything, and write only what your instructions tell you to write.",
        "",
        f"- `index.md` lists {len(job.names)} name(s) the library already knows about this chapter.",
    ]
    if job.role == "librarian":
        lines.append(f"- Your library digest is `{job.library_digest}`. Quote it back in what you record.")
    else:
        # Asked to "quote it back if you record anything", the translator on the first real chapter
        # recorded a `> digest:` line at the bottom of its draft. The paragraph count reads a `>` line
        # as prose — as it must, because a block quote can be story — and that one took the place of a
        # title line the model had dropped, so a chapter missing a paragraph was accepted. Only the
        # librarian records anything, so only the librarian is asked to say which digest it wrote at.
        lines.append(
            "- Your draft is prose. The only `>` lines it may carry are `> note:`, `> new:` and"
            " `> unclear:`; a title, a digest or a signature is not a paragraph and will be read as"
            " one. A `> new:` line names a term and a spelling, one on each side of `→`"
            " (`青云门 → Qingyun Gate`); anything else is a question, not a name."
        )
    lines.append("")
    if task_note:
        lines += [task_note.strip(), ""]
    lines.append(f"Write: {', '.join(ROLE_OUTPUTS[job.role])}")
    return "\n".join(lines)


def _mix(digest: str, more: str) -> str:
    return hashlib.sha256(f"{digest}\0{more}".encode()).hexdigest()[:16]


@dataclass
class ReadBack:
    """What the app accepts from a run, and what it refused."""

    files: dict[str, str] = field(default_factory=dict)
    #: The chapter as the app stored it, for the deterministic checks. Deliberately *not* a file in
    #: `files`: `chapter.md` is what the agent sees and could in principle come back edited, and
    #: "the draft matches the source paragraph for paragraph" is worth nothing if the source it is
    #: compared against came from the same untrusted directory. Being outside `files` and inside
    #: `identity()` means the stored job proves the app compared against what it sent.
    source: str = ""
    notes: list[str] = field(default_factory=list)
    directives: list[dict] = field(default_factory=list)
    problems: list[dict] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    def reject(self, kind: str, detail: str) -> None:
        self.problems.append({"kind": kind, "detail": detail})


_TITLE = re.compile(r"^[ \t]*#{1,6}[ \t]+([^\n]*)\n*")


def settle_title(body: str, source: str) -> tuple[str, str, list[dict]]:
    """Settle a markdown heading on the first line, before the paragraph count is taken.

    Learned on the first real chapter through the real model: a correct translation came back with
    `# Chapter 1` on top of it and was refused, because the 1:1 paragraph check counted the heading as
    prose. The check is the wrong thing to weaken — it is what catches a dropped paragraph — so the
    heading is settled instead, and which way depends on what the source does:

    * a chapter whose source *starts* with its own title line (how the pilot site delivers them) keeps
      a title in the draft, without the markup: hash signs in a text/plain reader view are noise, and
      the count has to stay 1:1 with a source that has a title paragraph;
    * a chapter whose source has no title line loses the heading, because the chapter's title is the
      app's, taken from the site, and the reader would be given it twice.

    Either way a note records that the model did it, so the chapter's log shows the intervention
    instead of a draft that looks like it came out perfect.
    """
    m = _TITLE.match(body)
    if not m:
        return body, "", (compare(source, body) if source else [])
    head = m.group(1).strip()
    rest = body[m.end() :].lstrip()
    plain = f"{head}\n\n{rest}" if head and rest else (head or rest)
    if not source:
        return plain, f"kept a title line the model wrote, without its markup ({head!r})", []
    if not compare(source, plain):
        return plain, f"took the markup off a title line the model wrote ({head!r})", []
    if not compare(source, rest):
        return rest, f"removed a title the model wrote above the prose ({head!r}); the source has none", []
    return plain, "", compare(source, plain)


def read_back(job: Job, produced: dict[str, str], *, source: str | None = None) -> ReadBack:
    """Turn "files the agent wrote" into "files the app will use", or refuse them.

    Everything here is a fact about bytes: a path that was not asked for, a file that is empty or
    enormous, a marker that leaked out of the prompt, Chinese left sitting in the English, a
    paragraph that disappeared, a locked name spelled a second way. The app does not negotiate
    about these, and does not need a model's agreement to refuse them.
    """
    out = ReadBack()
    expected = ROLE_OUTPUTS.get(job.role, [])
    for rel, text in sorted(produced.items()):
        if not _expected_any(rel, expected):
            out.notes.append(f"ignored {rel}: not something a {job.role} is asked to write")
            continue
        if len(text.encode()) > MAX_FILE_BYTES:
            out.reject("size", f"{rel} is {len(text.encode())} bytes; limit {MAX_FILE_BYTES}")
            continue
        if not text.strip():
            out.reject("empty", f"{rel} is empty")
            continue
        out.files[rel] = text

    for want in expected:
        if want.endswith("/") and not any(k.startswith(want) for k in out.files):
            continue  # an empty proposal is a legitimate librarian answer: nothing new this chapter
        if not want.endswith("/") and want not in out.files:
            out.reject("missing", f"no {want} came back")

    source = job.source if source is None else source
    if "draft.md" in out.files:
        draft = out.files["draft.md"]
        body, directives = split_directives(draft)
        out.directives = directives
        stripped = _MARKED.sub("", body)
        for marker in MARKERS:
            if marker in stripped:
                out.reject("marker", f"draft.md leaked a prompt marker: {marker}")
            elif marker in body:
                out.notes.append(f"stripped a fenced block from draft.md ({marker}); it is not prose")
                body = stripped
        if source:
            body, note, problems = settle_title(body, source)
            if note:
                out.notes.append(note)
            for problem in problems:
                out.reject(problem["kind"], problem["detail"])
        for name in job.names:
            # A name the index says is decided must appear with exactly that spelling. `青云宗 →
            # Qingyun Sect` and a draft that writes "Qing Yun Sect" or "Blue Cloud Sect" is the
            # failure the whole library exists to prevent, and it needs no reviewer to notice: the
            # target is in the index and the string is either in the draft or it is not.
            target = job.targets.get(name, "")
            if target and target.casefold() not in body.casefold():
                out.reject("spelling", f"{name}: decided spelling {target!r} does not appear in the draft")
        out.files["draft.md"] = body
    if "findings.md" in out.files:
        parsed = parse_findings(out.files["findings.md"])
        out.directives.extend(parsed)
    return out


#: A `> new:` line that says what to call a name: `青云门 → Qingyun Gate`. The arrow and the colon
#: are both accepted because a model writes both; a line that says neither is a question, not a name.
NEW_NAME = re.compile(r"^\s*([^\s→:，,。]+)\s*(?:→|->|=>|:)\s*(.+?)\s*$")


def new_names(directives: list[dict]) -> tuple[list[dict], list[str]]:
    """Split a role's `> new:` lines into the names they name and the lines that will not say.

    Parsing free text into a cast is how a wrong name becomes permanent, so only the documented
    shape is read as a name — term, arrow, English spelling — and an English side that still holds
    Chinese characters is not an English side. Everything else is returned as it was written, for
    `open-questions.md`, because a proposal nobody can read is still a proposal somebody should see.
    """
    named: list[dict] = []
    loose: list[str] = []
    for directive in directives:
        if str(directive.get("kind") or "") != "new":
            continue
        detail = str(directive.get("detail") or "").strip()
        if not detail:
            continue
        m = NEW_NAME.match(detail)
        term = m.group(1).strip() if m else ""
        target = m.group(2).strip() if m else ""
        if not term or not target or _CJK.search(target):
            loose.append(detail)
            continue
        named.append({"term": term, "target": target, "detail": detail})
    return named, loose


def split_directives(text: str) -> tuple[str, list[dict]]:
    """Pull the `> note:` / `> new:` / `> unclear:` lines out of a draft.

    They are the roles' way of telling the librarian something without inventing library entries by
    accident, so they are data: kept beside the run, and never part of the stored translation.
    """
    found = [{"kind": m.group(1), "detail": m.group(2).strip()} for m in DIRECTIVE.finditer(text)]
    body = DIRECTIVE.sub("", text).rstrip() + "\n"
    return body, found


#: Problems a fixer can clear with an edit, as opposed to answers that are unusable.
#:
#: A draft with two stray characters in it is not a draft to throw away: on the first real chapter the
#: translator produced 26 000 tokens of good English and one name left in Chinese, and the app refused the
#: whole answer and marked the chapter failed. Paragraph counts and length ratios say the answer is not
#: there; a leftover name says the answer is there and needs a touch. The first is a reason to ask again,
#: the second is a reason to call the fixer.
#: `spelling` belongs here for the same reason, learned in the same hour: a chapter was refused because
#: the table says 金元宝 is "Gold Ingot" and the prose said "gold ingot" — a decided spelling the model
#: honoured in every letter but one. A name the translator invented via `> new:` gets a capitalised target
#: and then a common noun cannot keep that capital in the middle of a sentence. What the check is for is
#: *a different name*, so that is what it compares, and a draft that used another name entirely is a
#: substitution a fixer makes in one edit rather than 26 000 tokens of re-translation.
EDITABLE_KINDS = frozenset({"untranslated", "spelling"})


def compare(source: str, draft: str) -> list[dict]:
    """Deterministic differences between the chapter and its translation. No model, no taste."""
    problems: list[dict] = []
    left = paragraphs(source)
    right = paragraphs(draft)
    if len(right) != len(left):
        problems.append(
            {
                "kind": "paragraphs",
                "detail": f"source has {len(left)} paragraphs, the draft has {len(right)}",
            }
        )
    stray = [m.group(0) for m in _CJK.finditer(draft)]
    if stray:
        sample = "".join(stray[:12])
        problems.append(
            {"kind": "untranslated", "detail": f"{len(stray)} CJK characters left in the draft: {sample}…"}
        )
    ratio = _ratio(source, draft)
    if ratio < 0.25:
        problems.append({"kind": "short", "detail": f"draft is {ratio:.0%} of the source length"})
    return problems


def blank_runs(text: str) -> int:
    """How many blank-separated blocks a text has. `0` means the whole text is one block."""
    return len(paragraphs(text)) - 1 if paragraphs(text) else 0


def paragraphs(text: str) -> list[str]:
    return [p.strip() for p in re.split(r"\n\s*\n", text.strip()) if p.strip()]


def _ratio(source: str, draft: str) -> float:
    def weight(text: str) -> float:
        cjk = len(_CJK.findall(text))
        other = len(re.sub(r"[\s#>*_-]", "", text)) - cjk
        # A Chinese character is roughly 0.7 English words; comparing raw lengths would call a
        # faithful translation of a 3 000-character chapter "half the size".
        return cjk / 0.7 + other

    s, d = weight(source), weight(draft)
    return (d / s) if s else 1.0


def _expected_any(rel: str, expected: list[str]) -> bool:
    for want in expected:
        if want.endswith("/") and rel.startswith(want):
            return True
        if rel == want:
            return True
    return False


FINDING_KINDS = (
    "omission",
    "addition",
    "hallucination",
    "wrong_referent",
    "wrong_name",
    "wrong_gender",
    "wrong_count",
    "domestication",
    "register",
    "dropped_cultural",
    "unannotated_wordplay",
    # The adapter reviewer's vocabulary. One parser and one `blocking` word across both kinds of
    # review is worth more than two tidy vocabularies, and these are the things a reviewer of a
    # *page parser* can see that the automated run cannot.
    "mis_parse",
    "chrome_in_body",
    "missing_chapters",
    "wrong_number",
    "wrong_identity",
    "overfetch",
    "politeness",
    "note_lost",
    "fragile",
    "unsafe",
    "other",
)


def parse_findings(text: str) -> list[dict]:
    """Read `findings.md` as the structured list it is asked to be.

    The reviewer used to answer with a JSON object and a repair pass existed only because models
    wrap JSON in prose. A file lets the same information be a line per finding — `- [blocking]
    wrong_gender ¶4: he/him in paragraph 9, she in 22 — Ming Ye is male` — and a line that is not a
    finding is a note, which is honest about what it is.
    """
    out: list[dict] = []
    for line in text.splitlines():
        m = re.match(r"^\s*[-*]\s*\[(blocking|cosmetic)\]\s*([a-z_]+)\s*(?:¶\s*(\d+))?\s*[:—-]\s*(.+)$", line)
        if not m:
            continue
        kind = m.group(2)
        out.append(
            {
                "severity": m.group(1),
                "kind": kind if kind in FINDING_KINDS else "addition",
                "paragraph": int(m.group(3)) if m.group(3) else None,
                "detail": m.group(4).strip(),
                "unknown_kind": "" if kind in FINDING_KINDS else kind,
            }
        )
    return out


def findings_to_rows(findings: list[dict]) -> list[dict]:
    """Findings in the shape `repo.add_findings` stores. `span_start`/`span_end` stay NULL for an
    agent finding that names a paragraph rather than a byte range: a paragraph number survives the
    fixer's edits, a byte offset does not."""
    return [
        {
            "severity": f["severity"],
            "kind": f["kind"],
            "span_start": None,
            "span_end": None,
            "detail": (f"¶{f['paragraph']} " if f.get("paragraph") else "") + str(f["detail"]),
        }
        for f in findings
    ]
