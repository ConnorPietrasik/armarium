"""The app <-> translation-agent contract: one job directory in, one set of files out."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field

from app import agent_config
from app.library import index as library_index
from app.library.entries import KINDS
from app.library.layout import CAST as _CAST_DIR_NAME
from app.library.layout import Library

JOB_ROLE = {
    "translate": "translator",
    "review": "reviewer",
    "fix": "fixer",
    "library": "librarian",
    "adapter_draft": "adapter_drafter",
    "adapter_review": "adapter_reviewer",
}

LIBRARY_OUT = "out/library/"
ADAPTER_OUT = "out/adapter.py"
ADAPTER_REPORT = "out/report.md"
ROLE_OUTPUTS: dict[str, list[str]] = {
    "translator": ["draft.md"],
    "reviewer": ["findings.md"],
    "fixer": ["draft.md"],
    "librarian": [LIBRARY_OUT],
    "adapter_drafter": [ADAPTER_OUT, ADAPTER_REPORT],
    "adapter_reviewer": ["findings.md"],
}

ADAPTER_ROLES = ("adapter_drafter", "adapter_reviewer")

# Previous chapters shown per role, in English only: the translator gets two, the reviewer and
# the fixer the one chapter a continuity finding cites. Roles whose brief never names them get none.
PREVIOUS_ROLES = {"translator": 2, "reviewer": 1, "fixer": 1}

CAST_DIR = f"library/{_CAST_DIR_NAME}/"
PI_TOOLS = frozenset({"read", "grep", "find", "ls", "edit", "write"})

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


LIBRARY_MOVED = "the library moved during the run"

SEGMENT_BEGIN = "<<<TRANSLATE-BEGIN>>>"
SEGMENT_END = "<<<TRANSLATE-END>>>"
MARKERS = (SEGMENT_BEGIN, SEGMENT_END)
_MARKED = re.compile(rf"{re.escape(SEGMENT_BEGIN)}[\s\S]*?{re.escape(SEGMENT_END)}")
_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff]")
# A span the translator says is meant to stay Chinese, with what it means: «口 → mouth».
# The gloss is what makes it a decision rather than a quotation, and it is what the reader hovers.
# Bounded, so wrapping a paragraph in it is not a way past the check.
KEEP_SPAN = re.compile(r"«([^«»\n]{1,80})»")
KEEP_ARROW = "→"
DIRECTIVE = re.compile(r"^>\s*(note|new|unclear)\s*:\s*(.+)$", re.M)


DISPATCH_PATH = "/guest/translate"
SUBMIT_PATH = "/machine/translate"
DEFAULT_TIMEOUT_S = 3600
DEFAULT_REDISPATCH = 2
DEFAULT_CONCURRENCY = 2


def redispatches(provider) -> int:
    """How many more tries a silent run gets. `0` is a real setting (no re-dispatches);
    only a missing or unusable value falls back to the default."""
    if not isinstance(provider, dict):
        return DEFAULT_REDISPATCH
    raw = provider.get("agent_redispatch")
    if raw is None:
        return DEFAULT_REDISPATCH
    try:
        return max(0, int(raw))
    except TypeError, ValueError:
        return DEFAULT_REDISPATCH


class Contract(Exception):
    """A job that cannot be assembled, or a result that will not be accepted."""


@dataclass
class Job:
    role: str
    novel_id: int
    chapter_id: int
    revision_id: int
    files: dict[str, str] = field(default_factory=dict)
    source: str = ""
    targets: dict[str, str] = field(default_factory=dict)
    library_digest: str = ""
    file_digests: dict[str, str] = field(default_factory=dict)
    names: tuple[str, ...] = ()

    def identity(self) -> str:
        """The run's id: the job digest with the revision folded in."""
        h = hashlib.sha256(self.digest().encode())
        h.update(f"\0r{self.revision_id}".encode())
        return h.hexdigest()

    def digest(self) -> str:
        h = hashlib.sha256()
        for rel in sorted(self.files):
            h.update(rel.encode())
            h.update(b"\0")
            h.update(self.files[rel].encode())
            h.update(b"\0")
        h.update(b"source\0")
        h.update(self.source.encode())
        return h.hexdigest()


