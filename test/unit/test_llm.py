"""Model transport against the mock router: preflight gate, key handling, retries.

The gate that matters here is the one the DESIGN insists on: a wrong base URL or a
missing model must leave the jobs queued with a visible reason — never a silent
translation somewhere else.
"""

from __future__ import annotations

import pytest

from app.llm import LLM, LLModelError, Provider
from app.pipeline import prompts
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
    router.faults(status={"translator": 503})
    with pytest.raises(LLModelError) as exc:
        LLM(provider).chat(
            [
                {"role": "system", "content": "Translator — task contract (zh -> en)"},
                {"role": "user", "content": "x"},
            ]
        )
    assert exc.value.retryable is True
    assert len(router.requests("translator")) == provider.retries + 1, "retries happened"


def test_client_error_is_not_retried(router, provider, monkeypatch):
    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", MOCK_KEY)
    router.faults(status={"translator": 400})
    with pytest.raises(LLModelError):
        LLM(provider).chat(
            [{"role": "system", "content": "Translator — task contract"}, {"role": "user", "content": "x"}]
        )
    assert len(router.requests("translator")) == 1


def test_a_truncated_model_output_is_a_parse_failure_not_a_pass(router, provider, monkeypatch):
    """Transport succeeds, the contract does not: the loop must treat this as a failed
    attempt rather than an empty-but-successful review."""
    from app.pipeline.parse import ParseError, parse_review

    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", MOCK_KEY)
    router.faults(malformed={"reviewer": True})
    got = LLM(provider).chat(
        [{"role": "system", "content": "Reviewer — task contract"}, {"role": "user", "content": "x"}]
    )
    assert got.text.startswith('{"translation": "truncated'), "transport reports the bytes it got"
    with pytest.raises(ParseError):
        parse_review(got.text)


def test_a_non_json_body_is_a_transport_error(router, provider, monkeypatch):
    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", MOCK_KEY)
    router.faults(status={"reviewer": 502})
    with pytest.raises(LLModelError):
        LLM(provider).chat(
            [{"role": "system", "content": "Reviewer — task contract"}, {"role": "user", "content": "x"}]
        )


def test_settings_roundtrip_keeps_the_key_out_of_the_database(db, router):
    """The DB stores the env var *name*, never the secret."""
    db.set_setting(
        "provider", {"base_url": router.base_url, "model": "radiance", "api_key_env": "ARMARIUM_LLM_API_KEY"}
    )
    raw = db.conn.execute("select value_json from settings where key = 'provider'").fetchone()["value_json"]
    assert MOCK_KEY not in raw and "ARMARIUM_LLM_API_KEY" in raw
    assert Provider.from_settings(db.setting("provider")).api_key_env == "ARMARIUM_LLM_API_KEY"


# --- reasoning models -----------------------------------------------------------------
# Measured against the real router on a chapter-length task: with thinking enabled it
# used 40 000/40 000 output tokens on one chapter and still returned no text, and
# chat_template_kwargs.thinking_budget was ignored outright. So thinking control is not a
# nicety here — with thinking on, translation simply does not happen.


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
    {"role": "system", "content": prompts.load_prompt("zh", "translator")},
    {"role": "user", "content": "\u3000\u4ed6\u8d70\u4e86\u3002"},
]


@pytest.fixture
def keyed(monkeypatch):
    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", MOCK_KEY)


def test_nothing_is_turned_off_by_default(router, keyed):
    """auto is the default: the first ask sends no reasoning knobs at all, because turning
    the model's thinking off is a capability cut and not this app's call to make."""
    LLM(_prov(router)).chat(TR_PROMPT, max_tokens=100)
    body = router.requests("translator")[0]["body"]
    assert "enable_thinking" not in body.get("chat_template_kwargs", {})
    assert "reasoning_effort" not in body


def test_thinking_off_says_it_in_both_dialects(router, keyed):
    LLM(_prov(router, thinking="off")).chat(TR_PROMPT, max_tokens=100)
    body = router.requests("translator")[0]["body"]
    assert body["chat_template_kwargs"]["enable_thinking"] is False
    assert body["reasoning_effort"] == "none"


def test_auto_asks_normally_then_rescues_without_thinking_and_says_so(router, keyed):
    router.faults(reasoning_eats={"translator": 1})
    c = LLM(_prov(router, thinking="auto")).chat(TR_PROMPT, max_tokens=100)
    assert c.text.strip() and "without reasoning" in c.note
    bodies = [r["body"] for r in router.requests("translator")]
    assert len(bodies) == 2
    assert "enable_thinking" not in bodies[0].get("chat_template_kwargs", {})
    assert bodies[1]["chat_template_kwargs"]["enable_thinking"] is False


def test_the_rescue_is_reported_on_the_chapter_and_not_swallowed(db, store, llm, chapter, router, keyed):
    from app.pipeline.loop import translate_chapter

    router.faults(reasoning_eats={"translator": 1})
    router.script(reviewer=[{"overall": "clean", "findings": []}])
    novel_id, chapter_id = chapter
    lines: list[str] = []
    res = translate_chapter(
        db,
        store,
        LLM(_prov(router, thinking="auto")),
        novel_id=novel_id,
        chapter_id=chapter_id,
        fix_rounds=0,
        log=lines.append,
    )
    assert res.status == "final"
    assert [m for m in lines if "without reasoning" in m], lines


def test_thinking_on_never_sends_the_knobs_and_the_failure_names_the_setting(router, keyed):
    router.faults(reasoning_eats={"translator": 9})
    with pytest.raises(LLModelError) as got:
        LLM(_prov(router, thinking="on")).chat(TR_PROMPT, max_tokens=100)
    assert "no text" in got.value.reason and "thinking" in got.value.reason
    assert got.value.retryable is False
    bodies = [r["body"] for r in router.requests("translator")]
    assert all("enable_thinking" not in b.get("chat_template_kwargs", {}) for b in bodies)


