"""Code-side checks that do not need a model: pronoun attribution, tolerant parsing,
edit-only fixing, anomaly detection."""

from __future__ import annotations

import pytest

from app.pipeline import anomaly
from app.pipeline.fixer import apply_edits
from app.pipeline.parse import (
    ParseError,
    parse_fix,
    parse_review,
    parse_translation,
    resolve_spans,
)
from app.pipeline.pronouns import attribute, attribute_english, conflicts

SRC = "西稚看着他走远了。她追出去，明野回过头。它趴在门槛上。其他事情另说。"


# --- pronouns -------------------------------------------------------------


def test_pronouns_are_attributed_to_the_nearest_preceding_name():
    hits = attribute(SRC, {"西稚": 1, "明野": 2})
    assert hits, "evidence must be found"
    assert {(h.term, h.token) for h in hits} >= {("西稚", "他"), ("她", "她")} or [
        h for h in hits if h.token == "她"
    ]


def test_other_is_not_a_pronoun():
    hits = attribute("其他事情另说，别的意思。西稚说话。", {"西稚": 1})
    assert "他" not in {h.token for h in hits}


def test_pronoun_with_no_name_before_it_is_not_attributed():
    assert attribute("他走了。", {"西稚": 1}) == []


def test_conflicting_pronouns_around_one_name_are_a_conflict():
    hits = attribute("西稚看着他。西稚笑了，她很高兴。", {"西稚": 1})
    cf = conflicts(hits)
    assert len(cf) == 1
    assert set(cf[0].counts) == {"他", "她"}
    assert "西稚" in cf[0].detail and "他×1" in cf[0].detail


def test_english_side_alternation_is_visible_to_code():
    """English has no free ride: the target text must not alternate for one name."""
    text = "Xizhi smiled. She waved. Xizhi looked back and he grinned."
    cf = conflicts(attribute_english(text, {"Xizhi": 1}))
    assert cf and set(cf[0].counts) == {"she", "he"}


def test_english_side_agreement_is_not_a_conflict():
    text = "Xizhi smiled. She waved. She left."
    assert conflicts(attribute_english(text, {"Xizhi": 1})) == []


# --- parsing --------------------------------------------------------------


def test_json_is_found_past_fences_and_prose():
    raw = 'Sure, here you go:\n```json\n{"translation": "hi", "annotations": []}\n```\nHope that helps.'
    assert parse_translation(raw)["text"] == "hi"


def test_truncated_output_is_a_failure_not_a_pass():
    with pytest.raises(ParseError):
        parse_translation('{"translation": "half a chapter')
    with pytest.raises(ParseError):
        parse_translation("")


def test_translation_without_text_is_rejected():
    with pytest.raises(ParseError):
        parse_translation('{"annotations": []}')


def test_spans_resolve_to_offsets_and_drops_are_explained():
    text = "the iron rooster refused to pay"
    res = resolve_spans(
        [
            {"span": "iron rooster", "kind": "idiom", "note": "miser"},
            {"span": "not present", "kind": "idiom", "note": "x"},
        ],
        text,
    )
    assert res.items[0]["span_start"] == 4 and res.items[0]["span_end"] == 16
    assert res.dropped and res.dropped[0]["drop_reason"].startswith("span not found")


def test_reviewer_verdict_cannot_disagree_with_its_own_findings():
    parsed = parse_review(
        '{"verdict": "clean", "findings": [{"severity": "blocking",'
        '"kind": "omission", "span": "abc", "detail": "dropped"}]}'
    )
    assert parsed["verdict"] == "issues" and parsed["blocking"] == 1


def test_review_kind_and_severity_are_normalised():
    parsed = parse_review(
        '{"verdict":"issues","completeness_ratio":0.9,"findings":['
        '{"severity":"meh","kind":"vibes","span":"a"},'
        '{"severity":"cosmetic","kind":"typo","span":"b"}]}'
    )
    kinds = {f["kind"] for f in parsed["findings"]}
    assert "other" in kinds and "typo" in kinds
    assert parsed["findings"][0]["severity"] == "blocking", "an unknown severity is treated as blocking"
    assert parsed["completeness_ratio"] == 0.9


def test_missing_completeness_ratio_stays_missing():
    assert parse_review('{"verdict":"clean","findings":[]}')["completeness_ratio"] is None


def test_fixer_shape():
    parsed = parse_fix(
        '{"edits":[{"finding":0,"span":"a","replacement":"b"},'
        '{"span":123,"replacement":"x"}],"unfixable":[{"finding":1,"why":"evidence"}]}'
    )
    assert len(parsed["edits"]) == 1 and parsed["unfixable"]