def _timeout_s(provider: dict) -> int:
    """The run's bound from the provider: unusable values fall back, `0` means the default."""
    try:
        return int(provider.get("agent_timeout_s") or DEFAULT_TIMEOUT_S)
    except TypeError, ValueError:
        return DEFAULT_TIMEOUT_S


def dispatch_payload(job: Job, *, provider: dict, submit_to: str, tools: list[str]) -> dict:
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
        "names": list(job.names),
        "targets": job.targets,
        "source": job.source,
        "tools": list(tools),
        "expects": ROLE_OUTPUTS.get(job.role, []),
        "system_prompt": f"{agent_config.GUEST_ROOT}/roles/{job.role}.md",
        # The key itself never travels: the guest reads its one key from its own
        # environment, so anything key-shaped is stripped from the payload.
        "provider": {k: v for k, v in provider.items() if "key" not in str(k).lower()},
        "submit_to": submit_to,
        "timeout_s": _timeout_s(provider),
    }


def check_result(data: dict) -> dict:
    """Validate a submitted result's *shape* before anything reads its contents."""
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
    if not isinstance(files, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in files.items()):
        raise Contract("result.files must be an object of path -> text")
    events = out.get("events") or []
    if not isinstance(events, list):
        raise Contract("result.events must be a list")
    out["files"], out["events"] = files, events
    return out


def check_dispatch(stored, result: dict) -> list[str]:
    """Why this result is not the one the app asked for, or nothing."""
    problems: list[str] = []
    if str(stored["job_id"]) != str(result["job_id"]):
        problems.append(f"job_id {str(result['job_id'])[:12]} is not the dispatched job {str(stored['job_id'])[:12]}")
    if str(stored["role"]) != str(result["role"]):
        problems.append(f"result is a {result['role']} run; the job was a {stored['role']} run")
    if int(stored["chapter_id"] or 0) != int(result["chapter_id"]):
        problems.append(f"result is for chapter {result['chapter_id']}, the job was for {stored['chapter_id']}")
    if int(stored["revision_id"] or 0) != int(result.get("revision_id") or 0):
        problems.append(f"result is for revision {result.get('revision_id')}, the job was for {stored['revision_id']}")
    if str(stored["library_digest"] or "") and str(stored["library_digest"]) != str(result.get("library_digest") or ""):
        problems.append(LIBRARY_MOVED)
    return problems


def stored_job(job_json: str, *, job_id: str) -> tuple[Job, str]:
    """Rebuild the job from the directory that was stored at dispatch time."""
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
        source=str(payload.get("source") or ""),
    )
    if not job.role or job.role not in ROLE_OUTPUTS:
        raise Contract(f"stored job has role {job.role!r}")
    if job.identity() != job_id:
        raise Contract(f"the stored job is not the run being answered ({job.identity()[:12]} ≠ {job_id[:12]})")
    return job, files.get("chapter.md", "")


USAGE_ERROR_STOPS = ("error", "aborted")


def usage(events: list) -> dict:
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
            errors += 1
        elif etype == "tool_execution_end":
            tools.append(str(e.get("toolName") or ""))
    if not counted:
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
    """Every `errorMessage` in pi's own stream, with the model the call named."""
    if isinstance(node, dict):
        err = node.get("errorMessage")
        if isinstance(err, str) and err.strip():
            out.append((str(node.get("model") or ""), err.strip()))
        for value in node.values():
            _collect_errors(value, out)
    elif isinstance(node, list):
        for value in node:
            _collect_errors(value, out)


