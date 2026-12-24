"""Retranslating a novel from its scraped source: what goes, what stays, and what re-queues."""

from __future__ import annotations

import json

import pytest

from app import jobs, repo
from app.env import Config
from app.library import index as lib_index
from app.library.entries import Entry, write
from app.library.layout import for_novel, root_beside
from app.retranslate import RetranslateError, retranslate_novel


@pytest.fixture
def scene(db, store, novel, chapter) -> dict:
    """A novel mid-translation: two extracted chapters, one final translation with findings and
    annotations, a hand-written library, one agent run, one metadata translation, a queued job."""
    novel_id, chapter_id = chapter
    revision_id = int(repo.get_chapter(db, chapter_id)["current_revision"])
    rev = repo.get_revision(db, revision_id)

    ch2, _ = repo.upsert_chapter(db, novel_id, number=2, title="第二章", url="u2")
    rev2 = repo.add_revision(
        db,
        ch2,
        raw_html_path=rev["raw_html_path"],
        extracted_text_path=rev["extracted_text_path"],
        content_hash="deadbeef" * 8,
        fetch_metadata={"adapter": "shape_a@1.0.0"},
        adapter_version="1.0.0",
    )
    repo.set_current_revision(db, ch2, rev2, content_hash="deadbeef" * 8, word_count=42)
    repo.set_chapter_state(db, ch2, "extracted")

    _digest, target = store.put_text("translations", novel_id, "Xi Zhi looked up.\n")
    tid = repo.add_translation(db, chapter_id, revision_id, model="m", prompt_version="agent:000000000000", target_path=target)
    repo.add_annotations(db, tid, [{"kind": "idiom", "span_start": 0, "span_end": 4, "note": "a fixed phrase"}])
    repo.add_findings(db, tid, 1, [{"severity": "cosmetic", "kind": "register", "detail": "¶3: flattened"}])
    repo.set_translation_status(db, tid, "final", {"verdict": "clean", "findings": []})
    repo.set_current_translation(db, chapter_id, tid)
    repo.set_chapter_state(db, chapter_id, "final")

    store.put_text("agent_jobs", novel_id, "the job directory", ext="json")
    store.put_text("agent_events", novel_id, "pi events", ext="jsonl")
    store.put_text("model_output", novel_id, "the draft as written", ext="md")
    db.write(
        "insert into agent_runs(job_id, role, novel_id, chapter_id, revision_id, state, translation_id,"
        " dispatched_at) values(?,?,?,?,?,?,?,?)",
        ("0" * 16, "translator", novel_id, chapter_id, revision_id, "done", tid, 1.0),
    )
    repo.set_metadata_translation(db, novel_id, 0, "title", target_text="An Example Book")

    lib = for_novel(Config(db_path=str(db.path), store_root=str(store.root)), novel_id, title="例书")
    lib.ensure()
    lib.write_text("style.md", "# Style\n\nA house rule the operator wrote.\n")
    lib.write_text("open-questions.md", "# Open questions\n\n- who is the master?\n")
    entry = Entry(term="西稚", kind="person", target="Xi Zhi", gender="female", locked=("target",))
    digest = write(lib.entry_path(entry.slug), entry)
    lib_index.sync(db, novel_id, entry, digest=digest, path=str(lib.entry_path(entry.slug)))
    repo.set_novel_library(db, novel_id, str(lib.root))
    jobs.enqueue(db, "translate", novel_id=novel_id, chapter_id=ch2)
    repo.set_novel_state(db, novel_id, "translating")
    return {"novel_id": novel_id, "chapter_id": chapter_id, "ch2": ch2, "tid": int(tid), "lib": lib}


