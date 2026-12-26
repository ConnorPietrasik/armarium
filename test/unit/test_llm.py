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


def test_settings_roundtrip_keeps_the_key_out_of_the_database(db, router, monkeypatch):
    """The DB stores the provider, never the secret; the one key comes from the env."""
    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", MOCK_KEY)
    db.set_setting("provider", {"base_url": router.base_url, "model": "radiance"})
    raw = db.conn.execute("select value_json from settings where key = 'provider'").fetchone()["value_json"]
    assert MOCK_KEY not in raw
    assert Provider.from_settings(db.setting("provider")).api_key() == MOCK_KEY


# --- what the request looks like ------------------------------------------------


def _prov(router, **kw) -> Provider:
    return Provider.from_settings(
        dict(
            {
                "base_url": router.base_url,
                "model": "radiance",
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


# --- named providers per role ------------------------------------------------


def _new_shape(router, *, fast=None):
    return {
        "providers": {
            "default": {"base_url": router.base_url, "model": "radiance", "retries": 0},
            **({"fast": fast} if fast else {}),
        },
        "roles": {},
        "agent_concurrency": 2,
    }


def test_registry_resolves_a_role_to_its_provider_with_overrides(router, monkeypatch):
    from app.llm import Providers

    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", MOCK_KEY)
    reg = Providers.from_settings(_new_shape(router, fast={"base_url": "https://fast.example/v1", "model": "fast-model", "retries": 1}))
    reg._assignments["fixer"] = {"provider": "fast", "max_output_tokens": 9000}
    resolved = reg.resolve("fixer")
    assert (resolved.base_url, resolved.model) == ("https://fast.example/v1", "fast-model")
    assert resolved.api_key() == MOCK_KEY, "every provider uses the one key"
    assert resolved.max_output_tokens == 9000 and resolved.retries == 1
    assert reg.resolve("reviewer").model == "radiance", "an unassigned role inherits default"
    assert reg.provider_id_for("fixer") == "fast" and reg.provider_id_for("reviewer") == "default"


def test_registry_dangling_assignment_is_unconfigured_not_default(router):
    from app.llm import Providers

    reg = Providers.from_settings(
        {"providers": {"default": {"base_url": router.base_url, "model": "radiance"}}, "roles": {"fixer": {"provider": "gone"}}}
    )
    assert reg.resolve("fixer").base_url == "" and reg.resolve("fixer").model == ""
    assert reg.provider_id_for("fixer") is None


def test_legacy_role_with_its_own_base_url_becomes_a_derived_provider(router):
    from app.llm import Providers, normalize_provider_settings

    norm = normalize_provider_settings(
        {
            "base_url": router.base_url,
            "model": "radiance",
            "roles": {"translator": {"model": "t-model", "base_url": "https://other.example/v1"}},
        }
    )
    assert norm["providers"]["translator"]["base_url"] == "https://other.example/v1"
    assert norm["roles"]["translator"] == {"provider": "translator", "model": "t-model"}
    reg = Providers.from_settings(norm)
    assert reg.resolve("translator").model == "t-model"
    assert reg.resolve("reviewer").base_url == router.base_url


def test_preflight_checks_each_role_at_its_own_endpoint(router, monkeypatch):
    from app.llm import Providers
    from test.mocks.llm_server import MockRouter

    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", MOCK_KEY)
    with MockRouter(model="fast-model") as other:
        reg = Providers.from_settings(
            {
                "providers": {
                    "default": {"base_url": router.base_url, "model": "radiance", "retries": 0},
                    "fast": {"base_url": other.base_url, "model": "fast-model", "retries": 0},
                },
                "roles": {"fixer": {"provider": "fast"}},
            }
        )
        res = reg.preflight()
        assert res.ok, res.reason
        assert res.providers["fast"]["ok"] and res.providers["default"]["ok"]
        assert res.roles["fixer"] == "fast-model"
        other.faults(models=["some-other-model"])
        assert not reg.preflight().ok, "a missing model at the fast endpoint must fail the whole preflight"


def test_preflight_reports_the_one_missing_key(router, monkeypatch):
    from app.llm import Providers

    monkeypatch.delenv("ARMARIUM_LLM_API_KEY", raising=False)
    reg = Providers.from_settings(
        {
            "providers": {
                "default": {"base_url": router.base_url, "model": "radiance", "retries": 0},
                "fast": {"base_url": router.base_url, "model": "radiance", "retries": 0},
            },
            "roles": {"fixer": {"provider": "fast"}},
        }
    )
    res = reg.preflight()
    assert not res.ok and "ARMARIUM_LLM_API_KEY" in res.reason


def test_provider_settings_rejected_catches_bad_references_and_types(router):
    from app.llm import provider_settings_rejected

    good = _new_shape(router)
    assert provider_settings_rejected(good) == []
    assert provider_settings_rejected({"providers": {}}) != []
    assert provider_settings_rejected({"providers": {"Bad Id": {"base_url": "https://x/v1"}}}) != []
    assert provider_settings_rejected({"providers": {"default": {"base_url": "ftp://x"}}}) != []
    assert provider_settings_rejected({"providers": {"default": {"base_url": "https://x/v1", "retries": -1}}}) != []
    assert provider_settings_rejected({**good, "roles": {"fixer": {"provider": "gone"}}}) != []
    assert provider_settings_rejected({**good, "roles": {"typo": {"provider": "default"}}}) != []
    assert provider_settings_rejected({**good, "roles": {"fixer": {"provider": "default", "base_url": "https://x/v1"}}}) != []


def test_for_role_keeps_a_provider_with_empty_fields_empty(router):
    """A provider with no window/caps must not inherit the base provider's."""
    from app.llm import Provider as P

    p = P.from_settings(
        {
            "providers": {
                "default": {
                    "base_url": "https://a.example/v1",
                    "model": "m1",
                    "timeout_s": 111,
                    "retries": 1,
                    "extra_headers": {"X": "a"},
                    "run_window": {"start": "08:00", "end": "22:00"},
                    "max_output_tokens": 100,
                    "context_window": 1000,
                },
                "fast": {
                    "base_url": "https://b.example/v1",
                    "model": "m2",
                    "timeout_s": 0,
                    "retries": 0,
                    "extra_headers": {},
                    "run_window": None,
                    "max_output_tokens": None,
                    "context_window": None,
                },
            },
            "roles": {"fixer": {"provider": "fast"}},
        }
    )
    got = p.for_role("fixer")
    assert (got.base_url, got.model, got.timeout_s, got.retries) == ("https://b.example/v1", "m2", 0.0, 0), got
    assert got.run_window is None and got.max_output_tokens is None and got.context_window is None and got.extra_headers == {}, got


def test_a_sole_provider_without_the_default_name_is_inherited(router):
    from app.llm import Provider as P
    from app.llm import Providers

    settings = {"providers": {"only": {"base_url": router.base_url, "model": "radiance"}}, "roles": {}}
    reg = Providers.from_settings(settings)
    assert reg.resolve("translator").base_url == router.base_url
    assert reg.provider_id_for("translator") == "only"
    assert P.from_settings(settings).for_role("translator").model == "radiance"


def test_legacy_role_with_only_a_different_base_url_is_migrated(router):
    from app.llm import Providers, normalize_provider_settings

    norm = normalize_provider_settings(
        {"base_url": router.base_url, "model": "radiance", "roles": {"reviewer": {"base_url": "https://other.example/v1"}}}
    )
    assert norm["roles"]["reviewer"] == {"provider": "reviewer"}, norm
    assert Providers.from_settings(norm).resolve("reviewer").base_url == "https://other.example/v1"


def test_null_timeout_and_retries_are_accepted_and_read_as_defaults():
    from app.llm import Providers, provider_settings_rejected

    settings = {"providers": {"default": {"base_url": "https://x/v1", "model": "m", "timeout_s": None, "retries": None}}}
    assert provider_settings_rejected(settings) == []
    definition = Providers.from_settings(settings).definitions()["default"]
    assert definition.timeout_s == 1800.0 and definition.retries == 3


def test_preflight_probes_every_endpoint_when_the_first_fails(router, monkeypatch):
    from app.llm import Providers
    from test.mocks.llm_server import MockRouter

    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", MOCK_KEY)
    router.faults(models=["some-other-model"])
    with MockRouter(model="fast-model") as other:
        reg = Providers.from_settings(
            {
                "providers": {
                    "default": {"base_url": router.base_url, "model": "radiance", "retries": 0},
                    "fast": {"base_url": other.base_url, "model": "fast-model", "retries": 0},
                },
                "roles": {"fixer": {"provider": "fast"}},
            }
        )
        res = reg.preflight()
        assert not res.ok
        assert res.providers["default"]["ok"] is False
        assert res.providers["fast"]["ok"] is True, res.providers


def test_provider_id_for_prefers_default_when_it_is_not_first(router):
    from app.llm import Providers

    reg = Providers.from_settings(
        {
            "providers": {
                "fast": {"base_url": "https://fast.example/v1", "model": "f"},
                "default": {"base_url": router.base_url, "model": "radiance"},
            },
            "roles": {},
        }
    )
    assert reg.resolve("translator").base_url == router.base_url
    assert reg.provider_id_for("translator") == "default"
    assert reg.provider_id_for("no-such-role") == "default"


def test_a_role_assigned_to_a_non_string_provider_resolves_to_nothing(router):
    from app.llm import Providers

    reg = Providers.from_settings(
        {
            "providers": {"default": {"base_url": router.base_url, "model": "radiance"}},
            "roles": {"fixer": {"provider": ["default"]}},
        }
    )
    assert reg.resolve("fixer").base_url == "" and reg.resolve("fixer").model == ""
    assert reg.provider_id_for("fixer") is None


def test_provider_settings_rejected_reports_an_unhashable_role_provider():
    from app.llm import provider_settings_rejected

    bad = provider_settings_rejected(
        {
            "providers": {"default": {"base_url": "https://x/v1", "model": "m"}},
            "roles": {"fixer": {"provider": ["default"]}},
        }
    )
    assert bad, "an unhashable provider value is a 400, not a crash"


def test_preflight_attributes_ids_when_default_is_listed_second(router, monkeypatch):
    from app.llm import Providers
    from test.mocks.llm_server import MockRouter

    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", MOCK_KEY)
    with MockRouter(model="fast-model") as other:
        reg = Providers.from_settings(
            {
                "providers": {
                    "fast": {"base_url": other.base_url, "model": "fast-model", "retries": 0},
                    "default": {"base_url": router.base_url, "model": "radiance", "retries": 0},
                },
                "roles": {"fixer": {"provider": "fast"}},
            }
        )
        res = reg.preflight()
        assert res.ok, res.reason
        assert res.providers["default"]["ok"] and res.providers["fast"]["ok"], res.providers


def test_preflight_still_probes_the_configured_provider_when_a_sibling_has_no_model(router, monkeypatch):
    from app.llm import Providers

    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", MOCK_KEY)
    reg = Providers.from_settings(
        {
            "providers": {
                "default": {"base_url": router.base_url, "model": "radiance", "retries": 0},
                "empty": {"base_url": router.base_url, "model": "", "retries": 0},
            },
            "roles": {"fixer": {"provider": "empty"}},
        }
    )
    res = reg.preflight()
    assert not res.ok
    assert res.providers["default"]["ok"], res.providers
    assert res.providers["empty"]["ok"] is False, res.providers


def test_preflight_reports_both_ids_when_providers_share_an_endpoint(router, monkeypatch):
    from app.llm import Providers

    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", MOCK_KEY)
    reg = Providers.from_settings(
        {
            "providers": {
                "default": {"base_url": router.base_url, "model": "radiance", "retries": 0},
                "fast": {"base_url": router.base_url, "model": "radiance", "retries": 0},
            },
            "roles": {"fixer": {"provider": "fast"}},
        }
    )
    res = reg.preflight()
    assert res.ok, res.reason
    assert res.providers["default"]["ok"] and res.providers["fast"]["ok"], res.providers
