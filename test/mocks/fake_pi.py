#!/usr/bin/env python3
"""A stand-in for the `pi` binary, so the guest's real runner can be tested offline.

`app/guest/agent.py` shells out to `pi` and believes what it reads back. This is the thing it can
shell out to in a test: it records the invocation, behaves as scripted, and exits.

Recording, in the file named by `FAKE_PI_RECORD`: argv, cwd, `$HOME`, what the run directory
contains, the env's API key, and the rendered `models.json` out of `--agent-dir`. Those are the six
things a runner gets wrong in ways no unit test sees — a brief passed as a message instead of a
system prompt, an event stream placed where the agent can read it, a key expanded into a file the
agent can read, tools silently defaulted to pi's own list (which includes a shell).

Behaviour, in the JSON at `FAKE_PI_BEHAVIOUR`:

    {"files": {"draft.md": "..."}, "rc": 0, "stderr": "", "events": [...]}

`events` defaults to a realistic pi 1.8.0 stream (session header, a turn, an assistant message whose
`usage` block is what the runner reads for cost), because usage is the runner's only cost record and
a runner that reads it from nowhere would report zeros forever — which is exactly the bug a mock with
a made-up key let through.

Deliberately *not* here: any pretence of translating. `test/mocks/pi.py` is the fake that produces
plausible drafts for the app's contract checks; this one produces bytes for the guest's.
"""

from __future__ import annotations

import json
import os
import pathlib
import sys


def _usage_block(input_: int, output: int, reasoning: int) -> dict:
    """pi 1.8.0's `Usage`, as documented in its docs/message-types.md."""
    return {
        "input": input_,
        "output": output,
        "cacheRead": 0,
        "cacheWrite": 0,
        "reasoning": reasoning,
        "totalTokens": input_ + output + reasoning,
        "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0},
    }


_USE = _usage_block(4200, 610, 90)
_REPLY = {
    "role": "assistant",
    "content": [{"type": "text", "text": "written"}],
    "stopReason": "stop",
    "usage": _USE,
    "timestamp": 1700000001000,
}
DEFAULT_EVENTS = [
    {"type": "session", "version": 3, "id": "fake", "timestamp": 1700000000000, "cwd": "/tmp"},
    {"type": "agent_start"},
    {"type": "turn_start"},
    {"type": "message_start", "message": {"role": "assistant", "content": [], "stopReason": "pending"}},
    {
        "type": "message_update",
        "usage": _USE,
        "assistantMessageEvent": {"type": "text_end", "contentIndex": 0},
    },
    {"type": "message_end", "message": _REPLY},
    {"type": "turn_end", "message": _REPLY, "toolResults": []},
    {"type": "agent_end", "messages": [_REPLY], "willRetry": False},
    {"type": "agent_settled", "aborted": False},
]


def main() -> int:
    argv = sys.argv[1:]
    work = pathlib.Path.cwd()
    scripted = json.loads(os.environ.get("FAKE_PI_BEHAVIOUR") or "{}")
    seen: dict = {
        "argv": argv,
        "cwd": str(work),
        "home": os.environ.get("HOME") or "",
        "key_in_env": os.environ.get("ARMARIUM_LLM_API_KEY") or "",
        # Every name the run was spawned with, values never recorded. The runner's spawn env is an
        # allowlist, and the one thing worth asserting about an allowlist is what is *not* in it: this
        # box's environment holds the machine token, and a `pi` run is model-controlled code with a
        # `read` tool, which is all anything needs to open /proc/self/environ.
        "env": sorted(os.environ),
        # What the agent can see with `ls` and `find`. An event stream in this list is the bug the
        # smoke test paid to find: an agent that reads its own log reports on itself.
        "tree": sorted(p.relative_to(work).as_posix() for p in work.rglob("*")),
        "brief": "",
        "models": "",
    }
    if "--system-prompt" in argv:
        brief = pathlib.Path(argv[argv.index("--system-prompt") + 1])
        seen["brief"] = brief.read_text(encoding="utf-8") if brief.is_file() else f"<missing {brief}>"
    if "--agent-dir" in argv:
        models = pathlib.Path(argv[argv.index("--agent-dir") + 1]) / "models.json"
        seen["models"] = models.read_text(encoding="utf-8") if models.is_file() else "<no models.json>"

    for name, text in (scripted.get("files") or {}).items():
        target = work / str(name)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(text), encoding="utf-8")
    if scripted.get("side_effect"):
        pathlib.Path(scripted["side_effect"]).write_text(
            "the agent wrote outside its directory", encoding="utf-8"
        )

    for event in scripted.get("events") or DEFAULT_EVENTS:
        print(json.dumps(event))
    if scripted.get("stderr"):
        sys.stderr.write(str(scripted["stderr"]))
    sys.stdout.flush()
    record = os.environ.get("FAKE_PI_RECORD")
    if record:
        pathlib.Path(record).write_text(json.dumps(seen, ensure_ascii=False), encoding="utf-8")
    return int(scripted.get("rc") or 0)


if __name__ == "__main__":
    raise SystemExit(main())