def test_retranslate_wipes_the_derived_and_keeps_the_source(db, store, scene):
    out = retranslate_novel(db, store, scene["novel_id"], library_base=root_beside(store.root))

    assert out["ok"] is True and out["state"] == "scraping"
    assert out["chapters"] == 2 and out["queued"] == 2, "every chapter with stored source is re-queued"
    assert out["translations"] == 1 and out["runs"] == 1
    assert out["store_files"] == 4, "translation, job directory, events, model output"

    for chapter_id in (scene["chapter_id"], scene["ch2"]):
        row = repo.get_chapter(db, chapter_id)
        assert row["state"] == "extracted" and row["current_translation"] is None
        assert row["current_revision"] is not None, "the revision is the source: it stays"
    assert db.conn.execute("select count(*) n from translations").fetchone()["n"] == 0
    assert db.conn.execute("select count(*) n from annotations").fetchone()["n"] == 0
    assert db.conn.execute("select count(*) n from review_findings").fetchone()["n"] == 0
    assert db.conn.execute("select count(*) n from agent_runs").fetchone()["n"] == 0
    assert db.conn.execute("select count(*) n from library_index").fetchone()["n"] == 0
    assert db.conn.execute("select count(*) n from metadata_translations").fetchone()["n"] == 0

    gone = store.novel_space(scene["novel_id"], kinds=("translations", "agent_jobs", "agent_events", "model_output"))
    assert gone["files"] == 0 and gone["bytes"] == 0
    kept = store.novel_space(scene["novel_id"], kinds=("raw", "txt", "bulk"))
    assert kept["files"] >= 2, "the scraped source is what the act exists to keep"

    lib = scene["lib"]
    assert not (lib.cast_dir / "西稚.md").exists(), "the hand-written card goes with the library"
    style = lib.style_path.read_text(encoding="utf-8")
    assert "A house rule the operator wrote" not in style
    assert "Persons are transliterated" in style, "style.md is re-seeded, which is the point of the act"
    questions = lib.questions_path.read_text(encoding="utf-8")
    assert "who is the master?" not in questions

    queued = [
        dict(r)
        for r in db.conn.execute("select * from jobs where novel_id = ? and state = 'ready' order by chapter_id", (scene["novel_id"],))
    ]
    assert sorted(j["chapter_id"] for j in queued if j["type"] == "translate") == sorted((scene["chapter_id"], scene["ch2"]))
    revisions = {int(json.loads(j["payload_json"])["revision"]) for j in queued if j["type"] == "translate"}
    assert revisions == {int(repo.get_chapter(db, c)["current_revision"]) for c in (scene["chapter_id"], scene["ch2"])}

    # The English title/synopsis went with the translations, and a 完结 novel never polls again:
    # the act re-queues the metadata, so nothing about the book stays in the source language
    # until a human finds the Redo button.
    assert out["metadata_queued"] is True
    meta = [
        dict(r)
        for r in db.conn.execute("select * from jobs where novel_id = ? and type = 'metadata' and state = 'ready'", (scene["novel_id"],))
    ]
    assert len(meta) == 1 and json.loads(meta[0]["payload_json"])["force"] is True, meta

    events = [r["message"] for r in db.conn.execute("select message from events where type = 'retranslate'")]
    assert any("2 chapter(s) back to extracted" in m for m in events), events


def test_retranslate_starts_fresh_from_a_held_novel(db, store, scene):
    """A fresh start, not a step over a decision: `paused` and `blocked` go with the rest,
    the error and progress are cleared, and the re-queued work is claimable at once."""
    for held in ("paused", "blocked"):
        repo.set_novel_state(db, scene["novel_id"], held, error="waiting on the operator", progress="stuck")
        db.write("update novels set last_poll = ? where id = ?", (1.0, scene["novel_id"]))
        out = retranslate_novel(db, store, scene["novel_id"], library_base=root_beside(store.root))
        row = repo.get_novel(db, scene["novel_id"])
        assert out["state"] == "scraping" and row["state"] == "scraping", held
        assert row["error"] is None and row["progress"] is None and row["last_poll"] is None, held
        assert repo.get_chapter(db, scene["chapter_id"])["state"] == "extracted"
        assert out["queued"] == 2, held
        assert jobs.claim(db, "w", ("translate",)) is not None, f"{held} work is claimable after the reset"
        db.write("update jobs set state = 'done' where novel_id = ?", (scene["novel_id"],))


def test_retranslate_refuses_work_in_flight(db, store, scene):
    db.write("update jobs set state = 'claimed', claimed_by = 'test' where novel_id = ?", (scene["novel_id"],))
    with pytest.raises(RetranslateError) as e:
        retranslate_novel(db, store, scene["novel_id"], library_base=root_beside(store.root))
    assert e.value.status == 409 and "claimed" in e.value.message
    assert repo.get_chapter(db, scene["chapter_id"])["state"] == "final", "nothing moved before the refusal"

    db.write("update jobs set state = 'ready', claimed_by = null where novel_id = ?", (scene["novel_id"],))
    db.write("update agent_runs set state = 'dispatched' where novel_id = ?", (scene["novel_id"],))
    with pytest.raises(RetranslateError) as e:
        retranslate_novel(db, store, scene["novel_id"], library_base=root_beside(store.root))
    assert e.value.status == 409 and "dispatched" in e.value.message


