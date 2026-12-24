"""Retranslate from source over the guarded API: the operator's door for a book that starts over."""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from app import repo
from app.library.layout import dir_name, root_beside


def test_retranslate_wipes_the_book_and_requeues_from_the_source(ui_client: TestClient, db, store, seeded):
    novel_id = seeded["novel_id"]
    r = ui_client.post(f"/api/novels/{novel_id}/retranslate")
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["ok"] is True and out["novel_id"] == novel_id
    assert out["chapters"] == 1 and out["queued"] == 1
    assert out["translations"] == 1 and out["runs"] == 0
    assert out["state"] == "scraping"
    assert any("scraped source" in line for line in out["kept"]), out["kept"]

    chapter_id = seeded["chapter_id"]
    row = repo.get_chapter(db, chapter_id)
    assert row["state"] == "extracted" and row["current_translation"] is None
    assert row["current_revision"] is not None, "the source revision is what the act exists to keep"
    assert db.conn.execute("select count(*) n from translations").fetchone()["n"] == 0

    # The library is the fresh seed, not the book's old voice.
    lib = root_beside(store.root) / dir_name(novel_id, str(repo.get_novel(db, novel_id)["title"] or ""))
    style = (lib / "style.md").read_text(encoding="utf-8")
    assert "Persons are transliterated" in style
    assert not (lib / "cast" / "西稚.md").exists()
    assert ui_client.get(f"/api/novels/{novel_id}/library").json()["entries"] == []

    queued = [
        dict(r) for r in db.conn.execute("select * from jobs where novel_id = ? and state = 'ready' and type = 'translate'", (novel_id,))
    ]
    assert len(queued) == 1 and queued[0]["chapter_id"] == chapter_id
    assert int(json.loads(queued[0]["payload_json"])["revision"]) == int(row["current_revision"])

    # The scraped source is still there, readable as text/plain.
    rev = repo.get_revision(db, int(row["current_revision"]))
    assert store.text_of(rev["extracted_text_path"]), "the extracted text survived the wipe"


def test_retranslate_refuses_an_archived_novel(ui_client: TestClient, db, seeded):
    repo.set_novel_archived(db, seeded["novel_id"], True)
    r = ui_client.post(f"/api/novels/{seeded['novel_id']}/retranslate")
    assert r.status_code == 409 and "archived" in r.json()["error"], r.text
    assert repo.get_chapter(db, seeded["chapter_id"])["state"] == "final", "nothing moved before the refusal"


def test_retranslate_is_a_404_without_a_novel(ui_client: TestClient):
    assert ui_client.post("/api/novels/9999/retranslate").status_code == 404


def test_retranslate_refuses_a_run_that_is_still_in_flight(ui_client: TestClient, db, seeded):
    db.write(
        "insert into agent_runs(job_id, role, novel_id, state, dispatched_at) values(?,?,?,?,?)",
        ("f" * 16, "translator", seeded["novel_id"], "dispatched", 1.0),
    )
    r = ui_client.post(f"/api/novels/{seeded['novel_id']}/retranslate")
    assert r.status_code == 409 and "dispatched" in r.json()["error"], r.text
    assert repo.get_chapter(db, seeded["chapter_id"])["state"] == "final", "nothing moved before the refusal"


def test_retranslate_refuses_a_claimed_job(ui_client: TestClient, db, seeded):
    novel_id = seeded["novel_id"]
    assert db.conn.execute("select count(*) n from jobs where novel_id = ?", (novel_id,)).fetchone()["n"] >= 1
    db.write("update jobs set state = 'claimed', claimed_by = 'test' where novel_id = ?", (novel_id,))
    r = ui_client.post(f"/api/novels/{novel_id}/retranslate")
    assert r.status_code == 409 and "claimed" in r.json()["error"], r.text
