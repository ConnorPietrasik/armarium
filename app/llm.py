"""Translation model transport: one OpenAI-compatible endpoint, configured in Settings.

Rules that come straight from DESIGN:
* the app never touches GPU allocation and never falls back to another endpoint — if
  the configured base URL does not serve the configured model, the jobs stay ready and
  the reason is shown in the UI;
* preflight = GET /models asserting the model is present + one measured translation
  latency, run before a batch, not on every chapter;
* tokens_in/tokens_out are returned so the caller can count them. Nothing enforces them.

The key is an env-var *name* in settings (default ARMARIUM_LLM_API_KEY, a copy of
OMNISSIAH_API_KEY) — the secret itself never lives in the DB.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field, replace
from typing import Any

import httpx

RETRY_STATUS = (429, 500, 502, 503)

PREFLIGHT_PROMPT = "Translate literally, keep meaning: 他走了。"

# What a router that does not advertise a window is assumed to have, so a request can
# still name a real number: sending no max_tokens is not "uncapped", OpenAI-compatible
# servers apply a tiny default of their own (vLLM: 16), which cuts answers off far
# harder than stating the window does.
DEFAULT_CONTEXT_WINDOW = 250_000

# How to tell an OpenAI-compatible router "do not think on this call". Both dialects are
# sent because routers disagree about which one they read; this router honors both.
THINKING_OFF: dict[str, Any] = {
    "chat_template_kwargs": {"enable_thinking": False},
    "reasoning_effort": "none",
}


def _runtime(value) -> str:
    """`pi` or `chat`, and never anything else. A typo here would otherwise mean "no agents",
    which looks like a working system that happens to be slow."""
    text = str(value or "").strip().lower()
    return text if text in RUNTIMES else "chat"


def _pos_int(value) -> int | None:
    """Settings hold None/""/0 for "no limit"; anything else has to be a real number."""
    if value in (None, "", 0, "0"):
        return None
    return int(value)


# How a role is run. `chat` is the original path: one completion per role, JSON in, JSON out,
# everything pasted into one prompt. `pi` hands the role a directory and a shell-less tool set and
# reads files back. Both are supported on purpose: the chat path is what every offline test drives
# and what the operator falls back to when the VM is down, and "the agents are running" has to be a
# setting someone changes, not a redeploy.
RUNTIMES = ("chat", "pi")


class LLModelError(RuntimeError):
    def __init__(self, reason: str, *, status: int | None = None, retryable: bool = False) -> None:
        super().__init__(reason)
        self.reason, self.status, self.retryable = reason, status, retryable


# The roles the pipeline knows. A role is not an agent with its own opinions: it is a
# prompt contract plus, optionally, a model of its own.
# Every role the app may run, so a typo in `provider.roles` cannot silently give one role a different
# window, concurrency or temperature (`_role_overrides` drops unknown roles). `librarian` is here
# because a final chapter now queues one: without it the role would inherit the default model and no
# operator could point it at the cheap one, and the doctor's "how is each role run" would be a list
# with a hole in it.
# The adapter roles are settable like any other: drafting is a code-writing job that wants a
# strong model and reviewing is a reading job that often does not, and the operator is the
# one who knows which model is which.
ROLES = (
    "translator",
    "reviewer",
    "fixer",
    "synopsis",
    "librarian",
    "adapter_drafter",
    "adapter_reviewer",
)
ROLE_KEYS = ("model", "base_url", "thinking", "max_output_tokens", "runtime")


def _role_overrides(value) -> dict[str, dict]:
    """Filter role overrides to the roles that exist and the keys that mean something.

    A misspelled role is dropped rather than honoured: kept, it would sit unused forever and
    read on screen as if the override had taken effect, which is worse than it not being
    there at all.
    """
    out: dict[str, dict] = {}
    for role, over in (value or {}).items():
        if role not in ROLES:
            continue
        if isinstance(over, str):
            # "translator": "Qwen4-35B" is the shorthand anyone would write by hand in the
            # settings JSON; dropping it for the shape of a dict would be its own trap
            over = {"model": over}
        if not isinstance(over, dict):
            continue
        keep = {k: v for k, v in over.items() if k in ROLE_KEYS and v not in (None, "")}
        if keep.get("thinking") not in (None, "off", "auto", "on"):
            keep.pop("thinking")
        if "runtime" in keep:
            # Coerced here rather than trusted: `{"translator": "pi"}` reaching Provider as
            # "agent" would mean "not pi" by one reading and "pi" by another, and the only
            # observable difference is that the queue never moves.
            keep["runtime"] = _runtime(keep["runtime"])
        if "base_url" in keep:
            keep["base_url"] = str(keep["base_url"]).rstrip("/")
        if "max_output_tokens" in keep:
            pos = _pos_int(keep["max_output_tokens"])
            keep.pop("max_output_tokens")
            if pos is not None:
                keep["max_output_tokens"] = pos
        if keep:
            out[str(role)] = keep
    return out


@dataclass
class Provider:
    base_url: str
    model: str
    api_key_env: str = "ARMARIUM_LLM_API_KEY"
    timeout_s: float = 1800.0  # 0 = no client timeout: let the model take as long as it needs
    extra_headers: dict[str, str] = field(default_factory=dict)
    concurrency: int = 3
    run_window: dict | None = None
    retries: int = 3
    # Reasoning control, measured against the real router on a chapter-length task:
    #   off  — send enable_thinking:false + reasoning_effort:"none" (16 s, clean answer)
    #   auto — send nothing; if the model spends the whole budget thinking, retry once
    #          with thinking off and say so on the chapter
    #   on   — send nothing and let it think (this router used 40 000/40 000 tokens on one
    #          chapter and still returned no text; thinking_budget was ignored outright)
    thinking: str = "auto"
    # `chat` or `pi`; see RUNTIME. Which roles exist and what they are shown is identical either
    # way — this only chooses who does the work and how the answer comes back.
    # "chat" here is a fail-safe, not the shipped answer: `DEFAULT_SETTINGS` in `app/db.py` says
    # "pi", and a provider dict that leaves the key out is not an unconfigured app but a typo or a
    # hand-written one. Spending money on VM runs nobody asked for is the worse way to be wrong.
    runtime: str = "chat"
    extra_body: dict[str, Any] = field(default_factory=dict)
    # Output budget = whatever the model's own context window leaves free, unless the
    # operator names a number. This is not a cost control: it is what makes the request
    # able to finish. `context_window` is filled from the router's own /models answer at
    # preflight when it advertises one.
    max_output_tokens: int | None = None
    context_window: int | None = None
    # Per-role overrides: `{"translator": {"model": "Qwen4-35B"}, "reviewer": {"model":
    # "Qwen3.8-27B"}}`. Which model answers is a per-role call; what the role is shown, how
    # big its ask is and how it is retried are shared, so an override cannot quietly give one
    # role a smaller window or a different politeness. The api key still comes from the one
    # env var named above.
    roles: dict[str, dict] = field(default_factory=dict)

    @classmethod
    def from_settings(cls, settings: dict) -> Provider:
        p = settings or {}
        thinking = str(p.get("thinking") or "auto").strip().lower()
        if thinking not in ("off", "auto", "on"):
            thinking = "auto"
        return cls(
            base_url=str(p.get("base_url", "")).rstrip("/"),
            model=str(p.get("model", "")),
            api_key_env=str(p.get("api_key_env", "ARMARIUM_LLM_API_KEY")),
            timeout_s=float(p.get("timeout_s", 1800)),
            extra_headers=dict(p.get("extra_headers") or {}),
            concurrency=int(p.get("concurrency", 3)),
            run_window=p.get("run_window"),
            retries=int(p.get("retries", 3)),
            thinking=thinking,
            runtime=_runtime(p.get("runtime")),
            extra_body=dict(p.get("extra_body") or {}),
            max_output_tokens=_pos_int(p.get("max_output_tokens")),
            context_window=_pos_int(p.get("context_window")),
            roles=_role_overrides(p.get("roles")),
        )

    def runtime_for(self, role: str | None) -> str:
        """How this role is run. Roles are cut over one at a time — a translator can be a `pi`
        run in the VM while its reviewer is still a completion — so the answer is per role and
        not per provider."""
        return self.for_role(role).runtime

    def uses_agents(self, role: str | None = None) -> bool:
        """True when the role (or any role, given none) is a `pi` run in the scraper VM."""
        if role is None:
            return self.runtime == "pi" or any(r == "pi" for r in self.role_runtimes().values())
        return self.runtime_for(role) == "pi"

    def role_runtimes(self) -> dict[str, str]:
        """Every role and how it will be run, for the UI and the doctor."""
        return {role: self.runtime_for(role) for role in ROLES}

    def for_role(self, role: str | None) -> Provider:
        """The provider as one role sees it — itself when that role has no override."""
        over = self.roles.get(role or "") or {}
        if not over:
            return self
        # roles is emptied on the copy: two overrides must not stack into a third thing
        return replace(self, roles={}, **over)

    def models_in_use(self) -> dict[str, str]:
        """Every model this provider will actually call, by role."""
        return {role: self.for_role(role).model for role in ROLES}

    def body_for(self, max_tokens: int, temperature: float, *, thinking_off: bool = False) -> dict[str, Any]:
        """The request body. `thinking_off` is used when the provider says off, when a
        probe measures latency (a reasoning pass would make the number meaningless), and
        when an "auto" call has to be rescued mid-flight."""
        body: dict[str, Any] = {"max_tokens": max_tokens, "temperature": temperature}
        body.update(self.extra_body)
        if thinking_off:
            body.update(THINKING_OFF)
        return body

    def asks_for_no_thinking(self) -> bool:
        """True when the provider, or the operator's extra_body, already turns thinking off."""
        return self.thinking == "off" or any(self.extra_body.get(k) == v for k, v in THINKING_OFF.items())

    def api_key(self) -> str:
        return os.environ.get(self.api_key_env, "")

    @property
    def models_url(self) -> str:
        return f"{self.base_url}/models"

    @property
    def completions_url(self) -> str:
        return f"{self.base_url}/chat/completions"


