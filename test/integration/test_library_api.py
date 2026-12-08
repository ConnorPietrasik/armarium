"""The library over HTTP: what a human sees and edits through the guarded UI API."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import repo


@pytest.fixture
def seeded(ui_client: TestClient, db, novel: int) -> str:
    """Two glossary rows exported into files, as the export step leaves them."""
    ui_client.post(
        f"/api/novels/{novel}/glossary", json={"term": "西稚", "target": "Xi Zhi", "gender": "female"}
    )
    ui_client.post(
        f"/api/novels/{novel}/glossary",
        json={"term": "明野", "target": "Ming Ye", "gender": "male", "notes": "The protagonist."},
    )
    r = ui_client.post(f"/api/novels/{novel}/library/export")
    assert r.status_code == 200, r.text
    return r.json()["path"]


def test_export_writes_files_and_reports_what_it_touched(ui_client: TestClient, novel: int, seeded: str):
    out = ui_client.post(f"/api/novels/{novel}/library/export").json()
    assert (out["created"], out["updated"], out["unchanged"]) == (0, 0, 2), "export is idempotent"
    assert Path(seeded, "cast", "西稚.md").exists() and Path(seeded, "cast", "明野.md").exists()
    assert Path(seeded, "style.md").exists() and Path(seeded, "open-questions.md").exists()


def test_the_library_lists_entries_with_their_digests(ui_client: TestClient, novel: int, seeded: str):
    out = ui_client.get(f"/api/novels/{novel}/library").json()
    assert out["path"] == seeded
    by_term = {e["term"]: e for e in out["entries"]}
    assert set(by_term) == {"西稚", "明野"}
    assert by_term["西稚"]["target"] == "Xi Zhi" and by_term["西稚"]["gender"] == "female"
    assert len(by_term["明野"]["sha256"]) == 64, "the digest is what a later edit is checked against"
    assert out["broken"] == []


def test_an_edit_settles_the_fields_it_touches(ui_client: TestClient, novel: int, seeded: str):
    before = ui_client.get(f"/api/novels/{novel}/library/西稚").json()
    assert before["locked"] == []
    r = ui_client.put(
        f"/api/novels/{novel}/library/西稚",
        json={
            "target": "Xi Zhi (she)",
            "body": "## who\nRoommate. Decided: she.",
            "expect": before["sha256"],
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["locked"] == ["target"], "the name you changed is the name now decided"
    text = Path(seeded, "cast", "西稚.md").read_text(encoding="utf-8")
    assert "Xi Zhi (she)" in text and "Decided: she" in text and "locked: [target]" in text
    events = [e["message"] for e in ui_client.get(f"/api/novels/{novel}").json()["events"]]
    assert any("entry edited" in m and "decided: target" in m for m in events), events

    again = ui_client.put(f"/api/novels/{novel}/library/西稚", json={"gender": "female"})
    assert again.json()["locked"] == ["target", "gender"], "decisions accumulate, they do not replace"


def test_prose_sections_come_back_split_and_can_be_replaced(ui_client: TestClient, novel: int, seeded: str):
    """The API shows a human the same sections an agent is handed, and `slots` means replace."""
    ui_client.put(
        f"/api/novels/{novel}/library/明野", json={"body": "## who\nThe protagonist.\n\n## note\nHe/him."}
    )
    got = ui_client.get(f"/api/novels/{novel}/library/明野").json()
    assert got["sections"] == {"who": "The protagonist.", "note": "He/him."}
    assert got["lockable"] == ["target", "literal", "aliases", "gender", "role", "kind"]

    r = ui_client.put(f"/api/novels/{novel}/library/明野", json={"slots": {"who": "The protagonist, a cat."}})
    assert r.status_code == 200, r.text
    after = ui_client.get(f"/api/novels/{novel}/library/明野").json()
    assert after["sections"]["who"] == "The protagonist, a cat."
    assert after["sections"]["note"] == "He/him.", "replacing one section leaves the human's alone"
    assert after["body"].count("protagonist") == 1, "replaced, not appended"
    assert ui_client.put(f"/api/novels/{novel}/library/明野", json={"slots": "who"}).status_code == 422


def test_a_human_may_still_edit_what_they_decided(ui_client: TestClient, novel: int, seeded: str):
    """The lock stops agents, not the person who set it: this route is reachable only behind the
    edge key and the admins group, so its caller outranks the file."""
    ui_client.put(f"/api/novels/{novel}/library/明野", json={"locked": True})
    r = ui_client.put(f"/api/novels/{novel}/library/明野", json={"body": "He/him. Settled.", "locked": True})
    assert r.status_code == 200, r.text
    assert "Settled" in Path(seeded, "cast", "明野.md").read_text(encoding="utf-8")
    assert ui_client.get(f"/api/novels/{novel}/library/明野").json()["locked"] == ["gender", "target"]

    back = ui_client.put(f"/api/novels/{novel}/library/明野", json={"locked": False})
    assert back.status_code == 200 and back.json()["locked"] == []
    assert ui_client.put(f"/api/novels/{novel}/library/明野", json={"locked": ["genger"]}).status_code == 422


def test_an_edit_based_on_stale_bytes_is_refused_not_merged(ui_client: TestClient, novel: int, seeded: str):
    r = ui_client.put(f"/api/novels/{novel}/library/西稚", json={"target": "Nobody", "expect": "0" * 64})
    assert r.status_code == 409 and "changed since it was read" in r.json()["error"]
    assert "Nobody" not in Path(seeded, "cast", "西稚.md").read_text(encoding="utf-8")


def test_a_new_entry_is_written_and_a_duplicate_is_refused(ui_client: TestClient, novel: int, seeded: str):
    r = ui_client.post(
        f"/api/novels/{novel}/library",
        json={"term": "吴敏", "target": "Wu Min", "gender": "female", "role": "classmate", "body": "Tall."},
    )
    assert r.status_code == 200, r.text
    slug = r.json()["slug"]
    assert Path(seeded, "cast", f"{slug}.md").exists()
    again = ui_client.post(f"/api/novels/{novel}/library", json={"term": "吴敏", "target": "Other"})
    assert again.status_code == 409 and "already exists" in again.json()["error"]
    assert ui_client.get(f"/api/novels/{novel}/library/{slug}").json()["target"] == "Wu Min"


def test_an_entry_needs_a_term_and_an_unknown_slug_is_404(ui_client: TestClient, novel: int, seeded: str):
    assert ui_client.post(f"/api/novels/{novel}/library", json={"target": "X"}).status_code == 422
    assert ui_client.get(f"/api/novels/{novel}/library/nobody").status_code == 404
    assert ui_client.put(f"/api/novels/{novel}/library/nobody", json={"target": "X"}).status_code == 404
    assert ui_client.get("/api/novels/9999/library").status_code == 404


def test_style_and_questions_are_editable_and_nothing_else_is(ui_client: TestClient, novel: int, seeded: str):
    r = ui_client.put(
        f"/api/novels/{novel}/library/text",
        json={"name": "style.md", "text": "# Style\n\nNo contractions.\n"},
    )
    assert r.status_code == 200 and r.json()["ok"] is True
    assert "No contractions" in Path(seeded, "style.md").read_text(encoding="utf-8")
    assert ui_client.get(f"/api/novels/{novel}/library").json()["style"].startswith("# Style")

    # the name is in the body so the app's whitelist is what refuses, not a router failing to
    # match a slashed path — and an entry is never editable through this route, locked or not
    for name in ("cast/西稚.md", "open-questionz.md", "../../etc/passwd", "synopsis/0001.md", ""):
        bad = ui_client.put(f"/api/novels/{novel}/library/text", json={"name": name, "text": "x"})
        assert bad.status_code == 400, f"{name!r} was accepted: {bad.text}"


def test_an_unreadable_entry_is_reported_loudly(ui_client: TestClient, novel: int, seeded: str):
    """A name the system silently stops enforcing is worse than a page that says it is broken."""
    Path(seeded, "cast", "broken.md").write_text("---\ntarget: Orphan\n---\nno term\n", encoding="utf-8")
    out = ui_client.get(f"/api/novels/{novel}/library").json()
    assert len(out["entries"]) == 2 and len(out["broken"]) == 1 and "broken.md" in out["broken"][0]


def test_the_index_and_the_files_stay_agreed(ui_client: TestClient, db, novel: int, seeded: str):
    """PUT writes a file and syncs the row, so a chapter's prompt index cannot enforce a spelling
    the file no longer says."""
    ui_client.put(f"/api/novels/{novel}/library/西稚", json={"target": "Sister Zhi", "gender": "female"})
    row = db.conn.execute(
        "select * from library_index where novel_id = ? and term = '西稚'", (novel,)
    ).fetchone()
    assert row["target"] == "Sister Zhi" and row["locked"] == 1 and row["slug"] == "西稚"


def test_export_survives_a_renamed_novel(ui_client: TestClient, db, novel: int, seeded: str):
    """The recorded path is the truth: renaming the book must not start a second, empty library."""
    db.conn.execute("update novels set title = 'The Landlord Cat' where id = ?", (novel,))
    db.conn.commit()
    out = ui_client.get(f"/api/novels/{novel}/library").json()
    assert out["path"] == seeded and len(out["entries"]) == 2


def test_a_second_surface_form_of_a_name_is_an_alias_not_an_entry(
    ui_client: TestClient, novel: int, seeded: str
):
    """青云宗 and 青云门 are one sect written two ways. Two files means two mention counts and two
    English names in the book — the exact failure the library exists to prevent — so a claimed name
    sends you to the entry that owns it."""
    ok = ui_client.post(
        f"/api/novels/{novel}/library",
        json={"term": "青云宗", "kind": "org", "target": "Qingyun Sect", "aliases": ["青云门"]},
    )
    assert ok.status_code == 200, ok.text
    dup = ui_client.post(
        f"/api/novels/{novel}/library", json={"term": "青云门", "target": "Azure Cloud Sect"}
    )
    assert dup.status_code == 409 and "青云宗.md" in dup.json()["error"]
    steal = ui_client.put(f"/api/novels/{novel}/library/明野", json={"aliases": ["青云门"]})
    assert steal.status_code == 409 and "青云宗" in steal.json()["error"]
    assert not Path(seeded, "cast", "青云门.md").exists()

    same = ui_client.put(f"/api/novels/{novel}/library/青云宗", json={"aliases": ["青云门", "青云派"]})
    assert same.status_code == 200, same.text
    assert "青云派" in ui_client.get(f"/api/novels/{novel}/library/青云宗").json()["aliases"]


def test_a_name_carries_its_kind_and_what_it_means(ui_client: TestClient, novel: int, seeded: str):
    """A sect is not a person without a gender, and a transliterated name costs the reader its
    meaning unless the meaning is written down beside it."""
    ui_client.post(
        f"/api/novels/{novel}/library",
        json={"term": "天材阁", "kind": "org", "target": "Tiancai Pavilion", "literal": "Heavenly Material"},
    )
    got = ui_client.get(f"/api/novels/{novel}/library/天材阁").json()
    assert got["kind"] == "org" and got["literal"] == "Heavenly Material"
    assert got["gender"] == "unknown" and "person" in got["kinds"]
    assert got["locked"] == ["gender", "target"]

    row = ui_client.put(f"/api/novels/{novel}/library/天材阁", json={"literal": "Heavenly Stuff"})
    assert row.status_code == 200, row.text  # a human may rewrite it; the lock covers target and gender
    assert "Heavenly Stuff" in Path(seeded, "cast", "天材阁.md").read_text(encoding="utf-8")

    person = ui_client.put(f"/api/novels/{novel}/library/明野", json={"kind": "person", "gender": "male"})
    assert person.json()["locked"] == ["kind", "gender"], "both fields this edit touched are decided"
    assert ui_client.get(f"/api/novels/{novel}/library/明野").json()["kind"] == "person"


def test_the_reader_can_ask_what_a_pinned_name_means(
    ui_client: TestClient, db, store, novel: int, chapter, seeded: str
):
    """The reading view's hover: the term, the pinned spelling and the literal meaning, longest
    name first so a nested name still wins. Nothing here rewrites a translation."""
    chapter_id, rev_id = chapter
    ui_client.post(
        f"/api/novels/{novel}/library",
        json={"term": "天材阁", "kind": "org", "target": "Tiancai Pavilion", "literal": "Heavenly Material"},
    )
    ui_client.post(
        f"/api/novels/{novel}/library", json={"term": "青云宗", "kind": "org", "target": "Qingyun Sect"}
    )
    text = "He bought a pill at the Tiancai Pavilion, outside the gates of the Qingyun Sect."
    _digest, path = store.put_text("txt", novel, text)
    tid = repo.add_translation(
        db, chapter_id, rev_id, model="m", prompt_version="zh/test", glossary_version=None, target_path=path
    )
    names = ui_client.get(f"/api/translations/{tid}/names").json()["names"]
    assert [n["target"] for n in names] == ["Tiancai Pavilion", "Qingyun Sect"]
    assert names[0]["term"] == "天材阁" and names[0]["literal"] == "Heavenly Material"
    assert names[1]["literal"] == ""
    assert ui_client.get("/api/translations/424242/names").status_code == 404
