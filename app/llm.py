"""The model router: OpenAI-compatible endpoints, configured in Settings, probed before a run.

One `provider` settings row holds named provider definitions plus a role assignment for each
of the six roles. `Providers` resolves a role to its effective `Provider`; `Provider` itself
is that effective config, and `LLM` talks to one such config at a time. Every provider is
local and shares the one key in `ARMARIUM_LLM_API_KEY` — providers differ only by endpoint
and model (the subdomain selects the GPUs), never by key.
"""

from __future__ import annotations

import contextlib
import os
import re
import time
from dataclasses import dataclass, field, replace
from typing import Any

import httpx

RETRY_STATUS = (429, 500, 502, 503)

PREFLIGHT_PROMPT = "Translate literally, keep meaning: 他走了。"

DEFAULT_CONTEXT_WINDOW = 250_000

#: The one model key, for every provider and every role. Baked into the guest image.
KEY_ENV = "ARMARIUM_LLM_API_KEY"

ROLES = (
    "translator",
    "reviewer",
    "fixer",
    "librarian",
    "adapter_drafter",
    "adapter_reviewer",
)

#: Fields a provider definition carries. Anything else in a definition is ignored on read.
PROVIDER_FIELDS = (
    "base_url",
    "model",
    "timeout_s",
    "extra_headers",
    "run_window",
    "retries",
    "extra_body",
    "max_output_tokens",
    "context_window",
)

#: Fields a role assignment may override on top of its provider definition.
ROLE_OVERRIDE_FIELDS = ("model", "max_output_tokens", "context_window")

_PROVIDER_ID = re.compile(r"^[a-z0-9_-]+$")


def _pos_int(value) -> int | None:
    """Settings hold None/""/0 for "no limit"; anything else has to be a real number."""
    if value in (None, "", 0, "0"):
        return None
    return int(value)


def _is_hm(value) -> bool:
    if not isinstance(value, str):
        return False
    parts = value.split(":")
    if len(parts) != 2:
        return False
    try:
        h, m = int(parts[0]), int(parts[1])
    except ValueError:
        return False
    return 0 <= h <= 23 and 0 <= m <= 59


class LLModelError(RuntimeError):
    def __init__(self, reason: str, *, status: int | None = None, retryable: bool = False) -> None:
        super().__init__(reason)
        self.reason, self.status, self.retryable = reason, status, retryable


def _provider_from_dict(d: dict) -> Provider:
    """One provider definition (raw dict) as a `Provider`, without any role overrides.

    `None` means "not set" for the numeric fields (the write validation accepts it);
    any other unusable value still raises, so bad settings park with the reason named.
    """
    d = d or {}
    timeout_s = float(d.get("timeout_s")) if d.get("timeout_s") is not None else 1800.0
    retries = int(d.get("retries")) if d.get("retries") is not None else 3
    headers = d.get("extra_headers")
    body = d.get("extra_body")
    return Provider(
        base_url=str(d.get("base_url", "")).rstrip("/"),
        model=str(d.get("model", "")),
        timeout_s=timeout_s,
        extra_headers=dict(headers) if isinstance(headers, dict) else {},
        run_window=d.get("run_window"),
        retries=retries,
        extra_body=dict(body) if isinstance(body, dict) else {},
        max_output_tokens=_pos_int(d.get("max_output_tokens")),
        context_window=_pos_int(d.get("context_window")),
    )


def _clean_overrides(over: dict) -> dict:
    """Keep only the role-overridable fields that mean something."""
    keep: dict[str, Any] = {}
    if over.get("model") not in (None, ""):
        keep["model"] = str(over["model"])
    for key in ("max_output_tokens", "context_window"):
        if key in over and over[key] not in (None, "", 0, "0"):
            try:
                pos = _pos_int(over[key])
            except TypeError, ValueError:
                pos = None
            if pos is not None:
                keep[key] = pos
    return keep