def test_retranslate_requeues_owed_scrape_and_adapter_jobs_fresh(db, store, scene):
    """Owed work comes back ready, however it ended: a parked scrape after a block is a
    fresh attempt, a failed adapter draft is re-queued, and neither keeps its old
    attempts or delay. A scrape for chapters already stored is not re-queued — that
    would be re-scraping."""
    novel_id = scene["novel_id"]
    jobs.enqueue(db, "scrape", novel_id=novel_id, payload={"url": "https://shape-a.example/", "mode": "chapters", "chapters": [3]})
    db.write("update jobs set state = 'parked', attempts = 3, last_error = 'dispatch: 409 blocked' where type = 'scrape'", ())
    repo.set_novel_state(db, novel_id, "blocked", error="dispatch: 409 blocked")
    jobs.enqueue(db, "adapter_draft", novel_id=novel_id, payload={"url": "https://shape-a.example/", "round": 1})
    db.write("update jobs set state = 'failed', attempts = 2 where type = 'adapter_draft'", ())
    jobs.enqueue(db, "scrape", novel_id=novel_id, payload={"url": "https://shape-a.example/", "mode": "chapters", "chapters": [1, 2]})
    out = retranslate_novel(db, store, novel_id, library_base=root_beside(store.root))
    assert out["queued"] == 2, "the two stored chapters are re-queued as before"
    assert repo.get_novel(db, novel_id)["state"] == "drafting", "an adapter job still owns the novel"
    fresh = {r["type"]: dict(r) for r in db.conn.execute("select * from jobs where novel_id = ? and state = 'ready'", (novel_id,))}
    assert json.loads(fresh["scrape"]["payload_json"]) == {"url": "https://shape-a.example/", "mode": "chapters", "chapters": [3]}, fresh
    assert json.loads(fresh["adapter_draft"]["payload_json"]) == {"url": "https://shape-a.example/", "round": 1}, fresh
    assert fresh["scrape"]["attempts"] == 0 and fresh["scrape"]["not_before"] is None, "fresh, not preserved"
    assert fresh["adapter_draft"]["attempts"] == 0, "fresh, not preserved"
    assert jobs.claim(db, "w", ("adapter_draft",)) is not None, "the fresh adapter work is claimable"


def test_retranslate_merges_distinct_owed_scrapes_into_one(db, store, scene):
    """Two owed scrapes for different unstored chapters both survive: `enqueue` keeps one
    ready scrape per novel, so the chapter sets are unioned, not first-wins — a gap below
    the max stored number would otherwise never come back from a poll."""
    novel_id = scene["novel_id"]
    jobs.enqueue(db, "scrape", novel_id=novel_id, payload={"url": "https://shape-a.example/", "mode": "chapters", "chapters": [3]})
    db.write("update jobs set state = 'parked', attempts = 3 where type = 'scrape'", ())
    jobs.enqueue(db, "scrape", novel_id=novel_id, payload={"url": "https://shape-a.example/", "mode": "chapters", "chapters": [4]})
    db.write("update jobs set state = 'failed', attempts = 2 where type = 'scrape' and payload_json like '%4%'", ())
    retranslate_novel(db, store, novel_id, library_base=root_beside(store.root))
    scrapes = [dict(r) for r in db.conn.execute("select * from jobs where novel_id = ? and type = 'scrape'", (novel_id,))]
    assert len(scrapes) == 1 and scrapes[0]["state"] == "ready", scrapes
    assert json.loads(scrapes[0]["payload_json"]) == {
        "url": "https://shape-a.example/",
        "mode": "chapters",
        "chapters": [3, 4],
    }, scrapes
    assert scrapes[0]["attempts"] == 0 and scrapes[0]["not_before"] is None, "fresh, not preserved"