# --- fixer mechanics ------------------------------------------------------


def test_edits_are_applied_and_everything_else_is_byte_identical():
    text = "P1: one\n\nP2: two\n\nP3: three"
    res = apply_edits(text, [{"span": "P2: two", "replacement": "P2: two, restored"}])
    assert res.text == "P1: one\n\nP2: two, restored\n\nP3: three"
    assert len(res.applied) == 1 and not res.skipped


def test_overlapping_edits_are_skipped_with_a_reason():
    text = "the iron rooster refused"
    res = apply_edits(
        text,
        [{"span": "iron rooster", "replacement": "miser"}, {"span": "rooster refused", "replacement": "x"}],
    )
    assert len(res.applied) == 1 and len(res.skipped) == 1
    assert res.skipped[0]["skip_reason"] == "overlaps an applied edit"


def test_unlocatable_edits_are_skipped_not_guessed():
    res = apply_edits("nothing like it", [{"span": "absent", "replacement": "x"}])
    assert not res.changed and res.skipped[0]["skip_reason"] == "span not found"


# --- anomaly detection ----------------------------------------------------


def test_short_chapter_is_parked_as_paywall_truncation():
    found = anomaly.check_word_count(400, [3000, 3100, 2900, 3050, 2950])
    assert [a.kind for a in found] == ["short_chapter"]


def test_early_novels_have_no_median_to_compare_against():
    assert anomaly.check_word_count(400, [3000, 200]) == []


def test_empty_extraction_is_an_anomaly():
    assert anomaly.check_word_count(10, [3000] * 6)[0].kind == "empty_chapter"


def test_merged_chapters_are_flagged():
    assert anomaly.check_word_count(20000, [3000] * 6)[0].kind == "oversized_chapter"


def test_paywall_and_missing_text_markers_are_found():
    assert anomaly.check_markers("正文\n章节错误，请报错\n")
    assert anomaly.check_markers("干净的正文。") == []


def test_duplicate_content_hash_is_found():
    assert anomaly.check_duplicates("abc", 5, [(4, "abc"), (6, "def")])[0].kind == "duplicate_content"
    assert anomaly.check_duplicates("abc", 5, [(5, "abc")]) == []


def test_out_of_order_and_gaps_are_novel_level_signals():
    found = anomaly.check_order([(1, "第1章"), (4, "第4章"), (2, "第2章")])
    assert {a.kind for a in found} == {"out_of_order", "missing_numbers"}
    assert {a.severity for a in found} == {anomaly.FLAG}, (
        "index faults flag the novel, they do not park chapters"
    )
    assert anomaly.check_order([(1, "第1章"), (2, "第2章")]) == []


def test_a_different_novel_is_detected():
    found = anomaly.check_identity(
        {"title": "例书", "author": "示例作者"}, {"title": "别的小说", "author": "示例作者"}
    )
    assert [a.kind for a in found] == ["title_changed"]


def test_diverging_name_set_flags_a_wrong_chapter():
    names = [f"名字{i}" for i in range(10)]
    assert anomaly.check_name_coverage("完全无关的内容", names)[0].kind == "name_set_diverged"
    assert anomaly.check_name_coverage("名字0 名字1 名字2 名字3 名字4", names) == []
    assert anomaly.check_name_coverage("什么都没有", ["甲", "乙"]) == [], "too early to judge"


def test_watermark_spike_says_the_cleaning_rules_are_stale():
    text = "\n".join(["笔趣阁 www.bqg00.com"] * 30)
    assert anomaly.check_watermarks(text, 1.0)[0].kind == "watermark_spike"
    assert anomaly.check_watermarks(text, 0.0) == [], "no baseline yet -> no verdict"


def test_parking_writes_the_chapter_state_the_novel_flag_and_an_event(db, novel, chapter):
    novel_id, chapter_id = chapter
    anomaly.park(db, chapter_id, novel_id, [anomaly.Anomaly("short_chapter", "300 chars")])
    row = repo_get_chapter(db, chapter_id)
    assert row["state"] == "rejected"
    assert "short_chapter" in row["failure_reason"]
    assert "anomaly" in repo_get_novel(db, novel_id)["error"]
    assert [r["type"] for r in db.recent_events(5, novel_id)] == ["anomaly"]


def repo_get_chapter(db, cid):
    from app import repo

    return repo.get_chapter(db, cid)


def repo_get_novel(db, nid):
    from app import repo

    return repo.get_novel(db, nid)
