"""Model transport against the mock router: preflight gate, key handling, retries."""

from __future__ import annotations

import pytest

from app.llm import LLM, LLModelError, Provider
from test.mocks.llm_server import MOCK_KEY


@pytest.fixture
def provider(router) -> Provider:
    return Provider.from_settings(
        {
            "base_url": router.base_url,
            "model": "radiance",
            "api_key_env": "ARMARIUM_LLM_API_KEY",
            "retries": 0,
        }
    )


def test_preflight_green(router, provider, monkeypatch):
    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", MOCK_KEY)
    res = LLM(provider).preflight()
    assert res.ok and res.reason == "ok"
    assert "radiance" in res.models
    assert res.latency_ms is not None and res.latency_ms >= 0


def test_preflight_fails_loudly_when_the_model_is_not_loaded(router, provider, monkeypatch):
    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", MOCK_KEY)
    router.faults(models=["some-other-model"])
    res = LLM(provider).preflight()
    assert res.ok is False and "not served here" in res.reason
    assert res.models == ("some-other-model",)


def test_preflight_fails_without_a_key(router, provider, monkeypatch):
    monkeypatch.delenv("ARMARIUM_LLM_API_KEY", raising=False)
    res = LLM(provider).preflight()
    assert res.ok is False and "no key in env" in res.reason


def test_preflight_reports_an_unreachable_endpoint(monkeypatch):
    provider = Provider.from_settings(
        {
            "base_url": "http://127.0.0.1:1/v1",
            "model": "m",
            "api_key_env": "ARMARIUM_LLM_API_KEY",
            "retries": 0,
        }
    )
    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", "x")
    res = LLM(provider).preflight()
    assert res.ok is False and "cannot reach" in res.reason
    assert res.checked_at > 0


def test_wrong_key_is_a_401_not_a_fallback(router, provider, monkeypatch):
    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", "wrong-key")
    with pytest.raises(LLModelError) as exc:
        LLM(provider).chat([{"role": "user", "content": "hi"}])
    assert exc.value.status == 401


def test_extra_headers_are_sent(router, provider, monkeypatch):
    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", MOCK_KEY)
    provider.extra_headers = {"x-seat": "tp4"}
    LLM(provider).chat([{"role": "user", "content": "hi"}])
    rec = router.requests()[-1]
    assert rec["headers"].get("x-seat") == "tp4"
    assert rec["auth"] == f"Bearer {MOCK_KEY}"
    assert rec["model"] == "radiance"


def test_usage_is_reported_never_enforced(router, provider, monkeypatch):
    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", MOCK_KEY)
    got = LLM(provider).chat([{"role": "user", "content": "hello hello hello"}])
    assert got.tokens_in > 0 and got.tokens_out > 0
    assert got.model == "radiance" and got.finish_reason == "stop"


def test_retryable_status_is_retried_then_raises(router, provider, monkeypatch):
    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", MOCK_KEY)
    router.faults(status={"radiance": 503})
    with pytest.raises(LLModelError) as exc:
        LLM(provider).chat(
            [
                {"role": "system", "content": "Translator — task contract (zh -> en)"},
                {"role": "user", "content": "x"},
            ]
        )
    assert exc.value.retryable is True
    assert len(router.requests("radiance")) == provider.retries + 1, "retries happened"


def test_client_error_is_not_retried(router, provider, monkeypatch):
    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", MOCK_KEY)
    router.faults(status={"radiance": 400})
    with pytest.raises(LLModelError):
        LLM(provider).chat([{"role": "system", "content": "Translator — task contract"}, {"role": "user", "content": "x"}])
    assert len(router.requests("radiance")) == 1


def test_a_non_json_body_is_a_transport_error(router, provider, monkeypatch):
    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", MOCK_KEY)
    router.faults(status={"radiance": 502})
    with pytest.raises(LLModelError):
        LLM(provider).chat([{"role": "system", "content": "Reviewer — task contract"}, {"role": "user", "content": "x"}])


def test_settings_roundtrip_keeps_the_key_out_of_the_database(db, router):
    """The DB stores the env var *name*, never the secret."""
    db.set_setting("provider", {"base_url": router.base_url, "model": "radiance", "api_key_env": "ARMARIUM_LLM_API_KEY"})
    raw = db.conn.execute("select value_json from settings where key = 'provider'").fetchone()["value_json"]
    assert MOCK_KEY not in raw and "ARMARIUM_LLM_API_KEY" in raw
    assert Provider.from_settings(db.setting("provider")).api_key_env == "ARMARIUM_LLM_API_KEY"


# --- what the request looks like ------------------------------------------------


def _prov(router, **kw) -> Provider:
    return Provider.from_settings(
        dict(
            {
                "base_url": router.base_url,
                "model": "radiance",
                "api_key_env": "ARMARIUM_LLM_API_KEY",
                "retries": 0,
            },
            **kw,
        )
    )


TR_PROMPT = [
    {"role": "system", "content": "Translate the Chinese into English. Keep paragraph structure."},
    {
        "role": "user",
        "content": "\u3000\u4ed6\u8d70\u4e86\u3002\u3000\u5979\u8ffd\u51fa\u53bb\uff0c\u4f46\u95e8\u5df2\u7ecf\u5173\u4e0a\u3002" * 20,
    },
]


@pytest.fixture
def keyed(monkeypatch):
    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", MOCK_KEY)


def test_no_thinking_parameter_is_ever_sent(router, keyed):
    """Each model's chat template names its own reasoning levels, so a level named here is a 400
    on somebody's model. The endpoint's default is the only answer this app wants."""
    LLM(_prov(router)).chat(TR_PROMPT, max_tokens=100)
    body = router.requests("radiance")[0]["body"]
    assert "chat_template_kwargs" not in body
    assert "reasoning_effort" not in body
    assert set(body) == {"model", "messages", "max_tokens", "temperature"}, body


