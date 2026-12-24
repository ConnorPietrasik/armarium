"""Code-side checks that do not need a model."""

from __future__ import annotations

from app.pipeline import anomaly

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
    assert {a.severity for a in found} == {anomaly.FLAG}, "index faults flag the novel, they do not park chapters"
    assert anomaly.check_order([(1, "第1章"), (2, "第2章")]) == []


def test_a_different_novel_is_detected():
    found = anomaly.check_identity({"title": "例书", "author": "示例作者"}, {"title": "别的小说", "author": "示例作者"})
    assert [a.kind for a in found] == ["title_changed"]


def test_a_title_that_grew_is_the_same_book():
    """Appending 完结 / (Completed) / a volume marker to the same title is not a swapped novel."""
    assert anomaly.check_identity({"title": "例书"}, {"title": "例书（完结）"}) == []
    assert anomaly.check_identity({"title": "例书 第一卷"}, {"title": "例书"}) == []
    assert [a.kind for a in anomaly.check_identity({"title": "例书"}, {"title": "别的书"})] == ["title_changed"]


def test_an_author_change_is_strict():
    """Titles acquire suffixes; authors do not."""
    found = anomaly.check_identity({"author": "甲"}, {"author": "乙"})
    assert [a.kind for a in found] == ["author_changed"]
    assert anomaly.check_identity({"title": None, "author": None}, {"title": "例书"}) == [], (
        "the first probe of a novel nobody has a title for is not a change"
    )


def test_classify_says_what_the_column_holds():
    assert anomaly.classify(None) is None and anomaly.classify("") is None
    assert anomaly.classify("flagged: title_changed: …") == "flag"
    assert anomaly.classify("anomaly: short_chapter: …") == "park"
    assert anomaly.classify("adapter pipeline: the drafter returned nothing") == "failure"
    assert anomaly.classify("novel site refused: blocked") == "failure", (
        "anything this module did not write is somebody else's reason to clear"
    )


def test_clear_forgets_only_what_anomaly_wrote(db):
    from app import repo

    nid = repo.create_novel(db, "http://127.0.0.1/x", title="例书")

    anomaly.flag_novel(db, nid, [anomaly.Anomaly("missing_numbers", "numbers absent: [7]", anomaly.FLAG)])
    assert anomaly.classify(repo.get_novel(db, nid)["error"]) == "flag"
    assert anomaly.clear(db, nid) is True
    assert repo.get_novel(db, nid)["error"] is None
    assert anomaly.clear(db, nid) is False, "nothing to forget, and it says so"

    repo.set_novel_state(db, nid, "blocked", error="the site blocked us")
    assert anomaly.clear(db, nid) is False, "a blocked site is a human's to unblock"
    assert "blocked us" in repo.get_novel(db, nid)["error"]

    anomaly.flag_novel(db, nid, [anomaly.Anomaly("missing_numbers", "numbers absent: [7]", anomaly.FLAG)])
    assert "blocked us" in repo.get_novel(db, nid)["error"], "a site quirk must not paper over the reason a novel is waiting for a person"
    logged = "\n".join(str(r["message"]) for r in db.recent_events(20, nid))
    assert "missing_numbers" in logged, "and it is still in the log the UI reads"


def test_ingest_does_not_park_a_chapter_that_mentions_only_some_known_names(db, store, novel):
    # The cast is cumulative; a chapter features whoever is in it, not the whole cast.
    from app import jobs, repo
    from app.ingest import ScrapePayload
    from app.ingest import apply as ingest_apply
    from app.library import index as lib_index
    from app.library.entries import Entry

    for i in range(10):
        entry = Entry(term=f"名字{i}", kind="person")
        lib_index.sync(db, novel, entry, digest="0" * 64, path=entry.slug + ".md")
    # Only 名字0 appears: 1 of 10 known names, below the old coverage floor.
    text = "名字0走进山里，看见一条小河，坐在石头上休息。" * 12
    out = ingest_apply(
        db,
        store,
        ScrapePayload(novel_id=novel, chapters=[{"number": 1, "title": "第1章", "url": "u1", "text": text}]),
    )
    assert out["parked"] == 0 and out["anomalies"] == []
    chapter_id = repo.chapters_in_order(db, novel)[0]["id"]
    assert repo.get_chapter(db, chapter_id)["state"] == "extracted"
    assert any(j["type"] == "translate" and j["chapter_id"] == chapter_id for j in jobs.queue(db, 10))
    assert repo.get_novel(db, novel)["error"] is None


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