def normalize_provider_settings(raw) -> dict:
    """The new shape for any stored `provider` row: named definitions plus role assignments.

    Accepts the current shape and the legacy one (top-level transport fields, role overrides
    of `model`/`base_url`/`max_output_tokens`). Legacy roles whose `base_url` differed from
    the global one become derived providers, one per distinct base URL. Global fields
    (`agent_*`, `shape_retries`, `adapter_*`, anything else) are carried through untouched.
    A row that is not a dict, or already has `providers`, is returned as-is (the latter
    shape is read as stored; validation of writes is `provider_settings_rejected`).
    """
    if not isinstance(raw, dict) or "providers" in raw:
        return raw if isinstance(raw, dict) else {}
    transport = {k: raw[k] for k in PROVIDER_FIELDS if k in raw}
    # A legacy top-level `api_key_env` is dropped, not carried: there is one key now.
    globals_ = {k: v for k, v in raw.items() if k not in PROVIDER_FIELDS and k not in ("roles", "api_key_env")}
    providers: dict[str, dict] = {"default": transport}
    roles: dict[str, dict] = {}
    derived: dict[str, str] = {}  # base_url -> provider id
    for role in ROLES:
        over = (raw.get("roles") or {}).get(role)
        if over is None:
            continue
        if isinstance(over, str):
            over = {"model": over}
        if not isinstance(over, dict):
            continue
        assignment: dict[str, Any] = {"provider": "default"}
        base_url = str(over.get("base_url") or "").rstrip("/")
        if base_url and base_url != str(transport.get("base_url") or "").rstrip("/"):
            pid = derived.get(base_url)
            if pid is None:
                pid = role
                derived[base_url] = pid
                providers[pid] = {**transport, "base_url": base_url}
            assignment["provider"] = pid
        assignment.update(_clean_overrides(over))
        # A derived provider is itself an override: a role whose only difference is its
        # base URL must still be assigned to it, or it silently reverts to the global one.
        if assignment["provider"] != "default" or len(assignment) > 1:
            roles[role] = assignment
    out: dict[str, Any] = {"providers": providers, "roles": roles}
    out.update(globals_)
    return out


def provider_settings_rejected(raw) -> list[str]:
    """Why a `PUT /api/settings` provider row would not be used, or [] when it would be.

    Strict on references and types, permissive on unknown extra keys inside provider
    definitions (forward-compatible extras stay ignored, as before).
    """
    if not isinstance(raw, dict):
        return ["provider must be a JSON object"]
    bad: list[str] = []
    providers = raw.get("providers")
    if not isinstance(providers, dict) or not providers:
        return ["provider.providers must name at least one provider"]
    for pid, d in providers.items():
        if not isinstance(pid, str) or not _PROVIDER_ID.match(pid):
            bad.append(f"provider id {pid!r} is not a lowercase id")
            continue
        if not isinstance(d, dict):
            bad.append(f"provider {pid!r} must be an object")
            continue
        base = d.get("base_url")
        if not isinstance(base, str) or not base.strip():
            bad.append(f"provider {pid!r} has no base_url")
        elif not base.strip().startswith(("http://", "https://")):
            bad.append(f"provider {pid!r} base_url {base!r} is not http(s)")
        if (
            "timeout_s" in d
            and d["timeout_s"] is not None
            and (isinstance(d["timeout_s"], bool) or not isinstance(d["timeout_s"], (int, float)) or d["timeout_s"] < 0)
        ):
            bad.append(f"provider {pid!r} timeout_s must be a non-negative number")
        if (
            "retries" in d
            and d["retries"] is not None
            and (isinstance(d["retries"], bool) or not isinstance(d["retries"], int) or d["retries"] < 0)
        ):
            bad.append(f"provider {pid!r} retries must be a non-negative integer")
        for key in ("max_output_tokens", "context_window"):
            if key in d and d[key] not in (None, "", 0, "0") and (isinstance(d[key], bool) or not isinstance(d[key], int) or d[key] <= 0):
                bad.append(f"provider {pid!r} {key} must be a positive integer")
        for key in ("extra_headers", "extra_body"):
            if key in d and d[key] is not None and not isinstance(d[key], dict):
                bad.append(f"provider {pid!r} {key} must be an object")
        window = d.get("run_window")
        if window is not None:
            if not isinstance(window, dict):
                bad.append(f"provider {pid!r} run_window must be an object")
            else:
                start, end = window.get("start"), window.get("end")
                if (not start and not end) or (start and end and _is_hm(start) and _is_hm(end)):
                    pass
                else:
                    bad.append(f"provider {pid!r} run_window needs both bounds as HH:MM, or neither")
    roles = raw.get("roles")
    if roles is not None:
        if not isinstance(roles, dict):
            bad.append("provider.roles must be an object")
        else:
            for role, entry in roles.items():
                if role not in ROLES:
                    bad.append(f"role {role!r} does not exist")
                    continue
                if isinstance(entry, str):
                    continue
                if not isinstance(entry, dict):
                    bad.append(f"role {role!r} must be an object")
                    continue
                extra = sorted(set(entry) - {"provider", *ROLE_OVERRIDE_FIELDS})
                if extra:
                    bad.append(f"role {role!r} has unknown keys: {', '.join(extra)}")
                if "provider" in entry and (not isinstance(entry["provider"], str) or entry["provider"] not in providers):
                    bad.append(f"role {role!r} is assigned to unknown provider {entry['provider']!r}")
                for key in ("max_output_tokens", "context_window"):
                    if (
                        key in entry
                        and entry[key] not in (None, "", 0, "0")
                        and (isinstance(entry[key], bool) or not isinstance(entry[key], int) or entry[key] <= 0)
                    ):
                        bad.append(f"role {role!r} {key} must be a positive integer")
    for key, want in (("agent_concurrency", "integer >= 1"), ("agent_redispatch", "integer >= 0")):
        if (
            key in raw
            and raw[key] is not None
            and (
                isinstance(raw[key], bool)
                or not isinstance(raw[key], int)
                or (key == "agent_concurrency" and raw[key] < 1)
                or (key == "agent_redispatch" and raw[key] < 0)
            )
        ):
            bad.append(f"{key} must be {want}")
    return bad


