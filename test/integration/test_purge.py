"""Purging a novel: the one act that destroys stored bytes, so every guard on it is tested here."""

from __future__ import annotations

import pytest

from app import jobs, purge, repo
from app.library.layout import root_beside
from app.store import Store


def _run(db, novel_id, chapter_id, job_id, state="done"):
    db.write(
        "insert or replace into agent_runs(job_id, role, novel_id, chapter_id, state, dispatched_at)"
        " values(?,?,?,?,?,?)",
        (job_id, "translator", novel_id, chapter_id, state, 1.0),
    )


@pytest.fixture
def filled(db, store, chapter):
    """A novel with a chapter, stored raw + text, a library directory and one agent run."""
    novel_id, chapter_id = chapter
    _run(db, novel_id, chapter_id, "0" * 40)
    lib = root_beside(store.root) / f"{novel_id}-novel"
    (lib / "cast").mkdir(parents=True, exist_ok=True)
    (lib / "cast" / "xizhi.md").write_text("---\ntarget: Xizhi\n---\n\n## who\nher\n", encoding="utf-8")
    db.conn.execute("update novels set library_path = ? where id = ?", (str(lib), novel_id))
    db.conn.commit()
    return {"novel_id": novel_id, "chapter_id": chapter_id, "library": lib}


def _novel_dirs(store: Store, novel_id: int) -> list:
    return sorted(d.relative_to(store.root).as_posix() for d in store.root.glob(f"*/{novel_id}"))


# --- the refusals -----------------------------------------------------------


def test_a_novel_on_the_shelf_cannot_be_purged(ui_client, db, store, filled):
    """The archive is what makes a delete button safe to leave in the interface."""
    novel_id = filled["novel_id"]
    assert (store.root / "raw" / str(novel_id)).is_dir(), "the fixture really stored something"
    out = ui_client.delete(f"/api/novels/{novel_id}")
    assert out.status_code == 409
    assert "archive" in out.json()["error"]
    assert (store.root / "raw" / str(novel_id)).is_dir(), "and the refusal took nothing back"
    assert repo.get_novel(db, novel_id) is not None


def test_a_purge_refuses_while_work_is_in_flight(ui_client, db, store, filled):
    """Rows a worker is about to write into cannot be deleted underneath it."""
    novel_id = filled["novel_id"]
    ui_client.post(f"/api/novels/{novel_id}/archive", json={"archived": True})

    jobs.enqueue(db, "translate", novel_id=novel_id, chapter_id=filled["chapter_id"])
    claimed = jobs.claim(db, "worker-one")
    assert claimed is not None

    out = ui_client.delete(f"/api/novels/{novel_id}")
    assert out.status_code == 409 and "in flight" in out.json()["error"]
    assert repo.get_novel(db, novel_id) is not None, "a refusal changes nothing"

    jobs.finish(db, int(claimed.id), ok=False, error="parked for the test", park=True)
    db.write(
        "insert into agent_runs(job_id, role, novel_id, state, dispatched_at) values(?,?,?,?,?)",
        ("1" * 40, "translator", novel_id, "dispatched", 1.0),
    )
    out = ui_client.delete(f"/api/novels/{novel_id}")
    assert out.status_code == 409 and "agent run" in out.json()["error"]


def test_purge_names_the_novel_that_is_not_there(ui_client, db):
    assert ui_client.delete("/api/novels/4242").status_code == 404
    assert ui_client.get("/api/novels/4242/space").status_code == 404


# --- the deletion -----------------------------------------------------------


def test_purging_reclaims_everything_the_novel_owned(ui_client, db, store, filled):
    novel_id = filled["novel_id"]
    ui_client.post(f"/api/novels/{novel_id}/archive", json={"archived": True})
    before = ui_client.get(f"/api/novels/{novel_id}/space").json()
    assert before["bytes"] > 0 and before["chapters"] == 1 and before["library_files"] == 1

    out = ui_client.delete(f"/api/novels/{novel_id}")
    assert out.status_code == 200, out.text
    after = out.json()
    assert after["bytes"] == before["bytes"], "the number in the dialog is the number that came back"
    assert after["chapters"] == 1 and after["agent_runs"] == 1

    assert repo.get_novel(db, novel_id) is None
    assert ui_client.get(f"/api/novels/{novel_id}").status_code == 404
    for kind in ("raw", "txt", "translations", "bulk", "model_output"):
        assert not (store.root / kind / str(novel_id)).exists(), f"{kind} survived the purge"
    assert not filled["library"].exists(), "the novel's library directory went with it"
    assert db.conn.execute("select count(*) from agent_runs where novel_id = ?", (novel_id,)).fetchone()[0] == 0
    assert db.conn.execute("select count(*) from chapters where novel_id = ?", (novel_id,)).fetchone()[0] == 0
    assert _novel_dirs(store, novel_id) == [], f"some kind survived: {_novel_dirs(store, novel_id)}"
    assert any("purged novel" in e["message"] for e in db.recent_events(20)), "and the event says so"
    assert db.conn.execute("select novel_id from events where type = 'purge'").fetchone()[0] is None


