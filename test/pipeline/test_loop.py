"""Translate → review → fix → review, driven entirely by the stub router.

Every case here is a real loop run: the pipeline code is exercised for real and only
inference is stubbed. The point is the *termination* behaviour — when the loop stops,
what state the chapter ends in, and what a human is left to look at.
"""

from __future__ import annotations

import pytest

from app import repo
from app.pipeline.loop import review_chapter, translate_chapter

CLEAN_REVIEW = {"verdict": "clean", "completeness_ratio": 1.0, "findings": []}


@pytest.fixture(autouse=True)
def _whole_chapter_asks_unless_the_test_asks_otherwise(db):
    """Most of what lives here is about convergence, spans and in-place edits, and those
    tests script a whole-chapter translation to be the model's answer — which only means
    something if the chapter is asked for in one call. The segmentation tests name their own
    segment size; the offline end-to-end suite runs the shipped default."""
    db.set_setting("translate_chunk_words", 0)


# The fixture chapter is a real one (~2 300 words), so a 1 500-word translate ask splits it
# in two. Reviewer and fixer still see the whole chapter — they answer with findings and
# edits, not prose — so only the translate count goes up.
#: how many asks the fixture chapter needs at translate_chunk_words=1500. The generated site's
#: paragraph count fixes this; see test/mocks/synthetic_site.py (60 paragraphs per chapter).
SEGMENTS = 4


def blocking(span: str, detail: str = "clause dropped") -> dict:
    return {
        "verdict": "issues",
        "completeness_ratio": 0.9,
        "findings": [{"severity": "blocking", "kind": "omission", "span": span, "detail": detail}],
    }


def translator(text: str, annotations: list | None = None, glossary: list | None = None) -> dict:
    return {"translation": text, "annotations": annotations or [], "glossary_candidates": glossary or []}


def fixer(edits: list, unfixable: list | None = None) -> dict:
    return {"edits": edits, "unfixable": unfixable or []}


def paras(src: str) -> list[str]:
    """Non-blank lines of the extracted markdown (paragraphs are separated by blanks)."""
    return [ln for ln in src.split("\n") if ln.strip()]


def source_of(db, store, chapter_id) -> str:
    from app import repo as r

    rev = r.get_revision(db, int(r.get_chapter(db, chapter_id)["current_revision"]))
    return store.text_of(rev["extracted_text_path"])


def translation_of(db, store, chapter_id) -> tuple[int, str]:
    chapter = repo.get_chapter(db, chapter_id)
    tid = chapter["current_translation"]
    assert tid, f"chapter state is {chapter['state']}: {chapter['failure_reason']}"
    return int(tid), store.text_of(repo.get_translation(db, int(tid))["target_path"])


# --- the clean path ---------------------------------------------------------


def test_clean_chapter_goes_straight_to_final(db, store, llm, chapter, router):
    novel_id, chapter_id = chapter
    router.script(reviewer=[CLEAN_REVIEW])
    res = translate_chapter(db, store, llm, novel_id=novel_id, chapter_id=chapter_id)
    assert res.status == "final" and res.rounds == 0 and res.blocking == 0
    assert repo.get_chapter(db, chapter_id)["state"] == "final"
    assert len(router.requests("translator")) == 1
    assert len(router.requests("reviewer")) == 1, "the chapter is reviewed once, not per segment"
    assert res.tokens_in > 0 and res.tokens_out > 0


def test_token_counters_are_recorded_on_the_novel_but_never_enforce(db, store, llm, chapter, router):
    novel_id, chapter_id = chapter
    router.script(reviewer=[CLEAN_REVIEW])
    res = translate_chapter(db, store, llm, novel_id=novel_id, chapter_id=chapter_id)
    novel = repo.get_novel(db, novel_id)
    assert novel["tokens_in"] == res.tokens_in > 0
    # a huge count would still translate: the numbers are informational only
    db.conn.execute(
        "update novels set tokens_in = 999999999, tokens_out = 999999999 where id = ?", (novel_id,)
    )
    router.reset()
    router.script(reviewer=[CLEAN_REVIEW])
    assert translate_chapter(db, store, llm, novel_id=novel_id, chapter_id=chapter_id).status == "final"