@dataclass
class Provider:
    base_url: str
    model: str
    timeout_s: float = 1800.0
    extra_headers: dict[str, str] = field(default_factory=dict)
    run_window: dict | None = None
    retries: int = 3
    extra_body: dict[str, Any] = field(default_factory=dict)
    max_output_tokens: int | None = None
    context_window: int | None = None
    # Effective per-role overrides, derived by `from_settings` from the registry shape.
    # `for_role` reads these; new code resolves through `Providers` instead.
    roles: dict[str, dict] = field(default_factory=dict)

    @classmethod
    def from_settings(cls, settings: dict) -> Provider:
        """The default provider, with per-role effective overrides attached."""
        return Providers.from_settings(settings).base_provider()

    def for_role(self, role: str | None) -> Provider:
        """The provider as one role sees it — itself when that role has no override."""
        over = self.roles.get(role or "") or {}
        if not over:
            return self
        return replace(self, roles={}, **{k: v for k, v in over.items() if k in PROVIDER_FIELDS})

    def models_in_use(self) -> dict[str, str]:
        """Every model this provider will actually call, by role."""
        return {role: self.for_role(role).model for role in ROLES}

    def body_for(self, max_tokens: int, temperature: float) -> dict[str, Any]:
        body: dict[str, Any] = {"max_tokens": max_tokens, "temperature": temperature}
        body.update(self.extra_body)
        return body

    def api_key(self) -> str:
        return os.environ.get(KEY_ENV, "")

    @property
    def models_url(self) -> str:
        return f"{self.base_url}/models"

    @property
    def completions_url(self) -> str:
        return f"{self.base_url}/chat/completions"


def _unconfigured() -> Provider:
    return Provider(base_url="", model="")