def test_retranslate_keeps_the_newest_duplicate_adapter_job(db, store, scene):
    """Two owed jobs of one adapter type collapse to the newest: `enqueue` keeps a
    single ready row per (type, novel), so first-wins would keep the stale round
    and drop the one carrying the newer findings."""
    novel_id = scene["novel_id"]
    for job_type, payload in (
        ("adapter_draft", {"url": "https://shape-a.example/", "round": 1}),
        ("adapter_review", {"url": "https://shape-a.example/", "round": 1}),
    ):
        jobs.enqueue(db, job_type, novel_id=novel_id, payload=payload)
        db.write("update jobs set state = 'failed', attempts = 2 where type = ?", (job_type,))
        jobs.enqueue(db, job_type, novel_id=novel_id, payload={**payload, "round": 2, "findings": [{"kind": "needs_browser"}]})
    retranslate_novel(db, store, novel_id, library_base=root_beside(store.root))
    for job_type in ("adapter_draft", "adapter_review"):
        rows = [dict(r) for r in db.conn.execute("select * from jobs where novel_id = ? and type = ?", (novel_id, job_type))]
        assert len(rows) == 1 and rows[0]["state"] == "ready", (job_type, rows)
        assert json.loads(rows[0]["payload_json"])["round"] == 2, f"{job_type} kept the stale round: {rows}"
        assert rows[0]["attempts"] == 0 and rows[0]["not_before"] is None, "fresh, not preserved"
    assert repo.get_novel(db, novel_id)["state"] == "drafting"


def test_retranslate_resets_a_chapter_with_no_stored_source(db, store, scene):
    """A chapter with no revision keeps no trash either: it goes back to `discovered` with
    its failure cleared, and no translate job is queued for it — there is no source yet."""
    novel_id = scene["novel_id"]
    ch3, _ = repo.upsert_chapter(db, novel_id, number=3, title="第三章", url="u3")
    repo.set_chapter_state(db, ch3, "failed", "router 503")
    retranslate_novel(db, store, novel_id, library_base=root_beside(store.root))
    row = repo.get_chapter(db, ch3)
    assert row["state"] == "discovered" and row["failure_reason"] is None and row["current_translation"] is None, row
    assert db.conn.execute("select count(*) n from jobs where chapter_id = ?", (ch3,)).fetchone()["n"] == 0
    assert repo.get_chapter(db, scene["chapter_id"])["state"] == "extracted", "stored chapters still go back to extracted"


def test_retranslate_refuses_an_archived_novel(db, store, scene):
    """Archived means off the shelf: the act refuses before anything moves, instead of
    wiping the book and leaving a ready job the worker will just park again."""
    repo.set_novel_archived(db, scene["novel_id"], True)
    with pytest.raises(RetranslateError) as e:
        retranslate_novel(db, store, scene["novel_id"], library_base=root_beside(store.root))
    assert e.value.status == 409 and "archived" in e.value.message
    assert repo.get_chapter(db, scene["chapter_id"])["state"] == "final", "nothing moved before the refusal"
    assert db.conn.execute("select count(*) n from translations").fetchone()["n"] == 1


def test_retranslate_keeps_an_unscoped_scrape_and_makes_a_poll_due(db, store, scene):
    """An unscoped scrape is the only discovery path for chapters with no row yet, and a
    poll only fetches numbers past the max stored — so it is kept fresh even when every
    existing chapter row has a revision, and `last_poll` is cleared for the poll too."""
    novel_id = scene["novel_id"]
    jobs.enqueue(db, "scrape", novel_id=novel_id, payload={"url": "https://shape-a.example/", "mode": "bulk"})
    db.write("update jobs set state = 'parked', attempts = 3 where type = 'scrape' and novel_id = ?", (novel_id,))
    db.write("update novels set last_poll = ? where id = ?", (1.0, novel_id))
    retranslate_novel(db, store, novel_id, library_base=root_beside(store.root))
    scrapes = [dict(r) for r in db.conn.execute("select * from jobs where novel_id = ? and type = 'scrape'", (novel_id,))]
    assert len(scrapes) == 1 and scrapes[0]["state"] == "ready", scrapes
    assert json.loads(scrapes[0]["payload_json"]) == {"url": "https://shape-a.example/", "mode": "bulk"}, scrapes
    assert scrapes[0]["attempts"] == 0 and scrapes[0]["not_before"] is None, "fresh, not preserved"
    assert repo.get_novel(db, novel_id)["last_poll"] is None
    assert novel_id in {int(r["id"]) for r in jobs.poll_due(db)}, "a fresh start polls at once"