def test_the_reviewer_sees_the_source_and_the_candidate(db, store, llm, chapter, router):
    novel_id, chapter_id = chapter
    router.script(reviewer=[CLEAN_REVIEW])
    translate_chapter(db, store, llm, novel_id=novel_id, chapter_id=chapter_id)
    review_body = router.requests("reviewer")[0]["body"]["messages"][-1]["content"]
    src = source_of(db, store, chapter_id)
    assert src[:120] in review_body, "reviewer must see the source"
    assert "### translation (review this)" in review_body
    _, text = translation_of(db, store, chapter_id)
    assert text[:80] in review_body, "reviewer must see the candidate"


def test_previous_chapter_and_synopsis_are_in_the_translator_context(db, store, llm, chapter, router):
    novel_id, chapter_id = chapter
    # an earlier, already-final chapter
    prev_id, _ = repo.upsert_chapter(db, novel_id, number=0, title="内容简介", kind="synopsis")
    src = source_of(db, store, chapter_id)
    _, raw = store.put_raw(novel_id, src.encode())
    _, txt = store.put_text("txt", novel_id, src)
    rev = repo.add_revision(
        db,
        prev_id,
        raw_html_path=raw,
        extracted_text_path=txt,
        content_hash="0" * 64,
        fetch_metadata={},
        adapter_version="1.0.0",
    )
    repo.set_current_revision(db, prev_id, rev, content_hash="0" * 64, word_count=len(src))
    _, ptxt = store.put_text("translations", novel_id, "Chapter 0 stub translation of the past.")
    tid = repo.add_translation(
        db, prev_id, rev, model="radiance", prompt_version="zh/x", glossary_version=0, target_path=ptxt
    )
    repo.set_current_translation(db, prev_id, tid, CLEAN_REVIEW)
    repo.set_chapter_state(db, prev_id, "final")
    repo.add_synopsis(db, novel_id, prev_id, "Ch.0 Xizhi came home.")

    router.script(reviewer=[CLEAN_REVIEW])
    translate_chapter(db, store, llm, novel_id=novel_id, chapter_id=chapter_id)
    body = router.requests("translator")[0]["body"]["messages"][-1]["content"]
    assert "Ch.0 Xizhi came home." in body
    assert "Chapter 0 stub translation of the past." in body, "previous translation is context"


# --- convergence ------------------------------------------------------------


def test_blocking_finding_is_fixed_in_place_and_re_reviewed(db, store, llm, chapter, router):
    novel_id, chapter_id = chapter
    src = source_of(db, store, chapter_id)
    first_line = paras(src)[0][:20]
    router.script(
        translator=[translator(src + "\n\nEXTRA PARAGRAPH THAT WAS NOT IN THE SOURCE")],
        reviewer=[blocking(first_line), CLEAN_REVIEW],
        fixer=[fixer([{"span": "EXTRA PARAGRAPH THAT WAS NOT IN THE SOURCE", "replacement": ""}])],
    )
    res = translate_chapter(db, store, llm, novel_id=novel_id, chapter_id=chapter_id)
    assert res.status == "final", res.as_dict()
    assert res.rounds == 1
    _, text = translation_of(db, store, chapter_id)
    assert "EXTRA PARAGRAPH" not in text, "the fixer's edit landed"
    assert len(router.requests("fixer")) == 1
    assert len(router.requests("reviewer")) == 2, "the fixed text is reviewed again"
    assert len(router.requests("translator")) == 1, "the chapter was never re-translated"


def test_translation_rows_are_immutable_and_current_is_a_pointer(db, store, llm, chapter, router):
    novel_id, chapter_id = chapter
    src = source_of(db, store, chapter_id)
    router.script(
        translator=[translator("FIRST DRAFT: " + src)],
        reviewer=[blocking("FIRST DRAFT"), CLEAN_REVIEW],
        fixer=[fixer([{"span": "FIRST DRAFT", "replacement": "SECOND DRAFT"}])],
    )
    translate_chapter(db, store, llm, novel_id=novel_id, chapter_id=chapter_id)
    rows = db.conn.execute(
        "select id, status from translations where chapter_id = ? order by id", (chapter_id,)
    ).fetchall()
    assert len(rows) == 2, "each candidate is its own row"
    assert [r["status"] for r in rows] == ["candidate", "final"], "superseded rows keep their own status"
    assert repo.get_chapter(db, chapter_id)["current_translation"] == rows[1]["id"]
    first = store.text_of(repo.get_translation(db, int(rows[0]["id"]))["target_path"])
    assert first.startswith("FIRST DRAFT"), "the superseded candidate is untouched"


