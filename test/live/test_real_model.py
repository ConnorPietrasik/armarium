"""The router itself: does the endpoint answer, and answer with the numbers the app needs."""

from __future__ import annotations

import os
import re

import pytest

from app.llm import ROLES

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("ARMARIUM_LIVE") != "1", reason="set ARMARIUM_LIVE=1 to hit the real router"
    ),
]

from test.live.live_provider import live_provider  # noqa: E402

LP = live_provider()
BASE_URL = (os.environ.get("ARMARIUM_LIVE_BASE_URL") or os.environ.get("ARMARIUM_ROUTER_BASE_URL") or
            (LP.base_url if LP else "") or "https://llm.pietrasik.top/v1")
MODEL = (os.environ.get("ARMARIUM_LIVE_MODEL") or (LP.model if LP else "") or "default")
KEY_ENV = os.environ.get("ARMARIUM_LIVE_KEY_ENV", "ARMARIUM_LLM_API_KEY")
THINKING = os.environ.get("ARMARIUM_LIVE_THINKING", "auto")
SOURCE = LP.source if LP else "the hardcoded fallback (no env names, no provider row in the database)"
ROLE_MODELS = {role: {"model": model} for role, model in ((LP.roles if LP else {}) or {}).items() if role in ROLES}
CJK = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")


@pytest.fixture(scope="module")
def live():
    from app.llm import LLM, Provider

    if not os.environ.get(KEY_ENV):
        pytest.skip(f"live tests need {KEY_ENV} set")
    provider = Provider.from_settings(
        {
            "base_url": BASE_URL,
            "model": MODEL,
            "api_key_env": KEY_ENV,
            "thinking": THINKING,
            "roles": ROLE_MODELS,
            "timeout_s": float(os.environ.get("ARMARIUM_LIVE_TIMEOUT_S", 0)),
            "retries": 1,
        }
    )
    client = LLM(provider)
    yield client
    client.close()


def test_preflight_against_the_real_router(live):
    res = live.preflight()
    assert res.ok, f"{BASE_URL} is not serving {MODEL}: {res.reason}"
    assert res.latency_ms is not None
    split = {r: m for r, m in res.roles.items() if m != MODEL}
    print(
        f"\npreflight ok against {BASE_URL} (from {SOURCE}): {len(res.models)} model(s), "
        f"probe {res.latency_ms} ms" + (f", roles {split}" if split else "")
    )


def test_the_app_asks_the_router_for_its_whole_window(live):
    """No capability caps: the output budget is the window minus the prompt, and a number is sent."""
    from app.llm import DEFAULT_CONTEXT_WINDOW

    assert live.preflight().ok, "preflight learns the advertised window"
    window = live.provider.context_window or DEFAULT_CONTEXT_WINDOW
    asked = live.output_budget(1000)
    assert asked == window - 1000 - 2048, f"the ask is the window minus the prompt, not a fraction: {asked}"
    assert asked >= 100_000, f"a window this small cannot hold a chapter: {asked}"
    assert live.output_budget(0) > window // 2, "the prompt is not silently halving the ask"
