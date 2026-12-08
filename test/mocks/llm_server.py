"""Mock model router — OpenAI-compatible, scripted, recording.

The stub-only path for the whole pipeline: the driver, the convergence loop, the token
counters, the preflight gate and the error paths are all testable without inference.
Gates assert router-side (a request arrived, with the right Bearer/model/system contract)
so a test cannot pass while the transport is actually broken.

Stdlib only. Same-port control surface (never on the /v1 surface):
  POST /mock/script    {"translator": [...], "reviewer": [...], ...}
  GET  /mock/requests  recorded requests
  POST /mock/reset     clear the log + restore defaults
  POST /mock/faults    {"models": [...], "status": {...}, "malformed": {...}, "latency_ms": n}
"""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler
from typing import Any

from test.mocks.http import QuietServer

ROLES = ("translator", "reviewer", "fixer", "synopsis")
ROLE_MARKERS = {
    "Translator — task contract": "translator",
    "Reviewer — task contract": "reviewer",
    "Fixer — task contract": "fixer",
    "Synopsis — task contract": "synopsis",
}
STUB_PARAGRAPHS = 6
# The mock's key. Tests set the same value in the env var the app resolves, so a missing
# or wrong key is a real 401 path, not a skipped assertion.
MOCK_KEY = "mock-llm-key"


def detect_role(messages: list[dict]) -> str:
    system = " ".join(m.get("content", "") for m in messages if m.get("role") == "system")[:400]
    for marker, role in ROLE_MARKERS.items():
        if marker in system:
            return role
    return "synopsis"


def user_blob(messages: list[dict]) -> str:
    return "\n".join(m.get("content", "") for m in messages if m.get("role") == "user")


def extract_section(blob: str, heading: str) -> str:
    m = re.search(rf"### {re.escape(heading)}[^\n]*\n(.*?)(?=\n### |\Z)", blob, re.S)
    return m.group(1).strip() if m else ""


# The app asks for one segment of a long chapter at a time and puts the rest of the chapter
# in the prompt as context. The mock honours the markers, which is what makes the offline
# suite able to prove the app asked for a span: if the app ever forgets to delimit, or the
# model is asked for the whole chapter again, the paragraph counts stop adding up here.
SEG_BEGIN = "<<<TRANSLATE-BEGIN>>>"
SEG_END = "<<<TRANSLATE-END>>>"


def asked_for(blob: str) -> str:
    """The text the translator was actually told to render."""
    section = extract_section(blob, "source chapter")
    if SEG_BEGIN in section and SEG_END in section:
        return section.split(SEG_BEGIN, 1)[1].split(SEG_END, 1)[0].strip()
    return section


def stub_translation(source: str) -> str:
    """Deterministic 'translation': paragraph-aligned stub lines carrying a slice of the
    source, so a test can assert alignment, byte-identical untouched paragraphs, and that
    an edit landed exactly where the finding pointed."""
    paras = [p for p in source.split("\n") if p.strip()][:STUB_PARAGRAPHS]
    out = []
    for i, p in enumerate(paras, 1):
        body = p[2:] if p.startswith(">") else p
        marker = "> " if p.startswith(">") else ""
        out.append(f"{marker}P{i}: {body[:28].strip()} [stub]")
    return "\n\n".join(out) if out else "P1: empty [stub]"


def default_response(role: str, blob: str) -> dict:
    if role == "translator":
        text = stub_translation(asked_for(blob))
        return {
            "translation": text,
            "annotations": [
                {
                    "span": f"P1: {asked_for(blob).splitlines()[0][:28].strip()} [stub]"
                    if asked_for(blob)
                    else "P1: empty [stub]",
                    "kind": "idiom",
                    "source_term": "stub",
                    "note": "stub annotation",
                }
            ],
            "glossary_candidates": [
                {"term": "西稚", "target": "Xizhi", "kind": "name", "gender": "female", "notes": "stub"}
            ],
            "notes_for_reviewer": "",
        }
    if role == "reviewer":
        return {"verdict": "clean", "completeness_ratio": 1.0, "findings": []}
    if role == "fixer":
        return {"edits": [], "annotations_added": [], "unfixable": []}
    return {"summary": "stub summary"}


