"""Translated metadata on the wire: present when stored, null when not yet translated."""

from __future__ import annotations

from app import repo


def _seed(db, novel, chapter):
    novel_id, chapter_id = chapter
    repo.set_novel_meta(db, novel_id, synopsis="这是一个简介。")
    return novel_id, chapter_id


def test_novel_and_chapter_carry_translated_fields(ui_client, db, novel, chapter):
    novel_id, chapter_id = _seed(db, novel, chapter)
    repo.set_metadata_translation(db, novel_id, 0, "title", target_text="Example Book")
    repo.set_metadata_translation(db, novel_id, 0, "synopsis", target_text="A short introduction.")
    repo.set_metadata_translation(db, novel_id, chapter_id, "title", target_text="The First Chapter")

    shelf = ui_client.get("/api/novels").json()
    assert shelf[0]["title_en"] == "Example Book" and shelf[0]["author_en"] is None, "untranslated fields stay null"
    assert shelf[0]["synopsis_en"] == "A short introduction."

    detail = ui_client.get(f"/api/novels/{novel_id}").json()
    assert detail["title_en"] == "Example Book"
    assert detail["chapters"][0]["title_en"] == "The First Chapter"

    one = ui_client.get(f"/api/chapters/{chapter_id}").json()
    assert one["title_en"] == "The First Chapter"
    assert one["title"], "the source title is still there beside the translation"


def test_a_stored_translation_stands_until_a_redo(ui_client, db, novel, chapter):
    novel_id, chapter_id = _seed(db, novel, chapter)
    repo.set_metadata_translation(db, novel_id, 0, "title", target_text="Example Book")
    repo.set_metadata_translation(db, novel_id, 0, "synopsis", target_text="A short introduction.")
    repo.set_metadata_translation(db, novel_id, chapter_id, "title", target_text="The First Chapter")

    # The source changed under a stored translation: it is still shown, until a redo.
    repo.set_novel_meta(db, novel_id, title="改过的书名")

    shelf = ui_client.get("/api/novels").json()
    assert shelf[0]["title_en"] == "Example Book"
    assert shelf[0]["synopsis_en"] == "A short introduction."
    assert ui_client.get(f"/api/novels/{novel_id}").json()["chapters"][0]["title_en"] == "The First Chapter"
    assert ui_client.get(f"/api/chapters/{chapter_id}").json()["title_en"] == "The First Chapter"

    # A bare-number title shows no translation, stored or not.
    repo.upsert_chapter(db, novel_id, number=1, title="第1章", url="https://shape-a.example/read/27965/2.html")
    assert ui_client.get(f"/api/chapters/{chapter_id}").json()["title_en"] is None, "a bare-number title has no translatable part"


def test_untranslated_novel_answers_nulls_not_missing_keys(ui_client, db, novel, chapter):
    novel_id, chapter_id = _seed(db, novel, chapter)
    assert ui_client.get("/api/novels").json()[0]["title_en"] is None
    assert ui_client.get(f"/api/novels/{novel_id}").json()["chapters"][0]["title_en"] is None
    assert ui_client.get(f"/api/chapters/{chapter_id}").json()["title_en"] is None


def test_redo_queues_a_forced_metadata_job(ui_client, db, novel, chapter):
    from app import jobs

    novel_id, _chapter_id = _seed(db, novel, chapter)
    assert ui_client.post(f"/api/novels/{novel_id}/metadata/redo").json() == {"ok": True}
    queued = [j for j in jobs.queue(db, 10) if j["type"] == "metadata" and j["state"] == "ready"]
    assert len(queued) == 1 and queued[0]["payload"] == {"force": True}, "the redo retranslates everything stored"
    assert ui_client.post("/api/novels/999/metadata/redo").status_code == 404


def test_redo_refuses_an_archived_novel(ui_client, db, novel, chapter):
    from app import jobs

    novel_id, _chapter_id = _seed(db, novel, chapter)
    db.write("update novels set archived = 1 where id = ?", (novel_id,))
    assert ui_client.post(f"/api/novels/{novel_id}/metadata/redo").status_code == 409
    assert not [j for j in jobs.queue(db, 10) if j["type"] == "metadata"], "an archived novel gets no job to park"