def test_unfixable_finding_stalls_for_a_human_with_the_finding_visible(db, store, llm, chapter, router):
    novel_id, chapter_id = chapter
    src = source_of(db, store, chapter_id)
    first_line = paras(src)[0][:16]
    router.script(
        reviewer=[blocking(first_line, "pronoun ambiguous, needs the reader's call")],
        fixer=[fixer([], [{"finding": 0, "why": "needs a human pronoun decision"}])],
    )
    res = translate_chapter(db, store, llm, novel_id=novel_id, chapter_id=chapter_id)
    assert res.status == "stalled", res.as_dict()
    assert repo.get_chapter(db, chapter_id)["state"] == "stalled"
    tid = int(repo.get_chapter(db, chapter_id)["current_translation"])
    open_findings = repo.findings_for(db, tid, unresolved_only=True)
    assert len(open_findings) == 1
    assert "pronoun" in open_findings[0]["detail"]
    assert res.blocking == 1


def test_a_reviewer_that_never_clears_burns_the_round_budget_then_stalls(db, store, llm, chapter, router):
    novel_id, chapter_id = chapter
    src = source_of(db, store, chapter_id)
    first_line = paras(src)[0][:12]
    second = paras(src)[1][:14]
    router.script(
        translator=[translator(src)],
        reviewer=[blocking(first_line)],
        fixer=[
            fixer([{"span": second, "replacement": second + " [fix1]"}]),
            fixer([{"span": second, "replacement": second + " [fix2]"}]),
        ],
    )
    res = translate_chapter(db, store, llm, novel_id=novel_id, chapter_id=chapter_id, fix_rounds=2)
    assert res.status == "stalled" and res.rounds == 2
    assert len(router.requests("fixer")) == 2
    assert len(router.requests("translator")) == 1, "burning the budget never re-translates"
    assert res.reason and "round" in res.reason.lower()


# --- pre-model gate ---------------------------------------------------------


def test_a_suspicious_chapter_is_parked_before_any_model_call(db, store, llm, chapter, router):
    novel_id, chapter_id = chapter
    # five siblings of ~3000 chars, then this "chapter" at 60: paywall truncation shape
    for n in range(2, 7):
        cid, _ = repo.upsert_chapter(db, novel_id, number=n, title=f"第{n}章")
        _, t = store.put_text("txt", novel_id, "正文" * 1500)
        rev = repo.add_revision(
            db,
            cid,
            raw_html_path=None,
            extracted_text_path=t,
            content_hash=f"{n}" * 64,
            fetch_metadata={},
            adapter_version="1.0.0",
        )
        repo.set_current_revision(db, cid, rev, content_hash=f"{n}" * 64, word_count=3000)
    _, txt = store.put_text("txt", novel_id, "很短。" * 15)
    rev_id = int(repo.get_chapter(db, chapter_id)["current_revision"])
    db.conn.execute("update chapter_revisions set extracted_text_path = ? where id = ?", (txt, rev_id))
    db.conn.execute("update chapters set word_count = 60 where id = ?", (chapter_id,))
    router.script(reviewer=[CLEAN_REVIEW])
    res = translate_chapter(db, store, llm, novel_id=novel_id, chapter_id=chapter_id)
    assert res.status == "rejected"
    assert "short_chapter" in {a["kind"] for a in res.anomalies}
    assert repo.get_chapter(db, chapter_id)["state"] == "rejected"
    assert router.requests("translator") == [], "no inference spent on a broken chapter"


def test_an_anomaly_flag_on_the_index_is_recorded_but_does_not_park(db, store, llm, chapter, router):
    novel_id, chapter_id = chapter
    from app.pipeline import anomaly

    anomaly.flag_novel(db, novel_id, [anomaly.Anomaly("out_of_order", "numbers go 3 -> 2", anomaly.FLAG)])
    router.script(reviewer=[CLEAN_REVIEW])
    res = translate_chapter(db, store, llm, novel_id=novel_id, chapter_id=chapter_id)
    assert res.status == "final", "a novel-level flag warns; it does not stop work"
    assert "out_of_order" in (repo.get_novel(db, novel_id)["error"] or "")


