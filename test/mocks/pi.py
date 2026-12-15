"""A fake `pi`, run the way the guest runner will run it."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field, replace


@dataclass
class PiRun:
    """One agent run as the guest would have produced it."""

    files: object = field(default_factory=dict)
    errors: int = 0
    error_message: str = ""
    stop_reason: str = "stop"
    tokens_in: int = 1000
    tokens_out: int = 500
    reasoning_tokens: int = 0
    tools: tuple[str, ...] = ()
    extra_files: tuple[str, ...] = ()

    def as_result(self) -> dict:
        """The JSONL pi 1.8.0 emits for a run like this one, in the order the runner would see it."""
        events = events_for(
            tokens_in=self.tokens_in,
            tokens_out=self.tokens_out,
            reasoning=self.reasoning_tokens,
            stop_reason=self.stop_reason,
            errors=self.errors,
            error_message=self.error_message,
            tools=self.tools,
        )
        return {"events": events, "files": dict(self.files)}


def usage_block(tokens_in: int, tokens_out: int, reasoning: int) -> dict:
    """pi 1.8.0's `Usage`, as documented in its docs/message-types.md."""
    return {
        "input": tokens_in,
        "output": tokens_out,
        "cacheRead": 0,
        "cacheWrite": 0,
        "reasoning": reasoning,
        "totalTokens": tokens_in + tokens_out + reasoning,
        "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0},
    }


def events_for(
    *,
    tokens_in: int = 1000,
    tokens_out: int = 500,
    reasoning: int = 0,
    stop_reason: str = "stop",
    errors: int = 0,
    error_message: str = "",
    tools: tuple[str, ...] = (),
) -> list[dict]:
    """One run's event stream, the only place the shape of pi's JSONL is written down."""
    stamp = int(now() * 1000)
    use = usage_block(tokens_in, tokens_out, reasoning)
    ask = {"role": "user", "content": "translate the chapter", "timestamp": stamp}
    reply = {
        "role": "assistant",
        "content": [{"type": "text", "text": "written"}],
        "stopReason": stop_reason,
        "usage": use,
        "timestamp": stamp + 1000,
    }
    if error_message and stop_reason in ("error", "aborted"):
        reply["errorMessage"] = error_message
    events: list[dict] = [
        {"type": "session", "version": 3, "id": "fake-session", "timestamp": stamp, "cwd": "/tmp"},
        {"type": "agent_start"},
        {"type": "turn_start"},
        {"type": "message_start", "message": ask},
        {"type": "message_end", "message": ask},
        {"type": "message_start", "message": {**reply, "content": [], "stopReason": "pending"}},
    ]
    for i in range(errors):
        events.append(
            {
                "type": "auto_retry_start",
                "attempt": i + 1,
                "maxAttempts": 3,
                "delayMs": 2000,
                "errorMessage": error_message or f"fake error {i}",
            }
        )
    events.append(
        {
            "type": "message_update",
            "usage": use,
            "assistantMessageEvent": {"type": "text_delta", "contentIndex": 0, "delta": "written"},
        }
    )
    for n, tool in enumerate(tools):
        call = f"call-{n}"
        events.append({"type": "tool_execution_start", "toolCallId": call, "toolName": tool, "args": {}})
        events.append(
            {
                "type": "tool_execution_end",
                "toolCallId": call,
                "toolName": tool,
                "result": {"content": []},
                "isError": False,
                "durationMs": 40,
            }
        )
    events.append({"type": "message_end", "message": reply})
    events.append({"type": "turn_end", "message": reply, "toolResults": []})
    events.append({"type": "agent_end", "messages": [ask, reply], "willRetry": False})
    events.append({"type": "agent_settled", "aborted": stop_reason == "aborted"})
    return events


def run(role: str, job: dict, canned: PiRun | None = None) -> dict:
    """Produce a run for `role` from the job the app assembled."""
    files = job.get("files") or {}
    if canned is not None:
        given = canned.files(job) if callable(canned.files) else canned.files
        out = dict(given)
        for stray in canned.extra_files:
            out[stray] = "something the role was not asked to write"
        answered = replace(canned, files=out, tools=canned.tools or _TRACE.get(role, ("read", "write")))
        return answered.as_result() | {"files": out}

    chapter_text = files.get("chapter.md", "")
    if role == "translator":
        draft = _echo_translation(chapter_text, files.get("index.md", ""))
        return PiRun(files={"draft.md": draft}, tools=("read", "ls", "read", "write")).as_result()
    if role == "reviewer":
        return PiRun(
            files={"findings.md": "- [cosmetic] register ¶1: no blocking findings\n"},
            tools=("read", "read", "write"),
        ).as_result()
    if role == "fixer":
        return PiRun(files={"draft.md": files.get("draft.md", "")}, tools=("read", "edit")).as_result()
    if role == "librarian":
        return PiRun(files={}, tools=("read", "ls")).as_result()
    if role == "adapter_drafter":
        return _copy_the_matching_example(files).as_result()
    if role == "adapter_reviewer":
        return PiRun(
            files={"findings.md": "- [cosmetic] other: no blocking findings\n"},
            tools=("read", "read", "read", "write"),
        ).as_result()
    raise AssertionError(f"the fake pi has no default for role {role!r}")


