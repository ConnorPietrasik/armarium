"""The glossary is the one thing a human overrides, and the rename path is the one place
the app rewrites stored translations. Both have to be exact."""

from __future__ import annotations

import json

from app import jobs, repo
from app.pipeline import glossary

XI, MING = "西稚", "明野"


def seed(db, store, novel, *, target="Xizhi", final=True, number=1):
    """One finished chapter with a translation that names both terms."""
    src = f"{XI}看着{MING}。\n\n{XI}笑了。\n\n> 作者有话要说：{XI}今天很开心。"
    _, txt = store.put_text("txt", novel, src)
    cid, _ = repo.upsert_chapter(db, novel, number=number, title=f"第{number}章")
    rev = repo.add_revision(
        db,
        cid,
        raw_html_path=None,
        extracted_text_path=txt,
        content_hash="a" * 64,
        fetch_metadata={},
        adapter_version="1.0.0",
    )
    repo.set_current_revision(db, cid, rev, content_hash="a" * 64, word_count=len(src))
    body = "Xizhi looked at Ming Ye.\n\nXizhi smiled.\n\n> Author note: Xizhi is happy today."
    _, tpath = store.put_text("translations", novel, body)
    tid = repo.add_translation(
        db, cid, rev, model="radiance", prompt_version="zh/x", glossary_version=1, target_path=tpath
    )
    repo.add_annotations(db, tid, [{"span_start": 0, "span_end": 5, "kind": "name", "note": "protagonist"}])
    repo.set_current_translation(db, cid, tid, {"verdict": "clean"})
    repo.set_chapter_state(db, cid, "final" if final else "stalled")
    repo.upsert_glossary(db, novel, XI, target=target, source="user", locked=True)
    repo.upsert_glossary(db, novel, MING, target="Ming Ye", source="user", locked=True)
    return cid, tid


def current_text(db, store, cid) -> str:
    tid = int(repo.get_chapter(db, cid)["current_translation"])
    return store.text_of(repo.get_translation(db, tid)["target_path"])


def test_rename_re_renders_final_translations_as_a_new_candidate(db, store, novel):
    cid, tid = seed(db, store, novel)
    out = glossary.rename_everywhere(db, store, novel, XI, "Sai", requeue=False)
    text = current_text(db, store, cid)
    assert text.count("Sai") == 3 and "Xizhi" not in text
    assert "Ming Ye" in text, "only the renamed term moved"
    assert out["re_rendered"] == [1] and out["previous_target"] == "Xizhi"
    new_tid = int(repo.get_chapter(db, cid)["current_translation"])
    assert new_tid != tid, "the superseded candidate stays on disk, untouched"
    assert store.text_of(repo.get_translation(db, tid)["target_path"]).count("Xizhi") == 3
    assert repo.get_translation(db, new_tid)["status"] == "final"


def test_rename_updates_the_glossary_entry_and_keeps_the_lock(db, store, novel):
    cid, tid = seed(db, store, novel)
    glossary.rename_everywhere(db, store, novel, XI, "Sai", requeue=False)
    row = {r["term"]: r for r in repo.glossary_rows(db, novel)}[XI]
    assert row["target"] == "Sai" and row["locked"] == 1 and row["source"] == "user"


def test_rename_leaves_non_final_work_to_the_reviewer(db, store, novel):
    cid, tid = seed(db, store, novel, final=False)
    out = glossary.rename_everywhere(db, store, novel, XI, "Sai", requeue=True)
    assert "Xizhi" in current_text(db, store, cid), "a stalled draft is not silently rewritten"
    assert out["requeued"] == [1]
    assert [r["type"] for r in jobs.queue(db, 10)] == ["review"]


def test_rename_requeues_review_without_touching_final_chapters(db, store, novel):
    cid, tid = seed(db, store, novel, final=True, number=1)
    cid2, tid2 = seed(db, store, novel, final=False, number=2)
    out = glossary.rename_everywhere(db, store, novel, XI, "Sai", requeue=True)
    assert out["re_rendered"] == [1] and out["requeued"] == [2]
    types = [r["type"] for r in jobs.queue(db, 10)]
    assert types == ["review"] and jobs.counts(db).get("translate", 0) == 0


def test_annotations_are_re_anchored_when_the_wording_moves(db, store, novel):
    cid, tid = seed(db, store, novel)
    first = repo.annotations_for(db, tid)[0]
    assert (first["span_start"], first["span_end"]) == (0, 5)  # "Xizhi"
    glossary.rename_everywhere(db, store, novel, XI, "Sai", requeue=False)
    new_tid = int(repo.get_chapter(db, cid)["current_translation"])
    after = repo.annotations_for(db, new_tid)[0]
    text = current_text(db, store, cid)
    assert text[after["span_start"] : after["span_end"]] == "Sai", "the note follows the renamed name"
    assert after["note"] == "protagonist"