class Providers:
    """The named provider definitions and role assignments of one `provider` settings row."""

    def __init__(self, defs: dict[str, Provider], assignments: dict[str, dict]) -> None:
        self._defs = defs
        self._assignments = assignments
        self._base: Provider | None = None

    @classmethod
    def from_settings(cls, settings) -> Providers:
        norm = normalize_provider_settings(settings)
        defs: dict[str, Provider] = {}
        for pid, d in (norm.get("providers") or {}).items():
            if isinstance(pid, str) and isinstance(d, dict):
                defs[pid] = _provider_from_dict(d)
        assignments: dict[str, dict] = {}
        fallback = "default" if "default" in defs else next(iter(defs), "default")
        for role, entry in (norm.get("roles") or {}).items():
            if role not in ROLES:
                continue
            if isinstance(entry, str):
                # A bare model name is a legacy shorthand for "the default provider's
                # endpoint, this model" — implicit, so it inherits the fallback.
                assignments[role] = {"provider": fallback, "model": entry}
            elif isinstance(entry, dict):
                assignment = dict(entry)
                assignment.setdefault("provider", fallback)
                cleaned = {"provider": assignment["provider"]}
                cleaned.update(_clean_overrides(assignment))
                assignments[role] = cleaned
        return cls(defs, assignments)

    def definitions(self) -> dict[str, Provider]:
        return dict(self._defs)

    def default(self) -> Provider:
        """The provider named `default`, or the first definition, or an unconfigured one."""
        if "default" in self._defs:
            return self._defs["default"]
        if self._defs:
            return next(iter(self._defs.values()))
        return _unconfigured()

    def base_provider(self) -> Provider:
        """The default provider with effective per-role overrides attached (compat view)."""
        if self._base is None:
            base = self.default()
            roles: dict[str, dict] = {}
            for role in ROLES:
                if role not in self._assignments:
                    continue
                # A dangling assignment resolves to empty and must read as
                # unconfigured, not as a full override set.
                if self._assignments[role].get("provider") not in self._defs:
                    roles[role] = {"base_url": "", "model": ""}
                    continue
                resolved = self.resolve(role)
                # Every differing field is an override, including "empty" ones:
                # a provider with no window/cap must not inherit the base's.
                over = {k: getattr(resolved, k) for k in PROVIDER_FIELDS if getattr(resolved, k) != getattr(base, k)}
                if over:
                    roles[role] = over
            self._base = replace(base, roles=roles)
        return self._base

    def _default_id(self) -> str | None:
        """The id `resolve` inherits: the provider named `default`, or the first definition."""
        if "default" in self._defs:
            return "default"
        return next(iter(self._defs), None)

    def provider_id_for(self, role: str) -> str | None:
        """The definition a role resolves through, or None when it resolves to nothing."""
        assignment = self._assignments.get(role) if role in ROLES else None
        if assignment is not None:
            pid = assignment.get("provider")
            return pid if isinstance(pid, str) and pid in self._defs else None
        return self._default_id()

    def resolve(self, role: str | None) -> Provider:
        """The effective provider for `role`. Unconfigured when its assignment dangles;
        an unassigned role inherits the `default` provider, or the first definition."""
        if role not in ROLES:
            return self.default()
        assignment = self._assignments.get(role)
        if assignment is None:
            return self.default()
        pid = assignment.get("provider")
        definition = self._defs.get(pid) if isinstance(pid, str) else None
        if definition is None:
            return _unconfigured()
        return replace(
            definition,
            model=str(assignment.get("model") or definition.model),
            max_output_tokens=assignment.get("max_output_tokens", definition.max_output_tokens),
            context_window=assignment.get("context_window", definition.context_window),
        )

    def preflight(self, *, probe: str = PREFLIGHT_PROMPT) -> PreflightResult:
        groups: dict[str, list[tuple[str, Provider]]] = {}
        for role in ROLES:
            resolved = self.resolve(role)
            groups.setdefault(resolved.base_url, []).append((role, resolved))

        def keys_for(members: list[tuple[str, Provider]]) -> list[str]:
            keys: list[str] = []
            for role, _ in members:
                pid = self.provider_id_for(role)
                if pid and pid not in keys:
                    keys.append(pid)
            return keys or [members[0][1].base_url]

        return _run_preflight(groups, probe, keys_for=keys_for)