_PUNCT = {"，": ",", "。": ".", "！": "!", "？": "?", "：": ":", "；": ";", "、": ","}

_WORDS = (
    "the",
    "gate",
    "was",
    "quiet",
    "then",
    "she",
    "said",
    "nothing",
    "outside",
    "snow",
    "he",
    "looked",
    "back",
    "once",
    "and",
    "went",
    "in",
    "her",
    "hand",
    "cold",
)


def faithful(job: dict) -> dict:
    files = job.get("files") or {}
    source = str(files.get("chapter.md") or "")
    index = str(files.get("index.md") or "")
    return {"draft.md": faithful_draft(source, index)}


def faithful_draft(source: str, index: str) -> str:
    """The text `faithful()` writes. Split out so a test can assert on it without a job."""
    out = []
    for para in [p for p in re.split(r"\n\s*\n", source.strip()) if p.strip()]:
        line = _named(para, index)
        out.append(line.strip())
    return "\n\n".join(out) + "\n"


def _named(para: str, index: str) -> str:
    """One paragraph: decided names in from the index, every other CJK run expanded to English words."""
    targets = re.findall(r"^- (\S+) → ([^(·—]+)", index, re.M)
    line = para
    for term, target in targets:
        line = line.replace(term, target.strip() + " ")
    line = re.sub(r"[，。！？：；、]", lambda m: " " + _PUNCT.get(m.group(0), ","), line)
    line = line.replace("\u201c", '"').replace("\u201d", '"').replace("\u2018", "'").replace("\u2019", "'")

    def expand(match: re.Match[str]) -> str:
        run = match.group(0)
        start = ord(run[0]) % len(_WORDS)
        return " ".join(_WORDS[(start + i) % len(_WORDS)] for i in range(len(run)))

    line = re.sub(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff]+", expand, line)
    return re.sub(r"[ \t]{2,}", " ", line).strip()


def _copy_the_matching_example(files: dict) -> PiRun:
    """The drafter's default: return the reference adapter whose hosts the evidence actually shows."""
    import json as _json

    manifest = files.get("pages/manifest.json") or "{}"
    try:
        urls = [str(page.get("url") or "") for page in _json.loads(manifest).get("pages") or []]
    except ValueError:
        urls = [str(k) for k in files if str(k).startswith("pages/")]
    seen = " ".join(urls) + " " + " ".join(str(k) for k in files)
    best, best_name = "", ""
    for name, text in sorted(files.items()):
        if not str(name).startswith("examples/") or not str(name).endswith(".py"):
            continue
        score = sum(1 for token in _host_tokens(seen) if token and token in str(text))
        if score > 0 and score >= len(_host_tokens(seen)) // 2 and score > len(best):
            best, best_name = str(text), str(name)
    if not best:
        return PiRun(
            files={
                "out/adapter.py": "",
                "out/report.md": "# report\n\nnothing in examples/ matches these pages; refusing to guess.\n",
            },
            tools=("read", "ls", "read", "write"),
        )
    return PiRun(
        files={
            "out/adapter.py": best,
            "out/report.md": (
                "# report\n\n"
                f"shape: copied {best_name.split('/')[-1]} verbatim; every selector in it is quoted "
                "from the pages shown.\n"
                "hosts: as declared by that example.\n"
                "bulk: as declared by that example.\n"
                "unknowns: none taken from imagination.\n"
            ),
        },
        tools=("read", "ls", "read", "grep", "write", "write"),
    )


def _host_tokens(text: str) -> list[str]:
    out = []
    for word in text.replace('"', " ").replace("'", " ").replace(",", " ").split():
        if "." in word and "/" not in word and len(word) > 4:
            out.append(word.strip("<>()[]").lower())
    return out


def _echo_translation(source: str, index: str) -> str:
    """A "translation" with no Chinese in it and one paragraph per source paragraph."""
    targets = re.findall(r"^- (\S+) → ([^(·—]+)", index, re.M)
    out = []
    for para in [p for p in re.split(r"\n\s*\n", source.strip()) if p.strip()]:
        line = para
        for term, target in targets:
            line = line.replace(term, target.strip())
        line = re.sub(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff]+", "something in Chinese", line)
        out.append(line.strip())
    return "\n\n".join(out) + "\n"


def waited(events: list[dict]) -> float:
    """How long the run took, in seconds, from the timestamps pi puts on its messages."""
    stamps = [
        float(m["timestamp"])
        for e in events
        if isinstance(e, dict) and isinstance(e.get("message"), dict)
        for m in [e["message"]]
        if isinstance(m.get("timestamp"), (int, float))
    ]
    return (max(stamps) - min(stamps)) / 1000 if len(stamps) > 1 else 0.0


def now() -> float:
    return time.time()


_TRACE = {
    "translator": ("read", "ls", "read", "write"),
    "reviewer": ("read", "read", "read", "write"),
    "fixer": ("read", "read", "edit"),
    "librarian": ("read", "ls", "read", "write"),
    "adapter_drafter": ("read", "ls", "read", "grep", "write", "write"),
    "adapter_reviewer": ("read", "read", "read", "write"),
}