def test_annotations_survive_when_they_cannot_be_re_anchored(db, store, novel):
    cid, tid = seed(db, store, novel)
    # "Author note" is untouched by the rename: its span must be re-found, not shifted
    old = store.text_of(repo.get_translation(db, tid)["target_path"])
    at = old.find("Author note")
    assert at > 0
    repo.add_annotations(
        db, tid, [{"span_start": at, "span_end": at + len("Author note"), "kind": "idiom", "note": "other"}]
    )
    glossary.rename_everywhere(db, store, novel, XI, "Sai", requeue=False)
    new_tid = int(repo.get_chapter(db, cid)["current_translation"])
    text = current_text(db, store, cid)
    anns = repo.annotations_for(db, new_tid)
    assert len(anns) == 2, "both notes re-anchored onto the re-rendered candidate"
    for a in anns:
        assert 0 <= a["span_start"] < a["span_end"] <= len(text)
        assert text[a["span_start"] : a["span_end"]] in text


def test_unknown_term_is_a_no_op_with_a_report(db, store, novel):
    cid, tid = seed(db, store, novel)
    out = glossary.rename_everywhere(db, store, novel, "不存在的名字", "Nobody", requeue=True)
    assert out["ok"] is False and "no glossary entry" in out["reason"]
    assert current_text(db, store, cid).count("Xizhi") == 3
    assert jobs.counts(db) in ({}, {"ready": 0}) or "review" not in jobs.counts(db)


def test_aliases_are_replaced_too(db, store, novel):
    cid, tid = seed(db, store, novel)
    repo.upsert_glossary(db, novel, XI, target="Xizhi", aliases=["Xi-zhi"], source="user", locked=True)
    db.conn.execute("update translations set target_path = target_path where id = ?", (tid,))
    _, tpath = store.put_text("translations", novel, "Xi-zhi waved at Xizhi.")
    db.conn.execute("update translations set target_path = ? where id = ?", (tpath, tid))
    glossary.rename_everywhere(db, store, novel, XI, "Sai", requeue=False)
    text = current_text(db, store, cid)
    assert "Sai" in text and "Xizhi" not in text and "Xi-zhi" not in text


# --- candidate merging -------------------------------------------------------


def test_locked_entries_are_never_rewritten_by_a_model(db, novel):
    repo.upsert_glossary(db, novel, XI, target="Xizhi", source="user", locked=True)
    out = glossary.merge_candidates(
        db, novel, [{"term": XI, "target": "Sai-chi", "gender": "male"}], 1, source="model: radiance"
    )
    row = {r["term"]: r for r in repo.glossary_rows(db, novel)}[XI]
    assert row["target"] == "Xizhi" and row["gender"] != "male"
    assert out == {"added": 0, "skipped": 1}


def test_new_terms_are_added_with_provenance(db, novel):
    out = glossary.merge_candidates(
        db,
        novel,
        [{"term": MING, "target": "Ming Ye", "gender": "male", "aliases": ["Ming"], "role": "love interest"}],
        4,
        source="model: radiance",
    )
    assert out["added"] == 1
    row = {r["term"]: r for r in repo.glossary_rows(db, novel)}[MING]
    assert row["source"] == "model: radiance" and row["locked"] == 0
    assert json.loads(row["aliases_json"]) == ["Ming"] and row["role"] == "love interest"
    assert any("chapter 4" in str(e["message"]) for e in db.recent_events(10, novel)), (
        "which chapter proposed it"
    )


def test_duplicate_candidates_in_one_batch_are_merged_once(db, novel):
    out = glossary.merge_candidates(
        db, novel, [{"term": MING, "target": "Ming Ye"}, {"term": MING, "target": "Ming-Ye"}], 1
    )
    assert out["added"] == 1 and out["skipped"] == 1
    assert len(repo.glossary_rows(db, novel)) == 1


def test_gender_conflict_moves_the_entry_to_evidence_and_keeps_the_citations(db, novel, chapter):
    from app.pipeline.pronouns import attribute, conflicts

    novel_id, chapter_id = chapter
    repo.upsert_glossary(db, novel_id, XI, target="Xizhi", gender="unknown")
    hits = attribute("西稚看着他。西稚笑了，她很高兴。", glossary.terms_map(db, novel_id))
    cf = conflicts(hits)
    assert cf
    touched = glossary.mark_gender_evidence(db, novel_id, cf, chapter_id)
    assert touched == 1
    row = {r["term"]: r for r in repo.glossary_rows(db, novel_id)}[XI]
    assert row["gender"] == "evidence", "the question stays open, it is not answered by a guess"
    assert row["gender_evidence_chapter"] == chapter_id

    stored = glossary.store_pronoun_evidence(db, novel_id, chapter_id, hits)
    assert stored == len(hits)
    idx = repo.pronoun_index(db, novel_id)
    assert {r["token"] for r in idx} == {"他", "她"} and sum(r["n"] for r in idx) == len(hits)
    assert all(r["glossary_id"] for r in idx), "evidence is attached to the entry, not floating"