@dataclass
class Completion:
    text: str
    tokens_in: int
    tokens_out: int
    model: str
    latency_ms: int
    finish_reason: str = ""
    reasoning_tokens: int = 0
    note: str = ""
    budget: int = 0  # the output budget the request actually asked for


@dataclass
class PreflightResult:
    ok: bool
    reason: str
    models: tuple[str, ...] = ()
    latency_ms: int | None = None
    checked_at: float = 0.0
    # which model each role will actually call, so the UI can show the split rather than
    # one model name standing in for four
    roles: dict[str, str] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "reason": self.reason,
            "models": list(self.models),
            "roles": self.roles,
            "latency_ms": self.latency_ms,
            "checked_at": self.checked_at or time.time(),
        }


class LLM:
    def __init__(self, provider: Provider, client: httpx.Client | None = None) -> None:
        self.provider = provider
        # timeout_s = 0 means no client timeout at all. A model that thinks before it
        # translates can hold a request open longer than any number this repo could pick,
        # and the wrong number here kills a chapter that was going to answer.
        self._client = client or httpx.Client(timeout=None if provider.timeout_s <= 0 else provider.timeout_s)

    def close(self) -> None:
        self._client.close()

    def _headers(self, prov: Provider | None = None) -> dict[str, str]:
        prov = prov or self.provider
        key = prov.api_key()
        h = {"Content-Type": "application/json", **prov.extra_headers}
        if key:
            h["Authorization"] = f"Bearer {key}"
        return h

    def output_budget(self, prompt_chars: int, prov: Provider | None = None) -> int:
        """Ask for everything the window leaves free.

        There is no per-role cap in this app: a request that cannot hold the answer turns
        into a clipped JSON document, and a clipped review is worse than no review. The
        number still has to be *named* (servers apply a 16-token default when you omit
        it), so it is derived from the model's advertised window minus the prompt.
        """
        prov = prov or self.provider
        if prov.max_output_tokens:
            return prov.max_output_tokens
        window = prov.context_window or DEFAULT_CONTEXT_WINDOW
        # CJK-dense source runs close to one token per character, so budget the prompt
        # pessimistically and keep the response's own framing out of the way.
        prompt_estimate = prompt_chars + 2048
        return max(1024, window - prompt_estimate)

    def list_model_details(self) -> list[dict]:
        try:
            r = self._client.get(self.provider.models_url, headers=self._headers())
        except httpx.HTTPError as e:
            raise LLModelError(
                f"cannot reach {self.provider.models_url}: {type(e).__name__}", retryable=True
            ) from e
        if r.status_code == 401:
            raise LLModelError("model router rejected the key (401)", status=401)
        if r.status_code >= 400:
            raise LLModelError(
                f"{self.provider.models_url} -> {r.status_code}",
                status=r.status_code,
                retryable=r.status_code in RETRY_STATUS,
            )
        try:
            data = r.json()
        except ValueError as e:
            raise LLModelError("model router returned non-JSON on /models") from e
        return self._model_items(data)

    def list_models(self) -> list[str]:
        return [str(d.get("id") or "") for d in self.list_model_details() if d.get("id")]

    @staticmethod
    def _model_items(data: Any) -> list[dict]:
        """The /models list as records. Routers return objects (vLLM: id + max_model_len)
        or bare strings (some proxies), and the window is only in the object form."""
        items = data.get("data", data if isinstance(data, list) else [])
        out: list[dict] = []
        for it in items:
            if isinstance(it, dict):
                ident = str(it.get("id") or it.get("model") or it.get("name") or "")
                rec = {**it, "id": ident} if ident else None
                if rec:
                    out.append(rec)
            elif it:
                out.append({"id": str(it)})
        return out

    def preflight(self, *, probe: str = PREFLIGHT_PROMPT) -> PreflightResult:
        """Assert the configured model is actually loaded here, then measure latency.

        A wrong model name is the most common operator mistake and it must be loud, not
        a silently different translation quality.
        """
        ts = time.time()
        if not self.provider.base_url or not self.provider.model:
            return PreflightResult(False, "provider base_url/model not configured", checked_at=ts)
        if not self.provider.api_key():
            return PreflightResult(False, f"no key in env {self.provider.api_key_env}", checked_at=ts)
        try:
            details = self.list_model_details()
        except LLModelError as e:
            return PreflightResult(False, e.reason, checked_at=ts)
        models = tuple(str(d.get("id") or "") for d in details if d.get("id"))
        for d in details:
            if str(d.get("id")) == self.provider.model:
                win = d.get("max_model_len") or d.get("context_length") or d.get("max_context_length")
                if win:
                    # Trust the router's own number over the configured one.
                    self.provider.context_window = int(win)
        wanted = {role: m for role, m in self.provider.models_in_use().items() if m}
        missing = sorted({m for m in wanted.values() if m not in models})
        if missing:
            if len(wanted) == 1:
                return PreflightResult(False, f"model {missing[0]!r} not served here", models, checked_at=ts)
            who = ", ".join(f"{r}={m}" for r, m in sorted(wanted.items()) if m in missing)
            # A role override with a typo in it must not surface as mysteriously worse
            # translation on the first chapter: this is the loud place for it.
            return PreflightResult(
                False,
                f"model {missing[0]!r} not served here (wanted by: {who})",
                models,
                checked_at=ts,
            )
        try:
            c = self.chat([{"role": "user", "content": probe}], max_tokens=256, thinking="off")
            # A probe that has to think is measuring the wrong thing, so it always asks
            # for no thinking; and if the router cannot answer *that*, it is not usable.
        except LLModelError as e:
            return PreflightResult(False, f"probe call failed: {e.reason}", models, checked_at=ts)
        return PreflightResult(True, "ok", models, c.latency_ms, ts, roles=wanted)

    def _post_once(
        self, payload: dict[str, Any], prov: Provider | None = None
    ) -> tuple[str, dict, str, int, str]:
        """One POST, translated into (content, usage, finish_reason, reasoning_tokens, model).

        Returns even when the content is empty: deciding what an empty answer *means*
        belongs in chat(), which knows what budget it asked for.
        """
        prov = prov or self.provider
        r = self._client.post(prov.completions_url, json=payload, headers=self._headers(prov))
        if r.status_code in RETRY_STATUS:
            raise LLModelError(f"router {r.status_code}", status=r.status_code, retryable=True)
        if r.status_code >= 400:
            raise LLModelError(f"router {r.status_code}: {r.text[:200]}", status=r.status_code)
        try:
            data = r.json()
            choice = (data.get("choices") or [{}])[0]
            msg = choice.get("message") or {}
            usage = data.get("usage") or {}
            details = usage.get("completion_tokens_details") or {}
            return (
                str(msg.get("content") or choice.get("text") or ""),
                usage,
                str(choice.get("finish_reason") or ""),
                int(details.get("reasoning_tokens") or 0),
                str(data.get("model") or prov.model),
            )
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise LLModelError(f"unparseable router response: {e}") from e

    def _post(
        self, payload: dict[str, Any], prov: Provider | None = None
    ) -> tuple[str, dict, str, int, str, int]:
        """POST with the transport retries: 429/5xx and connection errors only, with
        backoff. A reasoning-budget problem is not a transport problem and never
        re-enters this loop."""
        prov = prov or self.provider
        last: LLModelError | None = None
        for attempt in range(prov.retries + 1):
            t0 = time.monotonic()
            try:
                text, usage, finish, reasoning, model = self._post_once(payload, prov)
                return (text, usage, finish, reasoning, model, int((time.monotonic() - t0) * 1000))
            except LLModelError as e:
                last = e if e.retryable else e
                if not e.retryable:
                    raise
            except httpx.HTTPError as e:
                last = LLModelError(f"request failed: {type(e).__name__}", retryable=True)
            if attempt < prov.retries:
                time.sleep(min(2**attempt, 8))
        assert last is not None
        raise last

    def chat(
        self,
        messages: list[dict],
        *,
        max_tokens: int | None = None,
        temperature: float = 0.0,
        stop: list[str] | None = None,
        thinking: str | None = None,
        role: str | None = None,
    ) -> Completion:
        """One completion. `thinking="off"` is for latency probes only.

        Reasoning models are the normal case here, not the exotic one: when the thinking
        eats the whole output budget the router answers 200 with empty content, and that
        is handled here rather than in every caller — cap the thinking, then widen the
        budget once, then fail with something an operator can act on.
        """
        prompt_chars = sum(len(str(m.get("content", ""))) for m in messages)
        # The role decides which model answers. Everything below uses that provider, so a
        # role override cannot end up with the base provider's budget, retries or thinking.
        prov = self.provider.for_role(role)
        budget = max_tokens or prov.max_output_tokens or self.output_budget(prompt_chars, prov)
        thinking_off = prov.asks_for_no_thinking() or thinking == "off"
        rescued = ""
        while True:
            payload: dict[str, Any] = dict(
                {"model": prov.model, "messages": messages},
                **prov.body_for(budget, temperature, thinking_off=thinking_off),
            )
            if stop:
                payload["stop"] = stop
            text, usage, finish, reasoning, model, latency = self._post(payload, prov)
            if text.strip() or thinking == "off":
                return Completion(
                    text=text,
                    tokens_in=int(usage.get("prompt_tokens") or 0),
                    tokens_out=int(usage.get("completion_tokens") or 0),
                    model=model,
                    latency_ms=latency,
                    finish_reason=finish,
                    reasoning_tokens=reasoning,
                    note=rescued,
                    budget=budget,
                )
            if finish == "length" and prov.thinking == "auto" and not thinking_off:
                # It wrote its whole answer into its thinking. Ask once without thinking
                # and leave a note: the operator must be able to see which chapters were
                # translated that way, because it is a different model behaviour.
                thinking_off, rescued = (
                    True,
                    (
                        f"translated without reasoning: the model spent all {budget} output "
                        "tokens thinking and returned no text"
                    ),
                )
                continue
            # No "double the budget" retry: the first ask already named the whole window,
            # so a second one would be a bigger lie, not a bigger budget.
            raise LLModelError(
                "model returned no text: reasoning filled the output budget "
                f"({budget} tokens, finish={finish or 'unknown'}). Set the provider's "
                'thinking to "off" (or "auto") in Settings — this router will spend any '
                "budget you give it thinking instead of translating, which is a fact about "
                "the endpoint, not about this chapter",
                retryable=False,
            )