def test_the_request_asks_for_everything_the_window_leaves_free(router, keyed):
    """Sending no max_tokens is not "uncapped" — servers apply a 16-token default of their
    own. So the ask is named: the advertised window minus a pessimistic prompt estimate,
    and a named cap from settings wins when the operator writes one."""
    prov = _prov(router)
    llm = LLM(prov)
    llm.chat(TR_PROMPT)
    asked = router.requests("translator")[0]["body"]["max_tokens"]
    prompt_chars = sum(len(str(m["content"])) for m in TR_PROMPT)
    assert asked == 250_000 - prompt_chars - 2048, "window minus prompt, no other cap"

    LLM(_prov(router, context_window=32_000)).chat(TR_PROMPT)
    second = router.requests("translator")[-1]["body"]["max_tokens"]
    assert second == 32_000 - prompt_chars - 2048

    LLM(_prov(router, max_output_tokens=9_000)).chat(TR_PROMPT)
    assert router.requests("translator")[-1]["body"]["max_tokens"] == 9_000

    assert llm.chat(TR_PROMPT).budget == asked, "the chapter records the number it asked for"


def test_the_latency_probe_does_not_pay_for_a_reasoning_pass(router, keyed):
    assert LLM(_prov(router, thinking="on")).preflight().ok
    probe = router.requests()[-1]["body"]
    assert probe["chat_template_kwargs"]["enable_thinking"] is False
    assert probe["reasoning_effort"] == "none"


def test_reasoning_tokens_are_reported_but_never_enforced(router, keyed):
    router.faults(reasoning_eats={"translator": 1})
    eaten = LLM(_prov(router, thinking="auto"))
    c = eaten.chat(TR_PROMPT, max_tokens=64)
    assert c.tokens_out > 0 and c.finish_reason == "stop" and c.reasoning_tokens == 0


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
                "reviewer": {"model": "Qwen3.8-27B", "thinking": "off"},
            },
        }
    )
    llm = LLM(p)

    def msgs(marker: str) -> list[dict]:
        # the mock infers the role from the language contract's heading, which is how the
        # request log can say which role a call came from
        return [{"role": "system", "content": f"# {marker}"}, {"role": "user", "content": "你好"}]

    llm.chat(msgs("Translator — task contract"), role="translator", max_tokens=64)
    llm.chat(msgs("Reviewer — task contract"), role="reviewer", max_tokens=64)
    llm.chat(msgs("Synopsis — task contract"), max_tokens=64)
    asked = [(r["role"], r["model"]) for r in router.requests()]
    assert ("translator", "Qwen4-35B") in asked, asked
    assert ("reviewer", "Qwen3.8-27B") in asked, asked
    assert ("synopsis", "radiance") in asked, "an unnamed role uses the configured model"
    # the reviewer's own thinking=off reached the wire, the translator's did not
    bodies = {r["model"]: r["body"] for r in router.requests()}
    assert bodies["Qwen3.8-27B"].get("chat_template_kwargs", {}).get("enable_thinking") is False
    assert "chat_template_kwargs" not in bodies["Qwen4-35B"]


def test_role_overrides_are_filtered_to_roles_and_keys_that_exist(router):  # no network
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
                "synopsis": {"thinking": "sideways", "model": "Qwen4-35B"},
                # A real role, not a spare name: a final chapter queues a librarian, so a novel whose
                # filing runs on the expensive model is an operator's mistake, not a mystery.
                "librarian": {"model": "cheap-librarian"},
            },
        }
    )
    assert p.roles == {
        "translator": {"model": "Qwen4-35B"},
        "synopsis": {"model": "Qwen4-35B"},
        "librarian": {"model": "cheap-librarian"},
    }, p.roles
    assert p.for_role("translator").concurrency == p.concurrency, "a role cannot take a knob"
    assert p.for_role("reviewr").model == "radiance", "a misspelled role is not honoured"
    assert p.for_role(None).model == "radiance"
    assert p.models_in_use() == {
        "translator": "Qwen4-35B",
        "reviewer": "radiance",
        "fixer": "radiance",
        "synopsis": "Qwen4-35B",
        "librarian": "cheap-librarian",
        # The adapter roles are in this list because every role the operator can set a model for has to
        # be in it: a drafted adapter is written by one of them, and a role quietly running on the
        # default model is the bug this function exists to make visible.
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
    """`{"translator": "Qwen4-35B"}` is what anyone editing the settings JSON by hand will
    write. Requiring the dict form and silently dropping the string would be a trap of the
    same kind this filter exists to close."""
    from app.llm import Provider

    p = Provider.from_settings(
        {"base_url": "https://x.example/v1", "model": "slow", "roles": {"translator": "Qwen4-35B"}}
    )
    assert p.for_role("translator").model == "Qwen4-35B"
    assert p.models_in_use()["reviewer"] == "slow"


def test_timeout_s_0_means_the_client_never_gives_up():
    """A model that thinks before it translates can hold a request open for longer than any
    number this repo would pick, and a client that hangs up mid-answer loses a chapter that
    was going to answer. 0 means: no client-side bound."""
    import httpx

    from app.llm import Provider

    bounded = LLM(Provider(base_url="https://x.example/v1", model="m", timeout_s=1800))
    open_ended = LLM(Provider(base_url="https://x.example/v1", model="m", timeout_s=0))
    assert bounded._client.timeout.read == 1800
    assert open_ended._client.timeout.read is None, httpx.Timeout
    assert Provider.from_settings({"base_url": "x", "model": "m", "timeout_s": 0}).timeout_s == 0
    open_ended.close(), bounded.close()