def test_retranslate_keeps_an_unscoped_scrape_for_a_complete_novel(db, store, scene):
    """A complete novel is never polled again, so dropping its owed bulk scrape would
    strand chapters that have no row yet. The scrape is the only way they come back."""
    novel_id = scene["novel_id"]
    db.write("update novels set complete = 1 where id = ?", (novel_id,))
    jobs.enqueue(db, "scrape", novel_id=novel_id, payload={"url": "https://shape-a.example/", "mode": "bulk"})
    retranslate_novel(db, store, novel_id, library_base=root_beside(store.root))
    scrapes = [dict(r) for r in db.conn.execute("select * from jobs where novel_id = ? and type = 'scrape'", (novel_id,))]
    assert len(scrapes) == 1 and scrapes[0]["state"] == "ready", scrapes
    assert novel_id not in {int(r["id"]) for r in jobs.poll_due(db)}, "complete novels are never polled"


def test_retranslate_refuses_a_library_path_outside_the_base(db, store, scene):
    """A recorded `library_path` that does not sit under the base is not this novel's to wipe:
    deleting the index and leaving the files behind would resurrect the old library on the
    next rebuild, so the act refuses before anything moves."""
    novel_id = scene["novel_id"]
    neighbour = root_beside(store.root) / "9999-somebody-else"
    (neighbour / "cast").mkdir(parents=True, exist_ok=True)
    (neighbour / "style.md").write_text("house voice\n", encoding="utf-8")
    repo.set_novel_library(db, novel_id, str(neighbour))
    with pytest.raises(RetranslateError) as e:
        retranslate_novel(db, store, novel_id, library_base=root_beside(store.root))
    assert e.value.status == 409 and "library_path" in e.value.message
    assert repo.get_chapter(db, scene["chapter_id"])["state"] == "final", "nothing moved before the refusal"
    assert neighbour.is_dir() and (neighbour / "style.md").is_file(), "the neighbour's library survives"
    assert db.conn.execute("select count(*) n from translations").fetchone()["n"] == 1


def test_retranslate_without_a_library_base_refuses(db, store, scene):
    with pytest.raises(RetranslateError) as e:
        retranslate_novel(db, store, scene["novel_id"], library_base="")
    assert e.value.status == 409
    assert repo.get_chapter(db, scene["chapter_id"])["state"] == "final", "nothing moved before the refusal"


def test_retranslate_of_an_unknown_novel_is_a_404(db, store):
    with pytest.raises(RetranslateError) as e:
        retranslate_novel(db, store, 424242, library_base=root_beside(store.root))
    assert e.value.status == 404


def test_the_hold_is_in_force_while_the_wipe_runs(db, store, scene, monkeypatch):
    """The quiet window must survive the commit: the re-queued jobs are only released
    once the store and the library are actually wiped, so a worker cannot claim into a
    half-wiped state."""
    real_purge = store.purge_novel

    def checked_purge(novel_id, *, kinds):
        assert repo.get_novel(db, novel_id)["state"] == "paused", "the wipe runs under the hold"
        assert jobs.claim(db, "w", ("translate",)) is None, "re-queued work is not claimable mid-wipe"
        return real_purge(novel_id, kinds=kinds)

    monkeypatch.setattr(store, "purge_novel", checked_purge)
    out = retranslate_novel(db, store, scene["novel_id"], library_base=root_beside(store.root))
    assert out["state"] == "scraping", "the hold is released once the wipe is done"
    assert jobs.claim(db, "w", ("translate",)) is not None, "and the work is claimable again"


def test_a_failed_wipe_leaves_the_novel_held_and_retryable(db, store, scene, monkeypatch):
    """A wipe that raises must not release the work: the novel stays held with its jobs
    queued, and a retry finishes the act instead of stranding a half-wiped book."""
    real_purge = store.purge_novel
    calls = {"n": 0}

    def flaky_purge(novel_id, *, kinds):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("the store went away")
        return real_purge(novel_id, kinds=kinds)

    monkeypatch.setattr(store, "purge_novel", flaky_purge)
    with pytest.raises(OSError, match="the store went away"):
        retranslate_novel(db, store, scene["novel_id"], library_base=root_beside(store.root))
    assert repo.get_novel(db, scene["novel_id"])["state"] == "paused"
    assert repo.get_chapter(db, scene["chapter_id"])["state"] == "extracted"
    assert jobs.claim(db, "w", ("translate",)) is None, "held, not released early"

    out = retranslate_novel(db, store, scene["novel_id"], library_base=root_beside(store.root))
    assert out["state"] == "scraping" and out["queued"] == 2
    assert jobs.claim(db, "w", ("translate",)) is not None