def model_error(events: list) -> str:
    """The endpoint's own sentence for a call it refused, or "" when the stream holds none."""
    found: list = []
    _collect_errors(events, found)
    if not found:
        return ""
    model, err = found[-1]
    who = "; ".join(
        x
        for x in (
            f"model {model}" if model else "",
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
    """Build the directory for one role's run out of the app's own state."""
    if role not in ROLE_OUTPUTS:
        raise Contract(f"no such agent role: {role!r}")
    if not source.strip():
        raise Contract("an empty chapter is not a job")

    rows = index_rows if index_rows is not None else library_index.occurring(db, novel_id, source)
    files: dict[str, str] = {
        "chapter.md": source,
        "index.md": library_index.index_block(rows) or "(no names decided for this novel yet)",
        "style.md": style_text or "",
    }
    if role in PREVIOUS_ROLES:
        for n, text in enumerate((prev or [])[: PREVIOUS_ROLES[role]], start=1):
            files[f"prev-{n}.md"] = text
    if role in ("reviewer", "fixer", "librarian"):
        files["draft.md"] = draft
    if role in ("fixer", "librarian"):
        files["findings.md"] = findings

    names: list[str] = []
    file_digests: dict[str, str] = {}
    library_digest = hashlib.sha256(role.encode()).hexdigest()[:16]
    entries, broken = library.read_all()
    # Only the names this chapter reaches; other cards have no use in this job.
    slugs = {str(r.get("slug") or "") for r in rows}
    for path, entry, digest in entries:
        if path.stem not in slugs:
            continue
        rel = f"{CAST_DIR}{path.name}"
        files[rel] = path.read_text(encoding="utf-8")
        file_digests[f"{CAST_DIR}{path.name}"] = digest
        library_digest = _mix(library_digest, digest)
        names.append(entry.term)
    for note in broken:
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
        targets={str(r["term"]): str(r["target"]) for r in rows if str(r.get("term") or "") and str(r.get("target") or "")},
    )
    files["brief.md"] = brief(job, task_note=task_note)
    files["job.json"] = job_meta(job, provider=provider or {})
    return job


def brief(job: Job, *, task_note: str = "") -> str:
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
        lines.append(
            "- Your draft is prose. The only `>` lines it may carry are `> note:`, `> new:` and"
            " `> unclear:`; a title, a digest or a signature is not a paragraph and will be read as"
            " one. A `> new:` line names a 专有名词 — a 专名 picks out one thing, a 通名 is the"
            " word for a kind of thing — its kind in brackets, the term and the spelling on each"
            " side of `→` (`[org] 青云门 → Qingyun Gate`); anything else is a question, not a"
            " name. Idioms, phrases and 通名 (`金元宝`, `灵石`) never get a `> new:` line."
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
    """Settle a markdown heading on the first line, before the paragraph count is taken."""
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
    """Turn "files the agent wrote" into "files the app will use", or refuse them."""
    out = ReadBack()
    expected = ROLE_OUTPUTS.get(job.role, [])
    for rel, text in sorted(produced.items()):
        if not _expected_any(rel, expected):
            out.notes.append(f"ignored {rel}: not something a {job.role} is asked to write")
            continue
        if not text.strip():
            out.reject("empty", f"{rel} is empty")
            continue
        out.files[rel] = text

    for want in expected:
        if want.endswith("/") and not any(k.startswith(want) for k in out.files):
            continue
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
        kept = kept_spans(body)
        if kept:
            out.notes.append(f"kept {len(kept)} span(s) the draft marked as meant to stay Chinese")
        for glyph, _ in kept:
            for name in job.names:
                if name and name in glyph:
                    out.reject(
                        "untranslated",
                        f"{name} is inside a kept span: a name is never left Chinese, the draft says {job.targets.get(name) or '?'}",
                    )
        if source:
            body, note, problems = settle_title(body, source)
            if note:
                out.notes.append(note)
            for problem in problems:
                out.reject(problem["kind"], problem["detail"])
        # Names are the reviewer's: a chapter may call someone by title, form of address or
        # pronoun instead of the pinned spelling, and a near-miss spelling is a judgement.
        out.files["draft.md"] = body
    if "findings.md" in out.files:
        parsed = parse_findings(out.files["findings.md"])
        out.directives.extend(parsed)
    return out


NEW_NAME = re.compile(r"^\s*(?:\[([a-zA-Z]+)\]\s*)?([^\s→:，,。]+)\s*(?:→|->|=>|:)\s*(.+?)\s*$")


def new_names(directives: list[dict]) -> tuple[list[dict], list[str]]:
    """Split a role's `> new:` lines into the names they name and the lines that will not say."""
    named: list[dict] = []
    loose: list[str] = []
    for directive in directives:
        if str(directive.get("kind") or "") != "new":
            continue
        detail = str(directive.get("detail") or "").strip()
        if not detail:
            continue
        m = NEW_NAME.match(detail)
        kind = (m.group(1) or "").lower() if m else ""
        term = m.group(2).strip() if m else ""
        target = m.group(3).strip() if m else ""
        if kind not in KINDS or not term or not target or _CJK.search(target):
            loose.append(detail)
            continue
        named.append({"term": term, "kind": kind, "target": target, "detail": detail})
    return named, loose


def split_directives(text: str) -> tuple[str, list[dict]]:
    """Pull the `> note:` / `> new:` / `> unclear:` lines out of a draft."""
    found = [{"kind": m.group(1), "detail": m.group(2).strip()} for m in DIRECTIVE.finditer(text)]
    body = DIRECTIVE.sub("", text).rstrip() + "\n"
    return body, found


EDITABLE_KINDS = frozenset({"untranslated"})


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
    stray = [m.group(0) for m in _CJK.finditer(_blank_out(draft))]
    if stray:
        sample = "".join(stray[:12])
        problems.append({"kind": "untranslated", "detail": f"{len(stray)} CJK characters left in the draft: {sample}…"})
    ratio = _ratio(source, draft)
    if ratio < 0.25:
        problems.append({"kind": "short", "detail": f"draft is {ratio:.0%} of the source length"})
    return problems


def paragraphs(text: str) -> list[str]:
    return [p.strip() for p in re.split(r"\n\s*\n", text.strip()) if p.strip()]


def kept_spans(text: str) -> list[tuple[str, str]]:
    """(the character, its literal meaning) for every span the draft marked as meant to stay."""
    out: list[tuple[str, str]] = []
    for m in KEEP_SPAN.finditer(text):
        head, arrow, tail = m.group(1).partition(KEEP_ARROW)
        if arrow and head.strip():
            out.append((head.strip(), tail.strip()))
    return out


def _blank_out(text: str) -> str:
    """The text with every kept span replaced by spaces: same offsets, nothing to count."""

    def blank(m: re.Match) -> str:
        head, arrow, _ = m.group(1).partition(KEEP_ARROW)
        return " " * len(m.group(0)) if arrow and head.strip() else m.group(0)

    return KEEP_SPAN.sub(blank, text)


def _ratio(source: str, draft: str) -> float:
    def weight(text: str) -> float:
        cjk = len(_CJK.findall(text))
        other = len(re.sub(r"[\s#>*_-]", "", text)) - cjk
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
    "mis_parse",
    "chrome_in_body",
    "needs_browser",
    "browser",
    "missing_chapters",
    "wrong_number",
    "wrong_identity",
    "overfetch",
    "note_lost",
    "truncated_chapter",
    "fragile",
    "unsafe",
    "other",
)


def parse_findings(text: str) -> list[dict]:
    """Read `findings.md` as the structured list it is asked to be.

    A finding is its bullet plus every line that runs until the next bullet, because that is how a
    sentence gets finished across a wrap. Taking only the line the bullet started on hands the next
    round the first half of an argument, ending mid-word, and a round spent guessing the rest of a
    sentence is a round lost.
    """
    out: list[dict] = []
    open_row: dict | None = None
    for line in text.splitlines():
        m = re.match(r"^\s*[-*]\s*\[(blocking|cosmetic)\]\s*([a-z_]+)\s*(?:¶\s*(\d+))?\s*[:—-]\s*(.+)$", line)
        if m:
            kind = m.group(2)
            open_row = {
                "severity": m.group(1),
                "kind": kind if kind in FINDING_KINDS else "addition",
                "paragraph": int(m.group(3)) if m.group(3) else None,
                "detail": m.group(4).strip(),
                "unknown_kind": "" if kind in FINDING_KINDS else kind,
            }
            out.append(open_row)
            continue
        if open_row is not None and line.strip() and not line.lstrip().startswith("#"):
            open_row["detail"] = f"{open_row['detail']} {line.strip()}".strip()
    return out


def findings_to_rows(findings: list[dict]) -> list[dict]:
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