def test_purging_leaves_alone_what_the_novel_does_not_own(ui_client, db, store, filled):
    """The interesting failure of a delete is that it succeeds too widely."""
    novel_id = filled["novel_id"]
    other = repo.create_novel(db, "https://shape-a.example/read/11111/", title="another book")
    _digest, other_raw = store.put_raw(other, b"<div>somebody else's book</div>")

    _ad, adapter_path = store.put_text("adapters", novel_id, "class Site:\n    site_id = 'shape-a'\n")
    db.write(
        "insert into adapters(site_id, adapter_version, hosts_json, state, source, created_at, diff_path)"
        " values(?,?,?,?,?,?,?)",
        ("shape-a", "1.0.0", "[]", "active", "agent", 1.0, adapter_path),
    )
    repo.note_site_contact(db, "shape-a.example")
    repo.allowlist_add(db, "shape-a.example")

    ui_client.post(f"/api/novels/{novel_id}/archive", json={"archived": True})
    out = ui_client.delete(f"/api/novels/{novel_id}")
    assert out.status_code == 200, out.text

    assert store.read_bytes(other_raw, gzipped=True).startswith(b"<div>somebody else")
    assert (store.root / "adapters" / str(novel_id)).is_dir(), (
        "an adapter is site knowledge: the table has no novel column and every novel on that host uses it"
    )
    assert db.conn.execute("select count(*) from adapters").fetchone()[0] == 1
    assert db.conn.execute("select count(*) from site_contacts").fetchone()[0] == 1
    assert db.conn.execute("select count(*) from allowlist").fetchone()[0] == 1
    assert repo.get_novel(db, other) is not None


def test_the_library_directory_of_another_novel_is_never_in_range(db, store, filled):
    """`library_path` comes out of a database row, and a row that lies must not become an `rmtree`."""
    novel_id = filled["novel_id"]
    other = repo.create_novel(db, "https://shape-a.example/read/11111/", title="another book")
    assert other != novel_id
    base = root_beside(store.root)
    neighbour = base / f"{other}-another-book"
    (neighbour / "cast").mkdir(parents=True, exist_ok=True)
    (neighbour / "style.md").write_text("house voice\n", encoding="utf-8")
    db.conn.execute("update novels set library_path = ? where id = ?", (str(neighbour), novel_id))
    db.conn.commit()

    out = purge.space(db, store, novel_id, library_base=base)
    assert out["library_files"] == 0, "a directory that is not this novel's is not even counted"

    repo.set_novel_archived(db, novel_id, True)
    result = purge.purge_novel(db, store, novel_id, library_base=base)
    assert result.library_files == 0 and repo.get_novel(db, novel_id) is None
    assert neighbour.is_dir() and (neighbour / "style.md").is_file(), "the neighbour's cards survive"
    assert base.is_dir(), "and neither the guard nor the purge touches the library root"


def test_purging_a_novel_with_nothing_stored_still_clears_the_rows(ui_client, db, store):
    """A novel added and never scraped is the common case on a laptop, and it must still be deletable."""
    novel_id = repo.create_novel(db, "https://shape-a.example/read/00000/", title="empty")
    ui_client.post(f"/api/novels/{novel_id}/archive", json={"archived": True})
    assert ui_client.get(f"/api/novels/{novel_id}/space").json()["bytes"] == 0
    out = ui_client.delete(f"/api/novels/{novel_id}")
    assert out.status_code == 200 and out.json()["bytes"] == 0
    assert repo.get_novel(db, novel_id) is None


# --- the store's own refuse -----------------------------------------------


def test_the_store_refuses_to_be_told_to_purge_everything(tmp_path):
    """`rmtree(store/raw/2)` is one bad argument away from `rmtree(store/raw)`."""
    s = Store.open(tmp_path / "store")
    s.put_raw(7, b"<p>seven</p>")
    for bad in (0, -1, "7", None, True):
        with pytest.raises(ValueError):
            s.purge_novel(bad)
    with pytest.raises(ValueError):
        s.purge_novel(7, kinds=("adapters",))
    assert (s.root / "raw" / "7").is_dir()

    out = s.purge_novel(7)
    assert out["bytes"] > 0 and not (s.root / "raw" / "7").exists()
