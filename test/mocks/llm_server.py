"""Mock model router — OpenAI-compatible, scripted, recording.

Stdlib only, because the whole suite has to run with no network, no VM, no model and no server.

What it fakes is an OpenAI-compatible **router**, and it fakes only what the app can still ask of
one now that every chapter role is a `pi` run in the scraper VM: `GET /v1/models` (with
`max_model_len`, which is where the app learns a window) and `POST /v1/chat/completions`, which the
preflight probe and the anomaly continuity probe are the only callers of.

It keys on the **model**, never on a role name. That is not a simplification, it is the wire: an
OpenAI router is told a model and a prompt and has no idea that one prompt came from the reviewer and
another from the fixer. The mock used to guess a role out of the system prompt (`"Reviewer — task
contract" in system`) and script itself accordingly, which quietly invented an interface the real
router does not have — and it stopped being true the moment the prompt files it sniffed were deleted.
A test that wants per-role behaviour scripts the model that role is configured with.

  POST /mock/script    {"radiance": [...], ...}      queued answers per model (last entry repeats)
  GET  /mock/requests  recorded requests
  POST /mock/reset     clear the log + restore defaults
  POST /mock/faults    {"models": [...], "status": {...}, "malformed": {...},
                        "reasoning_eats": {...}, "latency_ms": n}

A scripted answer may be a string (sent as the assistant text), a dict with `raw` (sent verbatim,
with `status`), or any other dict (serialised as JSON text, which is what a model that answers in
JSON looks like on the wire).
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler
from typing import Any

from test.mocks.http import QuietServer

#: The mock's key. Tests set the same value in the env var the app resolves, so a missing
#: or wrong key is a real 401 path, not a skipped assertion.
MOCK_KEY = "mock-llm-key"
#: what an unscripted call answers. Short, non-empty and plain: the preflight probe needs a
#: completion, and `anomaly.continuity_probe` wants one word, so a test that cares about the
#: verdict scripts one instead of trusting this.
DEFAULT_ANSWER = "stub answer"


def asked_for(body: dict) -> str:
    """The user text of a request — what the app actually sent, for a test to assert on."""
    return "\n".join(
        str(m.get("content", "")) for m in (body.get("messages") or []) if m.get("role") == "user"
    )


class MockRouter:
    """Threaded mock router on 127.0.0.1:0. One instance per test."""

    def __init__(self, model: str = "radiance") -> None:
        self.model = model
        self.key = MOCK_KEY
        self._lock = threading.Lock()
        self._requests: list[dict] = []
        self._script: dict[str, list[Any]] = {}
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

    def script(self, **per_model: list[Any]) -> None:
        """Queue responses per model. When a queue empties, its last entry repeats, so
        "answers twice then goes quiet" is a two-entry script."""
        with self._lock:
            for model, items in per_model.items():
                self._script[model] = list(items)

    def faults(self, **kw) -> None:
        with self._lock:
            self._faults.update(kw)

    def reset(self) -> None:
        with self._lock:
            self._requests = []
            self._script = {}
            self._faults = {
                "models": [self.model],
                "status": {},
                "malformed": {},
                "latency_ms": 0,
                "reasoning_eats": {},
            }
            self._eaten = {}

    def requests(self, model: str | None = None) -> list[dict]:
        """Recorded requests, optionally only those that asked for `model`."""
        with self._lock:
            out = list(self._requests)
        return [r for r in out if model is None or r["model"] == model]

    # --- serving ----------------------------------------------------------

    def handle_models(self, headers: dict) -> tuple[int, dict]:
        if headers.get("authorization", "") != self._expected_auth():
            return 401, {"error": "bad key"}
        return 200, {"object": "list", "data": [{"id": m, "object": "model"} for m in self._faults["models"]]}

    def handle_completions(self, body: dict, headers: dict) -> tuple[int, Any]:
        if headers.get("authorization", "") != self._expected_auth():
            return 401, {"error": "bad key"}
        messages = body.get("messages") or []
        asked = str(body.get("model") or "")
        rec = {
            "asked_for": asked,
            "model": body.get("model"),
            "max_tokens": body.get("max_tokens"),
            "temperature": body.get("temperature"),
            "auth": headers.get("authorization", ""),
            "headers": dict(headers),
            "body": body,
            "chars_in": sum(len(m.get("content", "")) for m in messages),
            "user_text": asked_for(body),
            "system_head": next(
                (m.get("content", "")[:60] for m in messages if m.get("role") == "system"), ""
            ),
        }
        with self._lock:
            self._requests.append(rec)
            status = int(self._faults["status"].get(asked, 200))
            malformed = bool(self._faults["malformed"].get(asked))
            latency = int(self._faults.get("latency_ms", 0))
            queue = self._script.get(asked) or []
            payload = queue.pop(0) if len(queue) > 1 else (queue[0] if queue else None)
        if latency:
            time.sleep(latency / 1000)
        if status != 200:
            return status, {"error": {"message": f"scripted {status}"}}
        if payload is None:
            payload = DEFAULT_ANSWER
        if malformed:
            return 200, {"choices": [{"message": {"content": '{"translation": "truncated'}}]}
        eaten = self._eaten_for(asked, body)
        if eaten:
            return 200, self._openai("", body, model=body.get("model") or self.model, length=True)
        if isinstance(payload, str):
            return 200, self._openai(payload, body, model=body.get("model") or self.model)
        if isinstance(payload, dict) and "raw" in payload:
            return int(payload.get("status", 200)), payload["raw"]
        return 200, self._openai(
            json.dumps(payload, ensure_ascii=False), body, model=body.get("model") or self.model
        )

    def _eaten_for(self, model: str, body: dict) -> bool:
        """reasoning_eats=N (or {"radiance": N}): answer N calls per model with the shape
        a reasoning model gives when the thinking consumed the whole output budget - HTTP
        200, finish_reason "length", no content, all the tokens in reasoning.

        A request that turns thinking off (enable_thinking:false or reasoning_effort:"none")
        is answered normally: that is what the real router does, and finding that knob is
        the whole point of the app's thinking handling."""
        ctk = body.get("chat_template_kwargs") or {}
        if ctk.get("enable_thinking") is False or body.get("reasoning_effort") == "none":
            return False
        eats = self._faults.get("reasoning_eats") or 0
        limit = int(eats.get(model, 0)) if isinstance(eats, dict) else int(eats)
        with self._lock:
            if self._eaten.get(model, 0) >= limit:
                return False
            self._eaten[model] = self._eaten.get(model, 0) + 1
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
            router.script(**data)
            return self._send(200, {"ok": True})
        if self.path == "/mock/faults":
            router.faults(**data)
            return self._send(200, {"ok": True})
        if self.path == "/mock/reset":
            router.reset()
            return self._send(200, {"ok": True})
        return self._send(404, {"error": "not found"})