def _run_preflight(groups: dict[str, list[tuple[str, Provider]]], probe: str, *, keys_for) -> PreflightResult:
    """Probe each endpoint once, then check every role's model against its own endpoint.

    Every group is probed even when an earlier one fails: the per-provider report is
    only useful if a healthy endpoint is not hidden behind a broken one.
    """
    ts = time.time()
    per_provider: dict[str, dict[str, Any]] = {}
    all_models: list[str] = []
    latencies: list[int] = []
    default_latency: int | None = None
    first_reason: str | None = None

    def record(keys: list[str], result: dict[str, Any]) -> None:
        for key in keys:
            per_provider[key] = dict(result)

    def fail(reason: str) -> None:
        nonlocal first_reason
        if first_reason is None:
            first_reason = reason

    for base_url, members in groups.items():
        unconfigured = [(role, p) for role, p in members if not p.base_url or not p.model]
        configured = [(role, p) for role, p in members if p.base_url and p.model]
        if unconfigured:
            fail(f"role {unconfigured[0][0]} has no configured provider")
            # A key the configured members will also report under is left to
            # their probe; only ids no probe covers get the failure record.
            good_keys = keys_for(configured) if configured else []
            bad_keys = [k for k in keys_for(unconfigured) if k not in good_keys]
            if bad_keys and bad_keys != [""]:
                record(
                    bad_keys,
                    {"ok": False, "reason": f"role {unconfigured[0][0]} has no configured provider", "models": [], "latency_ms": None},
                )
        if not configured:
            continue
        first = configured[0][1]
        keys = keys_for(configured) or [base_url]
        if not first.api_key():
            reason = f"no key in env {KEY_ENV}"
            record(keys, {"ok": False, "reason": reason, "models": [], "latency_ms": None})
            fail(reason)
            continue
        client = LLM(first)
        try:
            try:
                details = client.list_model_details()
            except LLModelError as e:
                record(keys, {"ok": False, "reason": e.reason, "models": [], "latency_ms": None})
                fail(e.reason)
                continue
            models = tuple(str(d.get("id") or "") for d in details if d.get("id"))
            for d in details:
                if str(d.get("id")) == first.model:
                    win = d.get("max_model_len") or d.get("context_length") or d.get("max_context_length")
                    if win:
                        with contextlib.suppress(TypeError, ValueError):
                            first.context_window = int(win)
            for m in models:
                if m not in all_models:
                    all_models.append(m)
            missing = sorted({p.model for _, p in configured if p.model not in models})
            if missing:
                who = ", ".join(f"{r}={p.model}" for r, p in sorted(configured) if p.model in missing)
                reason = (
                    f"model {missing[0]!r} not served here (wanted by: {who})"
                    if len(configured) > 1 or len({p.model for _, p in configured}) > 1
                    else f"model {missing[0]!r} not served here"
                )
                record(keys, {"ok": False, "reason": reason, "models": list(models), "latency_ms": None})
                fail(reason)
                continue
            try:
                c = client.chat([{"role": "user", "content": probe}], max_tokens=256)
            except LLModelError as e:
                reason = f"probe call failed: {e.reason}"
                record(keys, {"ok": False, "reason": reason, "models": list(models), "latency_ms": None})
                fail(reason)
                continue
            record(keys, {"ok": True, "reason": "ok", "models": list(models), "latency_ms": c.latency_ms})
            latencies.append(c.latency_ms)
            if "default" in keys:
                default_latency = c.latency_ms
        finally:
            client.close()
    return _finish_preflight(
        first_reason is None, first_reason or "ok", all_models, latencies, default_latency, ts, per_provider, [], groups
    )


def _finish_preflight(ok, reason, all_models, latencies, default_latency, ts, per_provider, _members, groups) -> PreflightResult:
    roles = {role: p.model for members in groups.values() for role, p in members if p.model}
    return PreflightResult(
        ok,
        reason,
        tuple(all_models),
        default_latency if default_latency is not None else (max(latencies) if latencies else None),
        ts,
        roles=roles,
        providers=per_provider,
    )


@dataclass
class Completion:
    text: str
    tokens_in: int
    tokens_out: int
    model: str
    latency_ms: int
    finish_reason: str = ""