class MockRouter:
    """Threaded mock router on 127.0.0.1:0. One instance per test."""

    def __init__(self, model: str = "radiance") -> None:
        self.model = model
        self.key = MOCK_KEY
        self._lock = threading.Lock()
        self._requests: list[dict] = []
        self._script: dict[str, list[Any]] = {r: [] for r in ROLES}
        self._faults: dict[str, Any] = {
            "models": [model],
            "status": {},
            "malformed": {},
            "latency_ms": 0,
            "reasoning_eats": {},
        }
        self._eaten: dict[str, int] = {}
        self._server: QuietServer | None = None
        self._thread: threading.Thread | None = None

    # --- lifecycle --------------------------------------------------------

    def start(self) -> MockRouter:
        self._server = QuietServer(("127.0.0.1", 0), _Handler)
        self._server.router = self  # type: ignore[attr-defined]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    def __enter__(self) -> MockRouter:
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()

    @property
    def base_url(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_address[1]}/v1"

    # --- scripting --------------------------------------------------------

    def script(self, **per_role: list[Any]) -> None:
        """Queue responses per role. When a queue empties, its last entry repeats, so
        'reviewer reports blocking twice then clean' is a two-entry script."""
        with self._lock:
            for role, items in per_role.items():
                if role not in ROLES:
                    raise KeyError(f"unknown role {role!r}")
                self._script[role] = list(items)

    def faults(self, **kw) -> None:
        with self._lock:
            self._faults.update(kw)

    def reset(self) -> None:
        with self._lock:
            self._requests = []
            self._script = {r: [] for r in ROLES}
            self._faults = {
                "models": [self.model],
                "status": {},
                "malformed": {},
                "latency_ms": 0,
                "reasoning_eats": {},
            }
            self._eaten = {}

    def requests(self, role: str | None = None) -> list[dict]:
        with self._lock:
            out = list(self._requests)
        return [r for r in out if role is None or r["role"] == role]

    # --- serving ----------------------------------------------------------

    def handle_models(self, headers: dict) -> tuple[int, dict]:
        if headers.get("authorization", "") != self._expected_auth():
            return 401, {"error": "bad key"}
        return 200, {"object": "list", "data": [{"id": m, "object": "model"} for m in self._faults["models"]]}

    def handle_completions(self, body: dict, headers: dict) -> tuple[int, Any]:
        if headers.get("authorization", "") != self._expected_auth():
            return 401, {"error": "bad key"}
        messages = body.get("messages") or []
        role = detect_role(messages)
        rec = {
            "role": role,
            "model": body.get("model"),
            "max_tokens": body.get("max_tokens"),
            "temperature": body.get("temperature"),
            "auth": headers.get("authorization", ""),
            "headers": dict(headers),
            "body": body,
            "chars_in": sum(len(m.get("content", "")) for m in messages),
            "system_head": next(
                (m.get("content", "")[:60] for m in messages if m.get("role") == "system"), ""
            ),
        }
        with self._lock:
            self._requests.append(rec)
            status = int(self._faults["status"].get(role, 200))
            malformed = bool(self._faults["malformed"].get(role))
            latency = int(self._faults.get("latency_ms", 0))
            queue = self._script.get(role) or []
            payload = queue.pop(0) if len(queue) > 1 else (queue[0] if queue else None)
        if latency:
            time.sleep(latency / 1000)
        if status != 200:
            return status, {"error": {"message": f"scripted {status}"}}
        if payload is None:
            payload = default_response(role, user_blob(messages))
        if malformed:
            return 200, {"choices": [{"message": {"content": '{"translation": "truncated'}}]}
        eaten = self._eaten_for(role, body)
        if eaten:
            return 200, self._openai("", body, model=body.get("model") or self.model, length=True)
        if isinstance(payload, str):
            return 200, self._openai(payload, body, model=body.get("model") or self.model)
        if isinstance(payload, dict) and "raw" in payload:
            return int(payload.get("status", 200)), payload["raw"]
        return 200, self._openai(
            json.dumps(payload, ensure_ascii=False), body, model=body.get("model") or self.model
        )

    def _eaten_for(self, role: str, body: dict) -> bool:
        """reasoning_eats=N (or {"translator": N}): answer N calls per role with the shape
        a reasoning model gives when the thinking consumed the whole output budget - HTTP
        200, finish_reason "length", no content, all the tokens in reasoning.

        A request that turns thinking off (enable_thinking:false or reasoning_effort:"none")
        is answered normally: that is what the real router does, and finding that knob is
        the whole point of the app's thinking handling."""
        ctk = body.get("chat_template_kwargs") or {}
        if ctk.get("enable_thinking") is False or body.get("reasoning_effort") == "none":
            return False
        eats = self._faults.get("reasoning_eats") or 0
        limit = int(eats.get(role, 0)) if isinstance(eats, dict) else int(eats)
        with self._lock:
            if self._eaten.get(role, 0) >= limit:
                return False
            self._eaten[role] = self._eaten.get(role, 0) + 1
            return True

    def _openai(self, content: str, body: dict, *, model: str | None = None, length: bool = False) -> dict:
        prompt = sum(len(m.get("content", "")) for m in body.get("messages", []))
        asked = int(body.get("max_tokens") or 1024)
        usage = {"prompt_tokens": max(1, prompt // 4), "completion_tokens": max(1, len(content) // 4)}
        if length:  # every output token went into the thinking; there is no answer
            usage = {
                "prompt_tokens": usage["prompt_tokens"],
                "completion_tokens": asked,
                "completion_tokens_details": {"reasoning_tokens": asked},
            }
        return {
            "id": f"mock-{uuid.uuid4().hex[:8]}",
            "object": "chat.completion",
            "model": model or self.model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "length" if length else "stop",
                }
            ],
            # Deliberately crude token counts (chars/4, floor 1): enough to prove the
            # counters count and are never enforced.
            "usage": usage,
        }

    def _expected_auth(self) -> str:
        return f"Bearer {self.key}"


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:
        del args

    def _send(self, status: int, payload: Any) -> None:
        body = payload if isinstance(payload, (bytes, str)) else json.dumps(payload, ensure_ascii=False)
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        router: MockRouter = self.server.router  # type: ignore[attr-defined]
        if self.path.startswith("/v1/models"):
            status, payload = router.handle_models({k.lower(): v for k, v in self.headers.items()})
            return self._send(status, payload)
        if self.path == "/mock/requests":
            return self._send(200, router.requests())
        return self._send(404, {"error": "not found"})

    def do_POST(self) -> None:
        router: MockRouter = self.server.router  # type: ignore[attr-defined]
        length = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        headers = {k.lower(): v for k, v in self.headers.items()}
        if self.path.startswith("/v1/chat/completions"):
            try:
                body = json.loads(raw or b"{}")
            except json.JSONDecodeError:
                return self._send(400, {"error": "bad json"})
            status, payload = router.handle_completions(body, headers)
            return self._send(status, payload)
        try:
            data = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return self._send(400, {"error": "bad json"})
        if self.path == "/mock/script":
            router.script(**{k: v for k, v in data.items() if k in ROLES})
            return self._send(200, {"ok": True})
        if self.path == "/mock/faults":
            router.faults(**data)
            return self._send(200, {"ok": True})
        if self.path == "/mock/reset":
            router.reset()
            return self._send(200, {"ok": True})
        return self._send(404, {"error": "not found"})