# --- re-review path ---------------------------------------------------------


def test_re_review_moves_a_stalled_chapter_to_final(db, store, llm, chapter, router):
    novel_id, chapter_id = chapter
    src = source_of(db, store, chapter_id)
    router.script(reviewer=[blocking(paras(src)[0][:14])])
    stalled = translate_chapter(db, store, llm, novel_id=novel_id, chapter_id=chapter_id, fix_rounds=1)
    assert stalled.status == "stalled"
    tid = int(repo.get_chapter(db, chapter_id)["current_translation"])
    assert len(repo.findings_for(db, tid, unresolved_only=True)) == 1

    router.script(reviewer=[CLEAN_REVIEW])
    out = review_chapter(db, store, llm, novel_id=novel_id, chapter_id=chapter_id)
    assert out["status"] == "final" and repo.get_chapter(db, chapter_id)["state"] == "final"
    assert repo.findings_for(db, tid, unresolved_only=True) == [], "the old finding is resolved"
    history = repo.findings_for(db, tid)
    assert len(history) == 1 and history[0]["resolved"], (
        "a clean review adds no finding rows, it resolves them"
    )
    assert history[0]["iteration"] >= 0
    assert len(router.requests("translator")) == 1, "re-review never re-translates"


def test_re_review_without_a_translation_reports_instead_of_crashing(db, novel):
    cid, _ = repo.upsert_chapter(db, novel, number=1, title="第1章")
    out = review_chapter(db, None, None, novel_id=novel, chapter_id=cid)
    assert out["ok"] is False and "no current translation" in out["reason"]


# --- annotations / glossary from model output -------------------------------


def test_translator_annotations_are_stored_with_resolved_offsets(db, store, llm, chapter, router):
    novel_id, chapter_id = chapter
    src = source_of(db, store, chapter_id)
    phrase = paras(src)[1][:10]
    router.script(
        translator=[
            translator(
                src,
                [
                    {"span": phrase, "kind": "idiom", "note": "literal rendering"},
                    {"span": "不是这段的文字", "kind": "cultural", "note": "will be dropped"},
                ],
            )
        ],
        reviewer=[CLEAN_REVIEW],
    )
    res = translate_chapter(db, store, llm, novel_id=novel_id, chapter_id=chapter_id)
    tid, text = translation_of(db, store, chapter_id)
    anns = repo.annotations_for(db, tid)
    assert len(anns) == 1, "an unlocatable span does not silently become a bogus offset"
    assert text[anns[0]["span_start"] : anns[0]["span_end"]] == phrase
    assert res.annotations == 1


def test_glossary_candidates_merge_without_overwriting_locked_user_entries(db, store, llm, chapter, router):
    novel_id, chapter_id = chapter
    repo.upsert_glossary(db, novel_id, "西稚", target="Xizhi", source="user", locked=True)
    src = source_of(db, store, chapter_id)
    router.script(
        translator=[
            translator(
                src, glossary=[{"term": "西稚", "target": "Sai-chi"}, {"term": "明野", "target": "Ming Ye"}]
            )
        ],
        reviewer=[CLEAN_REVIEW],
    )
    translate_chapter(db, store, llm, novel_id=novel_id, chapter_id=chapter_id)
    rows = {r["term"]: r for r in repo.glossary_rows(db, novel_id)}
    assert rows["西稚"]["target"] == "Xizhi" and rows["西稚"]["locked"] == 1, "user decision wins"
    assert rows["明野"]["target"] == "Ming Ye"
    assert rows["明野"]["source"].startswith("model:"), "provenance: which model proposed it"
    assert rows["西稚"]["source"] == "user"


