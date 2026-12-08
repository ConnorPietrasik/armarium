"""The last mile: one real chapter through the real router.

Never part of `make test`. This is `make test-live`, and it is the only suite allowed to
send text to a model:

    ARMARIUM_LIVE=1 ARMARIUM_LLM_API_KEY=… make test-live

It checks the things a stub cannot: that the endpoint answers, that the model follows the
contract (paragraph alignment, author notes kept, JSON parseable), that a reviewer round
produces usable findings, and that the fixer edits in place instead of retranslating.

It runs with production defaults, which means thinking=auto: every role first asks with
reasoning enabled and only falls back if the model spends the whole budget thinking, so a
full run is slow (minutes per call, not seconds). `ARMARIUM_LIVE_THINKING=off` is there for
a quick pass over the same assertions; it changes the endpoint's behaviour, not the app's.
"""

from __future__ import annotations

import os
import re

import pytest

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("ARMARIUM_LIVE") != "1", reason="set ARMARIUM_LIVE=1 to hit the real router"
    ),
]

BASE_URL = os.environ.get("ARMARIUM_LIVE_BASE_URL", "https://llm.pietrasik.top/v1")
MODEL = os.environ.get("ARMARIUM_LIVE_MODEL", "default")  # llm.pietrasik.top serves "default"
KEY_ENV = os.environ.get("ARMARIUM_LIVE_KEY_ENV", "ARMARIUM_LLM_API_KEY")
THINKING = os.environ.get("ARMARIUM_LIVE_THINKING", "auto")
# Set these to test a per-role split the way it is configured in production, e.g.
#   ARMARIUM_LIVE_TRANSLATOR_MODEL=Qwen4-35B ARMARIUM_LIVE_REVIEWER_MODEL=Qwen3.8-27B
ROLE_MODELS = {
    role: {"model": os.environ[f"ARMARIUM_LIVE_{role.upper()}_MODEL"]}
    for role in ("translator", "reviewer", "fixer", "synopsis", "librarian")
    if os.environ.get(f"ARMARIUM_LIVE_{role.upper()}_MODEL")
}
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
        f"\npreflight ok: {len(res.models)} model(s), probe {res.latency_ms} ms"
        + (f", roles {split}" if split else "")
    )


def test_one_chapter_translates_reviews_and_counts_tokens(db, store, chapter, live):
    from app import repo
    from app.pipeline.loop import translate_chapter

    novel_id, chapter_id = chapter
    db.set_setting("provider", {"base_url": BASE_URL, "model": MODEL, "api_key_env": KEY_ENV})
    log: list[str] = []
    res = translate_chapter(db, store, live, novel_id=novel_id, chapter_id=chapter_id, log=log.append)
    assert res.status in ("final", "stalled"), f"{res.status}: {res.reason}"
    assert res.tokens_in > 0 and res.tokens_out > 0, "the router reported real usage"

    source = store.text_of(
        repo.get_revision(db, int(repo.get_chapter(db, chapter_id)["current_revision"]))[
            "extracted_text_path"
        ]
    )
    text = store.text_of(repo.get_translation(db, int(res.translation_id))["target_path"])
    assert text.strip()

    src_paras = [p for p in source.split("\n\n") if p.strip()]
    out_paras = [p for p in text.split("\n\n") if p.strip()]
    assert len(out_paras) >= int(len(src_paras) * 0.9), (
        f"paragraph structure collapsed: {len(src_paras)} -> {len(out_paras)}"
    )

    src_notes = [p for p in src_paras if p.startswith(">")]
    out_notes = [p for p in out_paras if p.startswith(">")]
    assert len(out_notes) == len(src_notes), "author notes must survive, still quoted"

    cjk = len(CJK.findall(text))
    assert cjk <= max(8, int(len(text) * 0.02)), f"{cjk} CJK chars left in an English chapter"
    print(
        f"\n{res.status}: {res.tokens_in} in / {res.tokens_out} out, rounds {res.rounds}, "
        f"{len(src_paras)} paragraphs, {len(out_notes)} notes kept, "
        f"models {live.provider.models_in_use()}"
    )
    print("\n".join(f"  {line}" for line in log if " in / " in line))


def test_the_fixer_edits_in_place_rather_than_retranslating(db, store, chapter, live):
    """A synthetic blocking finding on a real candidate: the fixer must return an edit
    whose span exists, and everything outside the edit must be byte-identical."""
    from app import repo
    from app.pipeline.fixer import apply_edits
    from app.pipeline.loop import translate_chapter
    from app.pipeline.parse import parse_fix
    from app.pipeline.prompts import messages

    novel_id, chapter_id = chapter
    db.set_setting("provider", {"base_url": BASE_URL, "model": MODEL, "api_key_env": KEY_ENV})
    res = translate_chapter(db, store, live, novel_id=novel_id, chapter_id=chapter_id, summarize=False)
    text = store.text_of(repo.get_translation(db, int(res.translation_id))["target_path"])
    paras = [p for p in text.split("\n\n") if p.strip()]
    victim = next((p for p in paras if not p.startswith(">") and len(p) > 40), paras[0])

    from app.pipeline.prompts import Context

    source = store.text_of(
        repo.get_revision(db, int(repo.get_chapter(db, chapter_id)["current_revision"]))[
            "extracted_text_path"
        ]
    )
    ctx = Context(
        source_text=source, novel_title="例书", chapter_number=1, chapter_title="小甲寻家", translation=text
    )
    ctx.findings = [
        {
            "severity": "blocking",
            "kind": "omission",
            "span": victim[:40],
            "detail": "the second half of this paragraph is missing from the translation; "
            "restore it literally",
        }
    ]
    out = parse_fix(live.chat(messages("fixer", "zh", ctx)).text)
    assert out["edits"] or out["unfixable"], "the fixer answered with neither"

    if out["edits"]:
        applied = apply_edits(text, out["edits"])
        assert applied.changed and applied.applied
        untouched = [p for p in paras if p != victim and p.strip()]
        assert untouched and all(p in applied.text for p in untouched), (
            "everything outside the edit came through byte-identical"
        )
        print(f"\nfixer applied {len(applied.applied)} edit(s), skipped {len(applied.skipped)}")
    else:
        print(f"\nfixer refused: {out['unfixable']}")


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