def test_the_request_asks_for_everything_the_window_leaves_free(router, keyed):
    prov = _prov(router)
    llm = LLM(prov)
    llm.chat(TR_PROMPT)
    asked = router.requests("radiance")[0]["body"]["max_tokens"]
    prompt_chars = sum(len(str(m["content"])) for m in TR_PROMPT)
    assert asked == 250_000 - prompt_chars - 2048, "window minus prompt, no other cap"

    LLM(_prov(router, context_window=32_000)).chat(TR_PROMPT)
    second = router.requests("radiance")[-1]["body"]["max_tokens"]
    assert second == 32_000 - prompt_chars - 2048

    LLM(_prov(router, max_output_tokens=9_000)).chat(TR_PROMPT)
    assert router.requests("radiance")[-1]["body"]["max_tokens"] == 9_000


def test_an_empty_answer_is_reported_as_one(router, keyed):
    """A model that answers with nothing is a refusal the caller sees, not a re-ask."""
    router.script(radiance=[""])
    got = LLM(_prov(router)).chat(TR_PROMPT, max_tokens=100)
    assert got.text == "" and got.finish_reason == "stop"
    assert len(router.requests("radiance")) == 1, "one call, no rescue"


ROLE_KEY = "ARMARIUM_LLM_API_KEY"


def test_a_role_can_use_its_own_model(router, monkeypatch):
    monkeypatch.setenv(ROLE_KEY, MOCK_KEY)
    """Which model answers is a per-role decision — the fast one drafts, the thorough one
    judges — but the prompt, the budget rule and the retries stay shared, so a split cannot
    quietly give one role a smaller window."""
    from app.llm import Provider

    p = Provider.from_settings(
        {
            "base_url": router.base_url,
            "model": "radiance",
            "api_key_env": ROLE_KEY,
            "roles": {
                "translator": {"model": "Qwen4-35B"},
                "reviewer": {"model": "Qwen3.8-27B"},
            },
        }
    )
    llm = LLM(p)

    def msgs() -> list[dict]:
        return [{"role": "system", "content": "Answer briefly."}, {"role": "user", "content": "你好"}]

    llm.chat(msgs(), role="translator", max_tokens=64)
    llm.chat(msgs(), role="reviewer", max_tokens=64)
    llm.chat(msgs(), max_tokens=64)
    asked = [r["model"] for r in router.requests()]
    assert "Qwen4-35B" in asked and "Qwen3.8-27B" in asked, asked
    assert "radiance" in asked, "an unnamed role uses the configured model"
    bodies = {r["model"]: r["body"] for r in router.requests()}
    assert all("chat_template_kwargs" not in b and "reasoning_effort" not in b for b in bodies.values()), bodies


def test_role_overrides_are_filtered_to_roles_and_keys_that_exist(router):
    from app.llm import Provider

    p = Provider.from_settings(
        {
            "base_url": router.base_url,
            "model": "radiance",
            "api_key_env": ROLE_KEY,
            "roles": {
                "translator": {"model": "Qwen4-35B", "concurrency": 99, "temperature": 1.7},
                "reviewr": {"model": "typo"},
                "fixer": {"model": ""},
                "synopsis": {"model": "Qwen4-35B"},
                "librarian": {"model": "cheap-librarian"},
            },
        }
    )
    assert p.roles == {
        "translator": {"model": "Qwen4-35B"},
        "librarian": {"model": "cheap-librarian"},
    }, p.roles
    assert p.for_role("translator").concurrency == p.concurrency, "a role cannot take a knob"
    assert p.for_role("reviewr").model == "radiance", "a misspelled role is not honoured"
    assert p.for_role(None).model == "radiance"
    assert p.models_in_use() == {
        "translator": "Qwen4-35B",
        "reviewer": "radiance",
        "fixer": "radiance",
        "librarian": "cheap-librarian",
        "adapter_drafter": "radiance",
        "adapter_reviewer": "radiance",
    }


def test_preflight_names_the_role_that_asked_for_a_model_that_is_not_there(router, monkeypatch):
    monkeypatch.setenv(ROLE_KEY, MOCK_KEY)
    """A typo in a role model otherwise surfaces as mysteriously worse translation on the
    first chapter. Preflight is where it has to be loud."""
    from app.llm import Provider

    p = Provider.from_settings(
        {
            "base_url": router.base_url,
            "model": "radiance",
            "api_key_env": ROLE_KEY,
            "roles": {"reviewer": {"model": "Qwen9-900B"}},
        }
    )
    res = LLM(p).preflight()
    assert not res.ok and "Qwen9-900B" in res.reason and "reviewer=Qwen9-900B" in res.reason


def test_a_bare_model_name_is_a_valid_role_override():
    from app.llm import Provider

    p = Provider.from_settings({"base_url": "https://x.example/v1", "model": "slow", "roles": {"translator": "Qwen4-35B"}})
    assert p.for_role("translator").model == "Qwen4-35B"
    assert p.models_in_use()["reviewer"] == "slow"


def test_timeout_s_0_means_the_client_never_gives_up():
    import httpx

    from app.llm import Provider

    bounded = LLM(Provider(base_url="https://x.example/v1", model="m", timeout_s=1800))
    open_ended = LLM(Provider(base_url="https://x.example/v1", model="m", timeout_s=0))
    assert bounded._client.timeout.read == 1800
    assert open_ended._client.timeout.read is None, httpx.Timeout
    assert Provider.from_settings({"base_url": "x", "model": "m", "timeout_s": 0}).timeout_s == 0
    open_ended.close(), bounded.close()
