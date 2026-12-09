"""The router itself: does the endpoint answer, and answer with the numbers the app needs.

Never part of `make test`. This is `make test-live`. A chapter through a real model now lives in
`test_agent_loop_live.py`, because a chapter is a `pi` run in the guest (rule 19); what is left here is
what only the app's own client can ask the router directly — preflight, the advertised window, and the
per-role split — which is the half the guest cannot answer about itself:

    ARMARIUM_LIVE=1 ARMARIUM_LLM_API_KEY=… make test-live

It checks the things a stub cannot: that the endpoint serves the models every role is configured with,
that it advertises a window big enough to hold a chapter, and that a per-role model split survives the
way the app resolves it. The two tests that used to live here drove `app.pipeline.loop`, which rule 19
deleted; they stayed importable-by-name for months and failed in 4 s with `ModuleNotFoundError` the
first time anyone ran this file, which is what a suite that never runs in CI is worth without a look.

It runs with production defaults, which means thinking=auto: every role first asks with
reasoning enabled and only falls back if the model spends the whole budget thinking, so a
full run is slow (minutes per call, not seconds). `ARMARIUM_LIVE_THINKING=off` is there for
a quick pass over the same assertions; it changes the endpoint's behaviour, not the app's.
"""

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

# The router this file certifies is the one the deployment uses, not the one the code ships with.
# Hardcoded `https://llm.pietrasik.top/v1` + `default` here meant that on a host configured for
# `https://tp2.pietrasik.top/v1` with `Qwen4-35B`, the live suite passed by certifying an endpoint nobody
# is going to call — and rule 7 is exactly that the app must never be pointed at another endpoint. The
# order is the env names, then the `provider` row of the app's own database (`live_provider.py`), then a
# last resort so a laptop with no database still gets a named target rather than a crash.
from test.live.live_provider import live_provider  # noqa: E402

LP = live_provider()
BASE_URL = (os.environ.get("ARMARIUM_LIVE_BASE_URL") or os.environ.get("ARMARIUM_ROUTER_BASE_URL") or
            (LP.base_url if LP else "") or "https://llm.pietrasik.top/v1")
MODEL = (os.environ.get("ARMARIUM_LIVE_MODEL") or (LP.model if LP else "") or "default")
KEY_ENV = os.environ.get("ARMARIUM_LIVE_KEY_ENV", "ARMARIUM_LLM_API_KEY")
THINKING = os.environ.get("ARMARIUM_LIVE_THINKING", "auto")
# Where the answer came from, printed by the preflight test: "the provider row of …" and
# "ARMARIUM_LIVE_BASE_URL/…" are different claims about the deployment, and the reader of a green line
# is entitled to know which one ran.
SOURCE = LP.source if LP else "the hardcoded fallback (no env names, no provider row in the database)"
# The role list comes from the code, not from a copy of it: this one named `synopsis` for a while
# after rule 19 deleted that role, which is harmless here (`_role_overrides` drops unknown roles)
# and exactly the kind of quiet drift a live suite is supposed to catch by shouting.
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
            "timeout_s": float(os.environ.get("ARMARIUM_LIVE_TIMEOUT_S", 0)),  # 0 = no bound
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
    """No capability caps: the output budget is the window minus the prompt, and a number is sent.

    The number has to be *named* — omit `max_tokens` and the server applies its own small default,
    which is how a chapter comes back cut off mid-paragraph. Whether it is the model's window or the
    app's own floor is the router's choice: `llm.pietrasik.top` publishes one, `tp2` publishes none and
    leaves `context_window` None, so an assertion that a window was advertised failed by construction
    against a router that answers perfectly well. What is asserted is that the app asks for the whole
    thing it believes in, and a router that advertised a window under 100 000 tokens would fail here
    honestly: a chapter's prompt alone is bigger than that, and this app does not clip chapters.
    """
    from app.llm import DEFAULT_CONTEXT_WINDOW

    assert live.preflight().ok, "preflight learns the advertised window"
    window = live.provider.context_window or DEFAULT_CONTEXT_WINDOW
    asked = live.output_budget(1000)
    assert asked == window - 1000 - 2048, f"the ask is the window minus the prompt, not a fraction: {asked}"
    assert asked >= 100_000, f"a window this small cannot hold a chapter: {asked}"
    assert live.output_budget(0) > window // 2, "the prompt is not silently halving the ask"