def test_a_cut_off_review_says_the_answer_did_not_fit(db, store, llm, chapter, router):
    """The real reviewer emits per-paragraph verdicts for a whole chapter and can run past
    the output budget. A clipped JSON document is not a prompt bug, and the reason shown
    on the chapter has to say so."""
    novel_id, chapter_id = chapter
    router.script(
        reviewer=[
            {
                "raw": {
                    "choices": [
                        {
                            "message": {"content": '{"verdict": "issues", "findings": [{"sev'},
                            "finish_reason": "length",
                        }
                    ],
                    "usage": {"prompt_tokens": 900, "completion_tokens": 200_000},
                }
            }
        ]
    )
    res = translate_chapter(db, store, llm, novel_id=novel_id, chapter_id=chapter_id, fix_rounds=0)
    assert res.status == "failed"
    asked = router.requests("reviewer")[0]["body"]["max_tokens"]
    assert asked > 200_000, "the review asks for the whole window, not a per-role cap"
    assert f"cut off at {asked} output tokens" in res.reason, res.reason
    assert "no JSON object" not in res.reason
    assert repo.get_chapter(db, chapter_id)["state"] == "failed"


# --- segmented translation --------------------------------------------------
def _source(db, store, chapter_id) -> str:
    rev = repo.get_revision(db, int(repo.get_chapter(db, chapter_id)["current_revision"]))
    return store.text_of(rev["extracted_text_path"])


def test_a_long_chapter_is_rendered_in_segments_that_ask_for_one_span_each(db, store, llm, chapter, router):
    """Whole chapter in the prompt, one span in the ask.

    Output length is what makes a translation drift, so the ask gets scoped and the context
    does not: every segment call still carries the entire chapter, and the calls after the
    first carry the English already produced so names and register carry over."""
    from app.pipeline import prompts

    novel_id, chapter_id = chapter
    db.set_setting("translate_chunk_words", 1500)
    router.script(reviewer=[CLEAN_REVIEW])
    res = translate_chapter(db, store, llm, novel_id=novel_id, chapter_id=chapter_id)
    assert res.status == "final", res.reason

    asks = [r["body"]["messages"][-1]["content"] for r in router.requests("translator")]
    assert len(asks) == SEGMENTS
    paragraphs = [p for p in _source(db, store, chapter_id).split("\n\n") if p.strip()]
    for i, body in enumerate(asks):
        missing = [p for p in paragraphs if p not in body]
        assert not missing, f"segment {i + 1} lost {len(missing)} paragraph(s) of the chapter as context"
        # delimiter lines of their own; the closing instruction names them as text too
        assert body.count(f"\n{prompts.SEGMENT_BEGIN}\n") == 1
        assert body.count(f"\n{prompts.SEGMENT_END}\n") == 1
        assert "Translate the paragraphs between" in body
    assert asks[0].index(prompts.SEGMENT_BEGIN) < asks[0].index(prompts.SEGMENT_END)
    assert "already translated in this chapter" not in asks[0], "nothing existed yet on the first ask"
    assert "already translated in this chapter" in asks[1], "the second ask continues, it does not restart"

    # The mock translates only what sits between the markers, so the assembled chapter is
    # one stub block per segment: if the app had asked for the whole chapter each time, the
    # blocks would be identical and the count would be one segment's worth.
    text = store.text_of(repo.get_translation(db, int(res.translation_id))["target_path"])
    blocks = [b for b in text.split("\n\n") if b.strip()]
    assert len(blocks) == SEGMENTS * 6, f"{len(blocks)} paragraphs: segments were not assembled"
    assert len({b.split(":")[0] for b in blocks}) < len(blocks), "paragraph numbering restarted per segment"
    assert res.annotations == SEGMENTS, "each segment annotates its own span"


def test_the_first_segment_is_the_head_of_the_chapter_and_the_markers_are_its_own_lines(
    db, store, llm, chapter, router
):
    from app.pipeline import prompts

    novel_id, chapter_id = chapter
    db.set_setting("translate_chunk_words", 1500)
    router.script(reviewer=[CLEAN_REVIEW])
    translate_chapter(db, store, llm, novel_id=novel_id, chapter_id=chapter_id)
    first = router.requests("translator")[0]["body"]["messages"][-1]["content"]
    head = [p for p in _source(db, store, chapter_id).split("\n\n") if p.strip()][0]
    assert f"{prompts.SEGMENT_BEGIN}\n\n{head}" in first
    assert f"{head}\n\n{prompts.SEGMENT_END}" not in first, "the first span is not the whole chapter"