@dataclass
class PreflightResult:
    ok: bool
    reason: str
    models: tuple[str, ...] = ()
    latency_ms: int | None = None
    checked_at: float = 0.0
    roles: dict[str, str] = field(default_factory=dict)
    providers: dict[str, dict[str, Any]] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "reason": self.reason,
            "models": list(self.models),
            "roles": self.roles,
            "providers": self.providers,
            "latency_ms": self.latency_ms,
            "checked_at": self.checked_at or time.time(),
        }


class LLM:
    def __init__(self, provider: Provider, client: httpx.Client | None = None) -> None:
        self.provider = provider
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
        """Ask for everything the window leaves free."""
        prov = prov or self.provider
        if prov.max_output_tokens:
            return prov.max_output_tokens
        window = prov.context_window or DEFAULT_CONTEXT_WINDOW
        prompt_estimate = prompt_chars + 2048
        return max(1024, window - prompt_estimate)

    def list_model_details(self) -> list[dict]:
        try:
            r = self._client.get(self.provider.models_url, headers=self._headers())
        except httpx.HTTPError as e:
            raise LLModelError(f"cannot reach {self.provider.models_url}: {type(e).__name__}", retryable=True) from e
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

    @staticmethod
    def _model_items(data: Any) -> list[dict]:
        if not isinstance(data, (dict, list)):
            return []
        items = data.get("data", data) if isinstance(data, dict) else data
        if not isinstance(items, (list, tuple)):
            return []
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

        Groups roles by the endpoint each resolves to, so a role with its own
        `base_url` is asked there, not at the default router.
        """
        groups: dict[str, list[tuple[str, Provider]]] = {}
        for role in ROLES:
            resolved = self.provider.for_role(role)
            groups.setdefault(resolved.base_url, []).append((role, resolved))
        return _run_preflight(
            groups,
            probe,
            keys_for=lambda members: ["default"] if len(groups) == 1 else [members[0][1].base_url],
        )

    def _post_once(self, payload: dict[str, Any], prov: Provider | None = None) -> tuple[str, dict, str, str]:
        """One POST, translated into (content, usage, finish_reason, model)."""
        prov = prov or self.provider
        r = self._client.post(prov.completions_url, json=payload, headers=self._headers(prov))
        if r.status_code in RETRY_STATUS:
            raise LLModelError(f"router {r.status_code}", status=r.status_code, retryable=True)
        if r.status_code >= 400:
            raise LLModelError(f"router {r.status_code}: {r.text}", status=r.status_code)
        try:
            data = r.json()
            choice = (data.get("choices") or [{}])[0]
            msg = choice.get("message") or {}
            usage = data.get("usage") or {}
            return (
                str(msg.get("content") or choice.get("text") or ""),
                usage,
                str(choice.get("finish_reason") or ""),
                str(data.get("model") or prov.model),
            )
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise LLModelError(f"unparseable router response: {e}") from e

    def _post(self, payload: dict[str, Any], prov: Provider | None = None) -> tuple[str, dict, str, str, int]:
        prov = prov or self.provider
        last: LLModelError | None = None
        for attempt in range(prov.retries + 1):
            t0 = time.monotonic()
            try:
                text, usage, finish, model = self._post_once(payload, prov)
                return (text, usage, finish, model, int((time.monotonic() - t0) * 1000))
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
        role: str | None = None,
    ) -> Completion:
        """One completion. No thinking knob is sent: the endpoint's own default answers."""
        prompt_chars = sum(len(str(m.get("content", ""))) for m in messages)
        prov = self.provider.for_role(role)
        budget = max_tokens or prov.max_output_tokens or self.output_budget(prompt_chars, prov)
        payload: dict[str, Any] = dict(
            {"model": prov.model, "messages": messages},
            **prov.body_for(budget, temperature),
        )
        if stop:
            payload["stop"] = stop
        text, usage, finish, model, latency = self._post(payload, prov)
        return Completion(
            text=text,
            tokens_in=int(usage.get("prompt_tokens") or 0),
            tokens_out=int(usage.get("completion_tokens") or 0),
            model=model,
            latency_ms=latency,
            finish_reason=finish,
        )
