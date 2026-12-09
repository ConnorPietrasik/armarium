"""A fake `pi`, run the way the guest runner will run it.

Same shape as `mocks/llm_server.py`, for the same reason: the app's agent path has to be testable
with no node, no network and no model. This is the code-under-test for anything a real `pi` does
that a test has to survive — it writes its answer to a file, it reports an event stream whose
completed assistant messages carry the usage, it leaves stray files behind when a model decides to
be creative, and it produces drafts with Chinese still in them and prompt markers echoed back.

The event stream is shaped from pi's own `docs/json.md`, not from whatever the app happens to read.
That is not pedantry: this mock used to invent a `messageUsage` key on `turn_end`, the app read it
back, and the first live run — 165 seconds of a thinking model — reported 0 tokens in and 0 out while
316 offline tests watched the arithmetic pass. A mock has to be right about the wire, not merely
convenient.

Nothing here is nice to the app on purpose. A mock that always returns a clean `draft.md` proves
only that the happy path parses.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field, replace


@dataclass
class PiRun:
    """One agent run as the guest would have produced it.

    `files` is the answer's content, and it may also be a callable that takes the job and returns the
    content. That is not cleverness for its own sake: a suite that runs the same role over sixty
    chapters cannot hand all sixty one fixed `draft.md`, and the chat path's mock router had exactly
    the same feature (`stub_translation(asked_for(blob))`) for exactly the same reason — the answer a
    contract accepts depends on the chapter it is answering.
    """

    files: object = field(default_factory=dict)
    errors: int = 0
    error_message: str = ""
    stop_reason: str = "stop"
    tokens_in: int = 1000
    tokens_out: int = 500
    reasoning_tokens: int = 0
    # Empty on purpose, and `run()` fills it in from the job it was shown. A fixed default like
    # `("read", "write")` shows up in every canned run, so a test that asserted on the tool trace was
    # asserting on the mock's constant: a scripted reviewer run "used" a translator's tools.
    tools: tuple[str, ...] = ()
    extra_files: tuple[str, ...] = ()  # files the role was never asked for; the app must ignore them

    def as_result(self) -> dict:
        """The JSONL pi 1.8.0 emits for a run like this one, in the order the runner would see it.

        One turn: the ask, an assistant message that uses a few tools and stops, the turn that
        closed with it. Usage lives on the completed assistant message (`message_end.message.usage`)
        and cumulatively on `message_update`; `turn_end` carries that same message and its tool
        results, so it is never a second copy of the cost. A call that failed and was re-asked is an
        `auto_retry_start`, which is pi's own account of a paid attempt.
        """
        stamp = int(now() * 1000)
        use = {
            "input": self.tokens_in,
            "output": self.tokens_out,
            "cacheRead": 0,
            "cacheWrite": 0,
            "reasoning": self.reasoning_tokens,
            "totalTokens": self.tokens_in + self.tokens_out + self.reasoning_tokens,
            "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0},
        }
        ask = {"role": "user", "content": "translate the chapter", "timestamp": stamp}
        reply = {
            "role": "assistant",
            "content": [{"type": "text", "text": "written"}],
            "stopReason": self.stop_reason,
            "usage": use,
            "timestamp": stamp + 1000,
        }
        if self.error_message and self.stop_reason in ("error", "aborted"):
            reply["errorMessage"] = self.error_message
        events: list[dict] = [
            {"type": "session", "version": 3, "id": "fake-session", "timestamp": stamp, "cwd": "/tmp"},
            {"type": "agent_start"},
            {"type": "turn_start"},
            {"type": "message_start", "message": ask},
            {"type": "message_end", "message": ask},
            {"type": "message_start", "message": {**reply, "content": [], "stopReason": "pending"}},
        ]
        for i in range(self.errors):
            events.append(
                {
                    "type": "auto_retry_start",
                    "attempt": i + 1,
                    "maxAttempts": 3,
                    "delayMs": 2000,
                    "errorMessage": self.error_message or f"fake error {i}",
                }
            )
        events.append(
            {
                "type": "message_update",
                "usage": use,
                "assistantMessageEvent": {"type": "text_delta", "contentIndex": 0, "delta": "written"},
            }
        )
        for n, tool in enumerate(self.tools):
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
        events.append({"type": "agent_settled", "aborted": self.stop_reason == "aborted"})
        return {"events": events, "files": dict(self.files)}


def run(role: str, job: dict, canned: PiRun | None = None) -> dict:
    """Produce a run for `role` from the job the app assembled.

    `canned` is what the mock guest decided to answer with, and `None` means "the default for this
    role": the defaults are deliberately bad — a translator draft with Chinese left in it, an empty
    librarian — because a mock that always returns a clean file proves nothing.
    """
    files = job.get("files") or {}
    if canned is not None:
        # explicit content; the role defaults below are what it replaces
        given = canned.files(job) if callable(canned.files) else canned.files
        out = dict(given)
        for stray in canned.extra_files:
            out[stray] = "something the role was not asked to write"
        # `as_result()` on a *copy*: the caller's PiRun is a value a test may reuse for another role,
        # and filling in this role's tool trace on it would leak that trace into the next chapter.
        # `files` is resolved before `as_result()` runs, because `as_result()` reports the files it
        # was given: leaving a callable on the copy makes the mock's own report crash.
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


#: CJK punctuation, as the mark an English reader has already seen.
_PUNCT = {"，": ",", "。": ".", "！": "!", "？": "?", "：": ":", "；": ";", "、": ","}

#: A cycle of ordinary English words, cycled one per CJK character by `faithful()` below.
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
    """A draft of *this* chapter that the contract accepts: 1:1 paragraphs, decided names from the
    index it was shown, no CJK left, and enough English on the page.

    This is `faithful_draft` for a suite that runs one role over many chapters — the end-to-end road,
    where a canned string would be refused for length on chapter one and the test would spend itself
    arguing with the checker instead of watching the road. It is deliberately still a stub: it says
    `_WORDS`, not a translation, so no test mistakes it for a model and no assertion can claim the
    English reads well. The deliberately-bad default answer stays the default; a test that wants a
    refusal scripts one.
    """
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
    """One paragraph: decided names in from the index, every other CJK run expanded to English words.

    One word per character is the trick that makes the length honest — a Chinese character is worth
    about 0.7 English words, so a run of N of them has to come back as roughly N words or the
    checker is right to call the draft short.
    """
    targets = re.findall(r"^- (\S+) → ([^(·—]+)", index, re.M)
    line = para
    for term, target in targets:
        # the trailing space is not decoration: the next token is an expanded CJK run, and without it
        # the decided name comes back welded to the word after it (`Xi Zhiwent`)
        line = line.replace(term, target.strip() + " ")
    # CJK punctuation becomes the ASCII mark it means, so the paragraphs read as paragraphs. The
    # checker does not care and neither should this, but text that runs together as `Xi Zhiwent`
    # makes a person reading a failure log suspect the fixture first and their own code second.
    line = re.sub(r"[，。！？：；、]", lambda m: " " + _PUNCT.get(m.group(0), ","), line)
    line = line.replace("\u201c", '"').replace("\u201d", '"').replace("\u2018", "'").replace("\u2019", "'")

    def expand(match: re.Match[str]) -> str:
        run = match.group(0)
        start = ord(run[0]) % len(_WORDS)
        return " ".join(_WORDS[(start + i) % len(_WORDS)] for i in range(len(run)))

    line = re.sub(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff]+", expand, line)
    return re.sub(r"[ \t]{2,}", " ", line).strip()


def _copy_the_matching_example(files: dict) -> PiRun:
    """The drafter's default: return the reference adapter whose hosts the evidence actually shows.

    Deliberately unclever. A fake that invents a parser would be writing code the test did not ask
    about, and the pipeline's own checks would be grading the mock's improvisation instead of its own
    acceptance rules. Copying the shipped example *is* the interesting default — it is the case where
    the draft is correct, the reviewer should accept it, and everything after that is plumbing. A test
    that needs a bad draft scripts one.
    """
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
        # No example fits the pages. The honest drafter says so; the app's checks then refuse the
        # draft for the emptiness that it is, which is the behaviour under test, not a bug here.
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
    """A "translation" with no Chinese in it and one paragraph per source paragraph.

    Not a joke: the contract's checks are about structure and spelling, and a fake that writes
    plausible English *shaped like the source* is what lets an offline test prove the app accepts a
    faithful draft and refuses a stub, without a model in the loop. Names come from the index it was
    shown, so a job that forgot to ship an index produces a draft the app refuses for spelling.
    """
    targets = re.findall(r"^- (\S+) → ([^(·—]+)", index, re.M)
    out = []
    for para in [p for p in re.split(r"\n\s*\n", source.strip()) if p.strip()]:
        line = para
        for term, target in targets:
            line = line.replace(term, target.strip())
        line = re.sub(
            r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff]+", "something in Chinese", line
        )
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


# What a role is seen doing in the event stream, when a test did not name its own tools. A real run
# looks like this too: the translator finds the job directory before it reads it, and the reviewer
# reads its own draft before it writes a finding about it.
_TRACE = {
    "translator": ("read", "ls", "read", "write"),
    "reviewer": ("read", "read", "read", "write"),
    "fixer": ("read", "read", "edit", "write"),
    "librarian": ("read", "ls", "read", "write"),
    "adapter_drafter": ("read", "ls", "read", "grep", "write", "write"),
    "adapter_reviewer": ("read", "read", "read", "write"),
}