def test_chunk_words_0_asks_for_the_whole_chapter_in_one_call(db, store, llm, chapter, router):
    """The knob exists because some chapters and some models want one answer. 0 is the old
    behaviour, and it renders exactly the prompt it always did."""
    from app.pipeline import prompts

    novel_id, chapter_id = chapter
    db.set_setting("translate_chunk_words", 0)
    router.script(reviewer=[CLEAN_REVIEW])
    translate_chapter(db, store, llm, novel_id=novel_id, chapter_id=chapter_id)
    asks = [r["body"]["messages"][-1]["content"] for r in router.requests("translator")]
    assert len(asks) == 1
    assert prompts.SEGMENT_BEGIN not in asks[0]
    assert "### source chapter (translate this)" in asks[0]


def test_a_segment_that_comes_back_the_wrong_shape_is_said_out_loud(db, store, llm, chapter, router):
    """The contract is 1:1 paragraphs per segment. When it is not, the chapter reads as
    merged or split prose, and that has to be on the record where the operator will see it
    rather than discovered by counting paragraphs afterwards."""
    from test.mocks import llm_server

    novel_id, chapter_id = chapter
    db.set_setting("translate_chunk_words", 1500)
    router.script(reviewer=[CLEAN_REVIEW])
    original = llm_server.stub_translation
    llm_server.stub_translation = lambda source: original(source).split("\n\n")[0]
    try:
        lines: list[str] = []
        res = translate_chapter(db, store, llm, novel_id=novel_id, chapter_id=chapter_id, log=lines.append)
    finally:
        llm_server.stub_translation = original
    assert res.status in ("final", "stalled"), res.reason
    drift = [m for m in lines if "came back as" in m]
    assert drift, [m for m in lines if "segment" in m]


def test_the_roles_can_run_on_different_models(db, store, llm, chapter, router):
    """The fast model drafts and the thorough one judges, on the same prompt and the same
    budget rule. The chapter log names which model answered, because a log that says
    "translator: 4 000 out" without saying *what* produced it is not evidence."""
    novel_id, chapter_id = chapter
    llm.provider.roles = {"translator": {"model": "fast-draft"}, "reviewer": {"model": "thorough-judge"}}
    router.script(reviewer=[CLEAN_REVIEW])
    lines: list[str] = []
    res = translate_chapter(db, store, llm, novel_id=novel_id, chapter_id=chapter_id, log=lines.append)
    assert res.status == "final", res.reason
    used = {(r["role"], r["model"]) for r in router.requests()}
    assert ("translator", "fast-draft") in used, used
    assert ("reviewer", "thorough-judge") in used, "the review ran on the model named for it"
    assert any("via fast-draft" in m for m in lines), lines
    assert any("via thorough-judge" in m for m in lines), lines


def test_a_code_detected_gender_alternation_is_a_report_not_a_deadlock(db, store, llm, chapter, router):
    """The English-side gender checker is proximity-based, and on a real chapter it reported
    "National Defense Student college: pronouns he×3, it×1" — an institution — and the fixer
    answered each such finding with "false positive from proximity-based detection", made no
    edit, and the chapter stalled with the reviewer saying clean.

    A defect the fixer cannot act on must not be the thing the fix loop has to clear. It is
    recorded, counted and shown; convergence stays the reviewer's call."""
    novel_id, chapter_id = chapter
    repo.upsert_glossary(db, novel_id, term="西稚", target="Xi Zhi", gender="female")
    alternates = (
        "Xi Zhi went to the door. He knocked twice.\n\n"
        "Xi Zhi waited. She heard footsteps inside.\n\n"
        "Xi Zhi left without a word."
    )
    router.script(
        translator=[{"translation": alternates, "annotations": [], "glossary_candidates": []}],
        reviewer=[CLEAN_REVIEW],
    )
    res = translate_chapter(db, store, llm, novel_id=novel_id, chapter_id=chapter_id)
    assert res.status == "final", f"{res.status}: {res.reason}"
    assert res.blocking == 1, "the flag is still counted, the chapter is still readable"

    rows = repo.findings_for(db, int(res.translation_id))
    flagged = [r for r in rows if r["kind"] == "wrong_gender"]
    assert flagged and flagged[0]["severity"] == "blocking"
    assert "translation alternates gender" in flagged[0]["detail"]
    events = db.conn.execute("select type, message from events where novel_id = ?", (novel_id,)).fetchall()
    assert any("translation alternates gender" in (e["message"] or "") for e in events), list(events)
    assert router.requests("fixer") == [], "nothing is spent arguing with a proximity guess"
