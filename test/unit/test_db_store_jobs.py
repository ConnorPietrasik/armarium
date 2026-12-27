"""SQLite index, content-addressed store, and the job queue's claiming rules."""

from __future__ import annotations

import datetime as dt
import sqlite3
import threading
import time
from zoneinfo import ZoneInfo

import pytest

from app import jobs, repo
from app.db import DB
from app.quiet import OFF, QuietWindow


def _settle(db: DB, novel_id: int, chapter_id: int, *, when: float = 1.0) -> None:
    """Mark a chapter the way the claim gate accepts: `final`, with its librarian filed."""
    db.write("update chapters set state = 'final' where id = ?", (chapter_id,))
    db.insert(
        "insert into agent_runs(job_id, role, novel_id, chapter_id, state, dispatched_at) values(?, 'librarian', ?, ?, 'done', ?)",
        (f"librarian-{chapter_id}-{when}", novel_id, chapter_id, when),
    )


def test_schema_matches_the_design_and_defaults_are_seeded(tmp_path):
    # The `db` fixture points the provider at the mock router; this test is about what the
    # schema seeds, so it opens a database nobody touched.
    db = DB.open(tmp_path / "defaults.sqlite3")
    tables = {r["name"] for r in db.conn.execute("select name from sqlite_master where type='table'")}
    for t in (
        "novels",
        "chapters",
        "chapter_revisions",
        "translations",
        "annotations",
        "review_findings",
        "jobs",
        "events",
        "settings",
        "adapters",
        "library_index",
        "agent_runs",
        "site_contacts",
    ):
        assert t in tables, t
    provider = db.setting("provider")
    assert provider["providers"]["default"]["base_url"].endswith("/v1") and provider["providers"]["default"]["model"]
    assert db.setting("fix_rounds") == 4
    assert provider["roles"] == {}, "no role has a different model out of the box"
    assert db.setting("site_request_gap_s") == 240
    assert db.setting("scrape_batch") == 50
    assert db.setting("scrape_visit_budget_s") == 3600


def test_reopening_the_same_file_is_idempotent(tmp_path):
    a = DB.open(tmp_path / "x.sqlite3")
    repo.create_novel(a, "https://example/x")
    a.close()
    b = DB.open(tmp_path / "x.sqlite3")
    assert b.conn.execute("select count(*) n from novels").fetchone()["n"] == 1
    b.close()


def test_old_scrape_defaults_migrate_once_and_custom_values_survive(tmp_path):
    """A DB seeded before the pacing change holds 25/420; reopening moves only rows still at
    those old defaults, and the marker stops a later operator choice from being moved back."""
    from app.db import SCRAPE_DEFAULTS_MIGRATION

    path = tmp_path / "x.sqlite3"
    a = DB.open(path)
    # Simulate a pre-migration DB: old defaults, no marker.
    a.set_setting("scrape_batch", 25)
    a.set_setting("scrape_visit_budget_s", 420)
    a.write("delete from settings where key = ?", (SCRAPE_DEFAULTS_MIGRATION,))
    a.close()
    b = DB.open(path)
    assert b.setting("scrape_batch") == 50
    assert b.setting("scrape_visit_budget_s") == 3600
    # An operator's own choice, even of an old value, is not moved again.
    b.set_setting("scrape_batch", 25)
    b.close()
    c = DB.open(path)
    assert c.setting("scrape_batch") == 25
    assert c.setting("scrape_visit_budget_s") == 3600
    c.close()


def test_scrape_default_migration_leaves_custom_values_alone(tmp_path):
    from app.db import SCRAPE_DEFAULTS_MIGRATION

    path = tmp_path / "x.sqlite3"
    a = DB.open(path)
    a.set_setting("scrape_batch", 30)
    a.set_setting("scrape_visit_budget_s", 420)  # only the budget is still an old default
    a.write("delete from settings where key = ?", (SCRAPE_DEFAULTS_MIGRATION,))
    a.close()
    b = DB.open(path)
    assert b.setting("scrape_batch") == 30
    assert b.setting("scrape_visit_budget_s") == 3600
    b.close()


def test_readding_a_url_returns_that_novel_and_not_another_tables_rowid(db, novel):
    """`lastrowid` belongs to the connection, not the table: an ignored insert leaves it naming another row."""
    other = repo.create_novel(db, "https://shape-a.example/read/88888/", title="another")
    for i in range(3):
        db.event("scrape", f"tick {i}", novel_id=other)
    last = db.conn.execute("select last_insert_rowid() x").fetchone()["x"]
    assert last != novel, "the test needs the connection's last insert to be a row that is not a novel"
    assert repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书") == novel
    assert db.conn.execute("select count(*) n from novels").fetchone()["n"] == 2


def test_adapter_names_are_stored_and_looked_up_by_site(db):
    """The guest reports `site@version`; the tables key on `site`, so the version never lands
    in `adapter_id` and a version-qualified lookup still finds the row."""
    nid = repo.create_novel(db, "https://shape-a.example/read/1/", adapter_id="shape_a@1.0.0")
    assert repo.get_novel(db, nid)["adapter_id"] == "shape_a"
    repo.record_adapter(db, "shape_a", "1.0.0")
    assert repo.adapter_row(db, "shape_a@1.0.0")["site_id"] == "shape_a"
    assert repo.adapter_row(db, "@1.0.0") is None


def test_adapter_writes_take_site_at_version_and_stay_findable(db):
    """The write side keys on `site` too: a `site@version` handed to `record_adapter` or
    `set_adapter_state` must not leave a row no lookup can find, or a quarantine that changed
    nothing while reporting success."""
    repo.record_adapter(db, "shape_a@1.0.0", "1.0.0")
    assert [r["site_id"] for r in repo.adapter_rows(db)] == ["shape_a"]
    assert repo.active_adapter(db, "shape_a@1.0.0")["adapter_version"] == "1.0.0"
    assert repo.set_adapter_state(db, "shape_a@1.0.0", "quarantined") == 1
    assert repo.active_adapter(db, "shape_a") is None
    assert repo.adapter_row(db, "shape_a")["state"] == "quarantined"
    repo.create_novel(db, "https://shape-a.example/read/1/", adapter_id="shape_a@1.0.0")
    assert repo.novels_on_adapter(db, "shape_a@1.0.0") == 1
    assert repo.active_adapter(db, "@1.0.0") is None
    assert repo.set_adapter_state(db, "@1.0.0", "quarantined") == 0
    assert repo.novels_on_adapter(db, "@1.0.0") == 0
    with pytest.raises(ValueError):
        repo.record_adapter(db, "@1.0.0", "1.0.0")


def test_the_badge_counts_what_arrived_since_the_novel_was_looked_at(db, novel):
    repo.upsert_chapter(db, novel, number=1, title="a")
    repo.upsert_chapter(db, novel, number=2, title="b")
    assert repo.new_chapters(db, novel) == 0, "a novel never looked at has nothing to be new against"

    repo.mark_seen(db, novel)
    assert repo.new_chapters(db, novel) == 0

    three, _ = repo.upsert_chapter(db, novel, number=3, title="c")
    repo.upsert_chapter(db, novel, number=3, title="c, renamed")  # a re-probe, not an arrival
    assert repo.new_chapters(db, novel) == 1

    repo.mark_seen(db, novel)
    assert repo.new_chapters(db, novel) == 0
    assert db.conn.execute("select seen_chapter_id s from novels where id = ?", (novel,)).fetchone()["s"] == three


def test_a_novel_with_no_chapters_yet_still_badges_when_the_first_arrives(db, novel):
    assert repo.mark_seen(db, novel) == 0
    assert repo.new_chapters(db, novel) == 0
    repo.upsert_chapter(db, novel, number=1, title="a")
    assert repo.new_chapters(db, novel) == 1


def test_chapter_upsert_is_idempotent(db, novel):
    first, created = repo.upsert_chapter(db, novel, number=1, title="A", url="u1")
    again, created_again = repo.upsert_chapter(db, novel, number=1, title="A renamed", url="u1")
    assert created and not created_again
    assert first == again
    assert repo.get_chapter(db, first)["title"] == "A renamed"
    assert len(repo.chapters_in_order(db, novel)) == 1


def test_extras_coexist_with_numbered_chapters(db, novel):
    repo.upsert_chapter(db, novel, number=None, title="番外", kind="extra")
    repo.upsert_chapter(db, novel, number=1, title="第1章", kind="chapter")
    again, created = repo.upsert_chapter(db, novel, number=None, title="内容简介", kind="synopsis")
    assert created
    order = repo.chapters_in_order(db, novel)
    assert [c["kind"] for c in order] == ["chapter", "extra", "synopsis"]


def test_revisions_are_immutable_and_content_addressed(db, store, novel, chapter):
    novel_id, chapter_id = chapter
    rev = repo.get_revision(db, int(repo.get_chapter(db, chapter_id)["current_revision"]))
    again = repo.add_revision(
        db,
        chapter_id,
        raw_html_path=rev["raw_html_path"],
        extracted_text_path=rev["extracted_text_path"],
        content_hash=rev["content_hash"],
        fetch_metadata={},
        adapter_version="1.0.0",
    )
    assert again == rev["id"], "same bytes -> same revision row"
    assert db.conn.execute("select count(*) n from chapter_revisions").fetchone()["n"] == 1


def test_store_roundtrip_and_immutability(store, novel):
    payload = "第1章".encode() * 500
    digest, path = store.put_raw(novel, payload)
    assert store.read_bytes(path, gzipped=True) == payload
    digest2, path2 = store.put_raw(novel, payload)
    assert (digest, path) == (digest2, path2), "content-addressed: no duplicate, no mutation"
    assert store.novel_space(novel)["bytes"] > 0 and store.free_space_gb() > 0


def test_translation_and_annotation_spans(db, store, novel, chapter):
    novel_id, chapter_id = chapter
    rev_id = int(repo.get_chapter(db, chapter_id)["current_revision"])
    _, path = store.put_text("translations", novel_id, "hello world")
    tid = repo.add_translation(db, chapter_id, rev_id, model="radiance", prompt_version="zh/x", target_path=path)
    assert repo.add_annotations(db, tid, [{"span_start": 0, "span_end": 5, "kind": "idiom", "note": "n"}]) == 1
    row = repo.annotations_for(db, tid)[0]
    assert (row["span_start"], row["span_end"], row["kind"]) == (0, 5, "idiom")
    repo.set_current_translation(db, chapter_id, tid, {"verdict": "clean"})
    assert repo.get_chapter(db, chapter_id)["current_translation"] == tid
    assert "clean" in repo.get_translation(db, tid)["reviewer_verdict_json"]


# --- jobs -----------------------------------------------------------------


def test_enqueue_is_idempotent_per_chapter(db, novel, chapter):
    _, chapter_id = chapter
    assert jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id) is not None
    assert jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id) is None
    assert jobs.counts(db)["ready"] == 1
    assert jobs.enqueue(db, "review", novel_id=novel, chapter_id=chapter_id) is not None


def test_a_novel_level_job_is_idempotent_too(db, novel):
    """The dedup used to need a chapter_id, so a re-added novel queued a second bulk scrape."""
    assert jobs.enqueue(db, "scrape", novel_id=novel, payload={"url": "u", "mode": "bulk"}) is not None
    assert jobs.enqueue(db, "scrape", novel_id=novel, payload={"url": "u", "mode": "bulk"}) is None
    assert jobs.counts(db)["ready"] == 1


def test_a_claimed_novel_level_job_does_not_block_the_follow_up(db, novel, chapter):
    """A visit that only got part of the book queues the rest while its own job is still claimed."""
    assert jobs.enqueue(db, "scrape", novel_id=novel, payload={"url": "u", "mode": "bulk"}) is not None
    jobs.claim(db, "w1", ("scrape",))
    assert jobs.enqueue(db, "scrape", novel_id=novel, payload={"mode": "chapters", "chapters": [7]}) is not None


def test_unknown_job_type_is_rejected(db):
    with pytest.raises(ValueError):
        jobs.enqueue(db, "translate_to_mars")


def test_claim_is_atomic_under_contention(db):
    """One frontier chapter per novel: every job claimable at once, so the contention is over
    the claim itself. Within one novel the chapter gate hands out one chain at a time — that is
    the gate doing its job, not a race."""
    for n in range(2, 12):
        other = repo.create_novel(db, f"https://shape-a.example/read/{90000 + n}/", title=f"n{n}")
        cid, _ = repo.upsert_chapter(db, other, number=n, title=f"c{n}")
        jobs.enqueue(db, "translate", novel_id=other, chapter_id=cid)
    total = jobs.counts(db)["ready"]
    assert total == 10

    claimed: list[int] = []
    lock = threading.Lock()

    def worker(name: str) -> None:
        for _ in range(20):
            job = jobs.claim(db, name)
            if job is None:
                return
            with lock:
                claimed.append(job.id)

    threads = [threading.Thread(target=worker, args=(f"w{i}",)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(claimed) == total, "every job claimed exactly once"
    assert len(set(claimed)) == total
    assert jobs.counts(db).get("ready", 0) == 0


def test_the_novel_being_read_is_claimed_first(db, novel):
    other = repo.create_novel(db, "https://shape-a.example/read/99999/", title="other")
    db.conn.execute("update novels set last_read_number = 1 where id = ?", (novel,))
    for n in (2, 3, 4):
        cid, _ = repo.upsert_chapter(db, novel, number=n, title=f"a{n}")
        jobs.enqueue(db, "translate", novel_id=novel, chapter_id=cid)
    for n in (1, 2):
        cid, _ = repo.upsert_chapter(db, other, number=n, title=f"b{n}")
        jobs.enqueue(db, "translate", novel_id=other, chapter_id=cid)

    order = []
    for novel_id, number in ((novel, 2), (novel, 3), (novel, 4), (other, 1), (other, 2)):
        job = jobs.claim(db, "w")
        assert job is not None
        said = (job.novel_id, repo.get_chapter(db, job.chapter_id)["number"])
        assert said == (novel_id, number), f"expected {novel_id}/{number}, claimed {said}"
        order.append(said)
        _settle(db, novel_id, job.chapter_id)  # one chain at a time: the next chapter is the frontier
    assert order[0][0] == novel, "the boosted novel goes first even with higher numbers"
    assert [num for nid, num in order if nid == novel] == [2, 3, 4], "and its chapters in reading order"
    assert [num for nid, num in order if nid == other] == [1, 2]
    assert jobs.claim(db, "w") is None


def test_priority_only_boosts_what_is_next_to_read(db, novel):
    db.conn.execute("update novels set last_read_number = 40 where id = ?", (novel,))
    near, _ = repo.upsert_chapter(db, novel, number=41, title="next")
    far, _ = repo.upsert_chapter(db, novel, number=900, title="much later")
    jobs.enqueue(db, "translate", novel_id=novel, chapter_id=far)
    jobs.enqueue(db, "translate", novel_id=novel, chapter_id=near)
    assert jobs.claim(db, "w").chapter_id == near
    _settle(db, novel, near)
    assert jobs.claim(db, "w").chapter_id == far


def test_a_chapter_waits_for_the_previous_one_to_be_filed(db, novel):
    """The chain is one chapter at a time: N+1's work waits until N is `final` and its
    librarian has filed, because N+1's brief is built from the library as it stands then."""
    ch1, _ = repo.upsert_chapter(db, novel, number=1, title="一")
    ch2, _ = repo.upsert_chapter(db, novel, number=2, title="二")
    ch3, _ = repo.upsert_chapter(db, novel, number=3, title="三")
    for cid in (ch1, ch2, ch3):
        jobs.enqueue(db, "translate", novel_id=novel, chapter_id=cid)
    assert jobs.claim(db, "w").chapter_id == ch1
    assert jobs.claim(db, "w") is None, "chapter 2 waits for chapter 1, mid-chain"
    _settle(db, novel, ch1)
    assert jobs.claim(db, "w").chapter_id == ch2
    _settle(db, novel, ch2)
    assert jobs.claim(db, "w").chapter_id == ch3


def test_final_without_a_filed_librarian_holds_the_novel(db, novel):
    """`final` is not settled until the librarian has filed: the names the chapter learned are
    what the next chapter's brief is built from."""
    ch1, _ = repo.upsert_chapter(db, novel, number=1, title="一")
    ch2, _ = repo.upsert_chapter(db, novel, number=2, title="二")
    jobs.enqueue(db, "translate", novel_id=novel, chapter_id=ch1)
    jobs.claim(db, "w", ("translate",))
    db.write("update chapters set state = 'final' where id = ?", (ch1,))
    jobs.enqueue(db, "translate", novel_id=novel, chapter_id=ch2)
    assert jobs.claim(db, "w") is None, "final, but nothing has filed the chapter's names"
    filing = jobs.enqueue(db, "library", novel_id=novel, chapter_id=ch1)
    assert jobs.claim(db, "w", ("translate",)) is None, "a filing queued is a filing not done"
    jobs.claim(db, "w", ("library",))
    assert jobs.claim(db, "w", ("translate",)) is None, "a filing claimed is a filing not done"
    jobs.finish(db, filing, ok=True)
    _settle(db, novel, ch1)
    assert jobs.claim(db, "w", ("translate",)).chapter_id == ch2


def test_a_parked_filing_holds_the_novel_for_a_person(db, novel):
    """A filing that gave up its retries parks, and the novel waits on it: the chapter's
    translation is final and readable; only the next chapter waits."""
    ch1, _ = repo.upsert_chapter(db, novel, number=1, title="一")
    ch2, _ = repo.upsert_chapter(db, novel, number=2, title="二")
    db.write("update chapters set state = 'final' where id = ?", (ch1,))
    filing = jobs.enqueue(db, "library", novel_id=novel, chapter_id=ch1)
    jobs.finish(db, filing, ok=False, park=True)
    jobs.enqueue(db, "translate", novel_id=novel, chapter_id=ch2)
    assert jobs.claim(db, "w") is None, "a parked filing holds the novel for a person"
    assert jobs.requeue_failed(db, novel_id=novel) == 1
    assert jobs.claim(db, "w", ("library",)).id == filing
    jobs.finish(db, filing, ok=True)
    _settle(db, novel, ch1)
    assert jobs.claim(db, "w").chapter_id == ch2


@pytest.mark.parametrize("state", ["discovered", "fetched", "stalled", "failed", "rejected", "candidate", "reviewing", "fixer"])
def test_every_unsettled_chapter_state_holds_the_novel(db, novel, state):
    """A chapter that cannot finish on its own — fix rounds exhausted, an agent refused, an
    anomaly parked, text that never arrived — holds the chapters behind it until a person."""
    ch1, _ = repo.upsert_chapter(db, novel, number=1, title="一")
    ch2, _ = repo.upsert_chapter(db, novel, number=2, title="二")
    repo.set_chapter_state(db, ch1, state)
    jobs.enqueue(db, "translate", novel_id=novel, chapter_id=ch2)
    assert jobs.claim(db, "w") is None, f"{state} holds the novel"
    _settle(db, novel, ch1)
    assert jobs.claim(db, "w").chapter_id == ch2


def test_extras_wait_for_the_numbered_chapters(db, novel):
    """Reading order is the gate's order: a NULL-numbered chapter sorts last, so the numbered
    chapters do not wait for it, and it waits for all of them."""
    numbered, _ = repo.upsert_chapter(db, novel, number=1, title="一")
    extra, _ = repo.upsert_chapter(db, novel, number=None, title="番外", kind="extra")
    jobs.enqueue(db, "translate", novel_id=novel, chapter_id=extra)
    jobs.enqueue(db, "translate", novel_id=novel, chapter_id=numbered)
    assert jobs.claim(db, "w").chapter_id == numbered, "the numbered chapter is the frontier"
    assert jobs.claim(db, "w") is None, "the extra waits for it"
    _settle(db, novel, numbered)
    assert jobs.claim(db, "w").chapter_id == extra


def test_novels_do_not_hold_each_other(db, novel):
    held, _ = repo.upsert_chapter(db, novel, number=1, title="一")
    later, _ = repo.upsert_chapter(db, novel, number=2, title="二")
    other = repo.create_novel(db, "https://shape-a.example/read/99999/", title="other")
    free, _ = repo.upsert_chapter(db, other, number=1, title="一")
    repo.set_chapter_state(db, held, "stalled")
    jobs.enqueue(db, "translate", novel_id=novel, chapter_id=later)
    jobs.enqueue(db, "translate", novel_id=other, chapter_id=free)
    assert jobs.claim(db, "w").chapter_id == free, "a stalled novel holds its own chapters, not the next book's"
    assert jobs.claim(db, "w") is None


def test_a_chapters_own_chain_is_not_held_by_it(db, novel, chapter):
    """The gate is about the chapters *before*: chapter 1's review runs while chapter 1 is
    mid-chain — it is chapter 2 that waits."""
    _, chapter_id = chapter
    db.write("update chapters set state = 'candidate' where id = ?", (chapter_id,))
    jobs.enqueue(db, "review", novel_id=novel, chapter_id=chapter_id)
    ch2, _ = repo.upsert_chapter(db, novel, number=2, title="二")
    jobs.enqueue(db, "translate", novel_id=novel, chapter_id=ch2)
    assert jobs.claim(db, "w", ("review",)).chapter_id == chapter_id
    assert jobs.claim(db, "w", ("translate",)) is None, "chapter 2 waits for chapter 1's filing"


def _second_library_job(db, novel, chapter_id) -> int:
    """A second `library` row for one chapter, as `jobs.enqueue` would refuse to make."""
    return db.insert(
        "insert into jobs(type, novel_id, chapter_id, payload_json, priority, state, created_at) "
        "values('library', ?, ?, '{}', 5, 'ready', ?)",
        (novel, chapter_id, repo.now()),
    )


def test_a_second_filing_waits_while_one_is_in_hand(db, novel, chapter):
    """One librarian at a time per chapter: a second filing is not claimed while the
    first is in hand, and only once the first has landed."""
    _, chapter_id = chapter
    first = jobs.enqueue(db, "library", novel_id=novel, chapter_id=chapter_id)
    second = _second_library_job(db, novel, chapter_id)
    assert jobs.claim(db, "w", ("library",)).id == first
    assert jobs.claim(db, "w", ("library",)) is None, "the second filing waits for the first"
    jobs.finish(db, first, ok=True)
    assert jobs.claim(db, "w", ("library",)).id == second


def test_a_second_filing_waits_while_a_run_is_out_on_the_guest(db, novel, chapter):
    """Dispatch closes the queue row while the run is still out, so the run is what
    holds the second filing — until it is past its bound, when the guard decides."""
    _, chapter_id = chapter
    jobs.enqueue(db, "library", novel_id=novel, chapter_id=chapter_id)
    db.insert(
        "insert into agent_runs(job_id, role, novel_id, chapter_id, state, dispatched_at) "
        "values('lib-out', 'librarian', ?, ?, 'dispatched', ?)",
        (novel, chapter_id, repo.now()),
    )
    assert jobs.claim(db, "w", ("library",)) is None, "a run inside its bound holds the second filing"
    db.write("update agent_runs set dispatched_at = ? where job_id = 'lib-out'", (repo.now() - jobs.DEFAULT_AGENT_TIMEOUT_S - 1,))
    assert jobs.claim(db, "w", ("library",)) is not None, "past the bound the claim goes through for the guard"


def test_stale_claims_are_released(db, novel, chapter):
    _, chapter_id = chapter
    jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    job = jobs.claim(db, "dead-worker")
    assert job is not None
    assert jobs.claim(db, "other") is None
    db.conn.execute("update jobs set claimed_at = ? where id = ?", (time.time() - 7200, job.id))
    assert jobs.release_stale(db, 3600) == 1
    assert jobs.claim(db, "other") is not None


def test_finish_records_state_and_requeue_recovers(db, novel, chapter):
    _, chapter_id = chapter
    job = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    assert jobs.claim(db, "w") is not None
    jobs.finish(db, job, ok=False, error="router 503", park=True)
    assert jobs.counts(db)["parked"] == 1
    assert jobs.requeue_failed(db, novel_id=novel) == 1
    assert jobs.counts(db)["ready"] == 1


def test_claim_reports_the_attempt_it_just_made(db, novel):
    """`claim` increments `attempts` in the DB; the returned Job must say so, not the old count."""
    job_id = jobs.enqueue(db, "scrape", novel_id=novel)
    first = jobs.claim(db, "w", ("scrape",))
    assert first.attempts == 1, first
    jobs.wait(db, first.id, until=0, reason="again")
    second = jobs.claim(db, "w", ("scrape",))
    assert second.attempts == 2, second
    assert db.conn.execute("select attempts from jobs where id = ?", (job_id,)).fetchone()[0] == 2


def test_a_scrape_follow_up_waits_unclaimed_until_the_visit_in_hand_finishes(db, novel):
    """Ingest queues the follow-up while the producing job is still claimed. Claiming it early
    only burned attempts on the site gate for the length of the first visit."""
    first = jobs.enqueue(db, "scrape", novel_id=novel, payload={"chapters": [1, 2]})
    claimed = jobs.claim(db, "w", ("scrape",))
    assert claimed is not None and claimed.id == first
    follow_up = jobs.enqueue(db, "scrape", novel_id=novel, payload={"chapters": [3, 4]})
    assert follow_up is not None, "the follow-up is allowed past the claimed job that produced it"
    assert jobs.claim(db, "other", ("scrape", "poll")) is None, "the follow-up waits, ready, not claimed"
    assert db.conn.execute("select attempts from jobs where id = ?", (follow_up,)).fetchone()[0] == 0
    jobs.finish(db, first, ok=True)
    assert jobs.claim(db, "other", ("scrape", "poll")).id == follow_up

    # A poll is held by a claimed scrape, and vice versa: one visit per novel at a time.
    jobs.finish(db, follow_up, ok=True)
    poll = jobs.enqueue(db, "poll", novel_id=novel)
    assert jobs.claim(db, "w", ("poll",)).id == poll
    scrape = jobs.enqueue(db, "scrape", novel_id=novel, payload={"chapters": [5]})
    assert scrape is not None
    assert jobs.claim(db, "other", ("scrape",)) is None, "the scrape waits behind the claimed poll"
    jobs.finish(db, poll, ok=True)
    assert jobs.claim(db, "other", ("scrape",)).id == scrape


def test_queue_lists_broken_work_before_done(db, novel, chapter):
    """A capped listing must reach the `failed` row: `done` history used to fill it first."""
    _, chapter_id = chapter
    for _ in range(3):
        jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
        jobs.finish(db, jobs.claim(db, "w").id, ok=True)
    failed = jobs.enqueue(db, "scrape", novel_id=novel)
    jobs.finish(db, jobs.claim(db, "w", ("scrape",)).id, ok=False, error="dispatch: VM 502")
    listed = [j["id"] for j in jobs.queue(db, 2)]
    assert listed[0] == failed, listed


def test_queue_orders_claimed_then_ready_then_failed_then_parked_then_done(db, novel, chapter):
    _, chapter_id = chapter
    done = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    jobs.finish(db, jobs.claim(db, "w", ("translate",)).id, ok=True)
    parked = jobs.enqueue(db, "review", novel_id=novel, chapter_id=chapter_id)
    jobs.finish(db, jobs.claim(db, "w", ("review",)).id, ok=False, error="nope", park=True)
    failed = jobs.enqueue(db, "fix", novel_id=novel, chapter_id=chapter_id)
    jobs.finish(db, jobs.claim(db, "w", ("fix",)).id, ok=False, error="nope")
    ready = jobs.enqueue(db, "library", novel_id=novel, chapter_id=chapter_id)
    jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    claimed = jobs.claim(db, "w", ("translate",)).id
    assert [j["id"] for j in jobs.queue(db, 10)] == [claimed, ready, failed, parked, done]


def test_drain_holds_claims_until_it_expires(db, novel, chapter):
    _, chapter_id = chapter
    jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    assert jobs.draining(db) is False
    db.set_setting(jobs.DRAIN_KEY, {"until": time.time() + 300})
    assert jobs.draining(db) is True
    assert jobs.claim(db, "w") is None
    assert jobs.counts(db)["ready"] == 1, "held, not lost"
    # A flag whose `until` has passed is a killed update, not a drain.
    db.set_setting(jobs.DRAIN_KEY, {"until": time.time() - 1})
    assert jobs.draining(db) is False
    assert jobs.claim(db, "w") is not None


def test_redo_only_hands_back_a_row_a_dispatch_left_behind(db, novel, chapter):
    """`redo` must not clobber a row already decided: only `done`/`claimed` rows come back."""
    _, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    assert jobs.redo(db, jid, reason="x") == 0, "a ready row is already in the queue"
    assert jobs.row(db, jid)["state"] == "ready"
    db.write("update jobs set state = 'done' where id = ?", (jid,))
    assert jobs.redo(db, jid, reason="x") == 1
    assert jobs.row(db, jid)["state"] == "ready"
    db.write("update jobs set state = 'parked' where id = ?", (jid,))
    assert jobs.redo(db, jid, reason="x") == 0, "a parked row is a person's, not the queue's"
    assert jobs.row(db, jid)["state"] == "parked"


def test_a_malformed_drain_flag_is_not_a_drain(db, novel, chapter):
    _, chapter_id = chapter
    jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    db.set_setting(jobs.DRAIN_KEY, "draining")
    assert jobs.draining(db) is False
    assert jobs.claim(db, "w") is not None


def test_drain_flag_is_the_flag_once_read(db):
    """Reporters read the flag once: in force, it comes back whole; expired or garbled, None."""
    assert jobs.drain_flag(db) is None
    db.set_setting(jobs.DRAIN_KEY, {"until": time.time() + 300, "by": "deploy/update.sh"})
    flag = jobs.drain_flag(db)
    assert flag is not None and flag["by"] == "deploy/update.sh" and flag["until"] > time.time()
    db.set_setting(jobs.DRAIN_KEY, {"until": time.time() - 1, "by": "deploy/update.sh"})
    assert jobs.drain_flag(db) is None
    db.set_setting(jobs.DRAIN_KEY, {"until": True})
    assert jobs.drain_flag(db) is None


def test_run_window_only_defers_work(db):
    assert jobs.window_blocks({"start": "22:00", "end": "08:00"}, _at(3, 0)) is False
    assert jobs.window_blocks({"start": "22:00", "end": "08:00"}, _at(12, 0)) is True
    assert jobs.window_blocks({"start": "09:00", "end": "17:00"}, _at(10, 0)) is False
    assert jobs.window_blocks({}, _at(10, 0)) is False
    assert jobs.window_blocks({"start": "22:00", "end": "08:00"}, _at(22, 0)) is False
    assert jobs.window_blocks({"start": "22:00", "end": "08:00"}, _at(8, 0)) is True


def test_claim_respects_the_run_window_without_losing_jobs(db, novel, chapter):
    _, chapter_id = chapter
    jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    noon = _at(12, 0)
    assert jobs.claim(db, "w", window={"start": "22:00", "end": "08:00"}, ts=noon) is None
    assert jobs.counts(db)["ready"] == 1, "outside the window jobs stay ready, never dropped"
    assert jobs.claim(db, "w", window={"start": "22:00", "end": "08:00"}, ts=_at(23, 0)) is not None


def test_settings_roundtrip(db):
    db.set_setting("fix_rounds", 9)
    assert db.setting("fix_rounds") == 9


def _at(hour: int, minute: int) -> float:
    import datetime as dt

    return dt.datetime(2026, 12, 5, hour, minute).timestamp()


def test_store_refuses_unknown_kind(store, novel):
    with pytest.raises(ValueError):
        store.path_for("secrets", novel, "0" * 64, "txt")


def test_a_transaction_begins_only_after_the_lock_is_won(db):
    errors: list[str] = []

    def racer(tag: str) -> None:
        for _ in range(150):
            try:
                with db.write_transaction():
                    db.conn.execute(
                        "insert into events(novel_id, chapter_id, type, message, created_at) values(?,?,?,?,?)",
                        (None, None, tag, tag, 0.0),
                    )
            except Exception as e:
                errors.append(f"{tag}: {type(e).__name__}: {e}")

    threads = [threading.Thread(target=racer, args=(f"t{n}",)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not errors, errors[:3]
    left = db.conn.execute("select count(*) c from events where type like 't%'").fetchone()["c"]
    assert left == 4 * 150, "a losing thread's writes are not allowed to evaporate"


def test_a_write_from_another_thread_waits_rather_than_joining_the_transaction(db):
    """A write that joined someone else's transaction would disappear when that transaction rolled back."""
    release = threading.Event()

    def writer() -> None:
        release.wait(5)
        db.event("late", "written from another thread")

    thread = threading.Thread(target=writer)
    thread.start()
    with db.write_transaction():
        release.set()
        time.sleep(0.3)
        inside = db.conn.execute("select count(*) c from events where type = 'late'").fetchone()["c"]
    thread.join(timeout=10)
    assert inside == 0, "the other thread's write was enrolled in this transaction"
    after = db.conn.execute("select count(*) c from events where type = 'late'").fetchone()["c"]
    assert after == 1, "waiting for the lock is not allowed to lose the write"


def test_a_nested_transaction_is_a_savepoint(db):
    with db.write_transaction():
        db.event("outer", "kept")
        try:
            with db.write_transaction():
                db.event("inner", "rolled back")
                raise RuntimeError("boom")
        except RuntimeError:
            pass
        db.event("after", "kept")
    types = [r["type"] for r in db.conn.execute("select type from events order by id")]
    assert types == ["outer", "after"], "an inner failure rolls back the inner writes only"
    with db.write_transaction(), db.write_transaction():
        db.event("inner", "committed")
    assert db.conn.execute("select count(*) c from events where type = 'inner'").fetchone()["c"] == 1


def test_a_failed_begin_leaves_no_transaction_bookkeeping(db):
    db.close()
    with pytest.raises(sqlite3.ProgrammingError), db.transaction():
        pass
    assert db.txn_owner is None and db.txn_depth == 0, "a failed BEGIN must not leave the thread believing it owns a transaction"


def test_the_site_ledger_counts_asks_and_says_what_is_due(db):
    """The pace bound is a number in a setting; this is the arithmetic that turns it into a wait."""
    assert repo.site_host("https://User@shape-b.example:443/gl/19_b/bkbsP.html?x=1") == "shape-b.example"
    assert repo.site_host("shape-b.example/gl") == "shape-b.example"
    assert repo.site_host("   ") == ""

    assert repo.site_wait_s(db, "shape-b.example", 3600, ts=1000.0) == 0, "never asked is due now"
    repo.claim_site(db, "https://shape-b.example/gl/a.html", 3600, ts=1000.0, quiet=OFF)
    wait = repo.site_wait_s(db, "http://shape-b.example/gl/b.html", 3600, ts=1060.0)
    assert 3600 * 0.75 - 60 <= wait <= 3600 * 1.25 - 60, wait
    assert repo.site_wait_s(db, "mirror.example", 3600, ts=1060.0) == 0, "another host is its own site"
    assert repo.site_wait_s(db, "shape-b.example", 0, ts=1060.0) == 0, "0 means no pacing"

    repo.claim_site(db, "shape-b.example", 3600, job_id=7, ts=6000.0, quiet=OFF)
    report = repo.site_pace_report(db, gap_s=3600)
    assert report[0]["host"] == "shape-b.example", report
    assert report[0]["fetches"] == 2 and report[0]["due"], report
    assert report[0]["last_at"] == 6000.0


def test_claiming_a_site_slot_is_one_step(db):
    """Two workers must not both see the slot free: the claim is a check-and-set in one transaction."""
    assert repo.claim_site(db, "shape-b.example", 3600, ts=1000.0, quiet=OFF) == 0, "a site never asked is free"
    wait = repo.claim_site(db, "https://shape-b.example/gl/b.html", 3600, ts=1060.0, quiet=OFF)
    assert 3600 * 0.75 - 60 <= wait <= 3600 * 1.25 - 60, wait
    assert repo.claim_site(db, "mirror.example", 3600, ts=1060.0, quiet=OFF) == 0, "another host is its own site"
    assert repo.claim_site(db, "shape-b.example", 0, ts=1060.0, quiet=OFF) == 0, "0 means no pacing"
    assert repo.claim_site(db, "shape-b.example", 3600, ts=1000.0 + 3600 * 1.25 + 1, quiet=OFF) == 0, "and the slot closes"
    row = db.conn.execute("select fetches, last_job_id from site_contacts where host = 'shape-b.example'").fetchone()
    assert row["fetches"] == 2, "a claim is the ask: one claim, one count"


def test_the_pace_noise_is_drawn_once_and_the_wait_therefore_closes(db):
    """Two properties of the same number, both of which break in ways an operator would call a bug."""
    waits = []
    for i in range(40):
        host = f"site{i}.example"
        repo.claim_site(db, f"https://{host}/a.html", 240, ts=1000.0, quiet=OFF)
        waits.append(repo.site_wait_s(db, host, 240, ts=1000.0))
    assert min(waits) >= 240 * 0.75 - 1 and max(waits) <= 240 * 1.25 + 1, (min(waits), max(waits))
    assert len({round(w) for w in waits}) > 10, f"every draw was the same number: {sorted(set(waits))[:3]}"

    first = repo.site_wait_s(db, "site0.example", 240, ts=1000.0)
    assert repo.site_wait_s(db, "site0.example", 240, ts=1000.0) == first, "the wait moved between reads"
    assert repo.site_wait_s(db, "site0.example", 240, ts=1000.0 + first + 1) == 0, "and it does close"
    assert repo.site_wait_s(db, "site0.example", 240, ts=1000.0) == first


def _quiet(**kw) -> QuietWindow:
    return QuietWindow.from_settings(kw)


def _draw_of(host: str, ts: float) -> tuple[QuietWindow, float, float]:
    """The window, and the draw for the local date holding `ts` — which is not necessarily
    the window in force at `ts`."""
    quiet = _quiet()
    day = dt.datetime.fromtimestamp(ts, ZoneInfo(quiet.tz)).date()
    return quiet, *quiet.draw(host, day)


def test_a_site_in_its_dark_period_is_refused_without_being_spent(db):
    """The window spends neither the site's slot nor the `last_at` a report reads as a contact:
    an ask refused before it left is not a contact with the site."""
    quiet, opened, closes = _draw_of("shape-b.example", 1000.0)
    dark, lit = (opened + closes) / 2, closes + 3600

    wait = repo.claim_site(db, "shape-b.example", 240, job_id=7, ts=dark, quiet=quiet)
    assert wait > 0, "a dark site is refused"
    assert repo.claim_site(db, "shape-b.example", 240, ts=dark, quiet=quiet) == wait
    assert db.conn.execute("select count(*) n from site_contacts").fetchone()["n"] == 0, "nothing was stamped"

    assert repo.claim_site(db, "shape-b.example", 240, job_id=7, ts=lit, quiet=quiet) == 0, "the same host is free once the window closes"
    assert repo.site_wait_s(db, "shape-b.example", 240, ts=dark, quiet=quiet) > 0


def test_the_window_still_applies_when_the_gap_bound_is_turned_off(db):
    """`site_request_gap_s = 0` is the operator turning per-request pacing off. It is not them
    asking to be asked inside the quiet window."""
    quiet, opened, closes = _draw_of("shape-b.example", 1000.0)
    dark, lit = (opened + closes) / 2, closes + 3600
    assert repo.claim_site(db, "shape-b.example", 0, ts=dark, quiet=quiet) > 0, "dark is dark, gap or no gap"
    assert repo.claim_site(db, "shape-b.example", 0, ts=dark, quiet=OFF) == 0, "and with no opinion there is no window"
    assert db.conn.execute("select count(*) n from site_contacts").fetchone()["n"] == 0

    assert repo.claim_site(db, "shape-b.example", 0, ts=lit, quiet=quiet) == 0
    assert db.conn.execute("select count(*) n from site_contacts").fetchone()["n"] == 0, "gap 0 stamps nothing, window or not"


def test_the_report_says_whichever_of_window_and_owed_gap_outlasts(db):
    """A site dark for two more hours but owed a slot in one is not due in one: the window holds."""
    quiet, opened, closes = _draw_of("shape-b.example", 1000.0)
    dark = (opened + closes) / 2
    db.conn.execute(
        "insert into site_contacts(host, last_at, next_at, fetches, last_job_id) values(?,?,?,?,?)",
        ("shape-b.example", dark - 10.0, closes + 7200.0, 1, None),
    )
    assert repo.site_wait_s(db, "shape-b.example", 240, ts=dark, quiet=quiet) == closes + 7200.0 - dark
    assert repo.site_wait_s(db, "shape-b.example", 240, ts=closes + 1, quiet=quiet) == closes + 7200.0 - (closes + 1)


def test_a_slot_owed_across_the_window_is_not_spent_inside_it(db):
    """Claimed before the window with a gap crossing into it: the slot lands inside the window and
    stays there. The window is not shortened to fit it, and the slot is not spent early either."""
    quiet, opened, closes = _draw_of("shape-b.example", 1000.0)
    repo.claim_site(db, "shape-b.example", 3600, ts=opened - 600, quiet=quiet)
    row = db.conn.execute("select next_at from site_contacts where host = 'shape-b.example'").fetchone()
    assert opened < row["next_at"] < closes, (row["next_at"], opened, closes)

    assert repo.claim_site(db, "shape-b.example", 3600, ts=closes - 60, quiet=quiet) > 0, "not a minute early"
    assert db.conn.execute("select fetches from site_contacts where host = 'shape-b.example'").fetchone()["fetches"] == 1
    assert repo.claim_site(db, "shape-b.example", 3600, ts=closes + 1, quiet=quiet) == 0


# --- the sweep retires what grows with time, and nothing the library owns -----


def _event_at(db, message: str, *, at: float) -> None:
    db.write("insert into events(type, message, created_at) values(?,?,?)", ("test", message, at))


def _job_at(db, type_: str, state: str, *, at: float) -> None:
    db.write(
        "insert into jobs(type, payload_json, state, created_at, finished_at) values(?,?,?,?,?)",
        (type_, "{}", state, at, at),
    )


def test_a_row_goes_when_either_bound_is_crossed(db):
    """The floor is a month of reading back; the cap is what a box that will not stop writing cannot pass."""
    at = repo.now()
    _event_at(db, "young", at=at)
    _event_at(db, "old", at=at - 90 * 86400)

    assert db.prune_history(ts=at)["events"] == 1
    assert [r["message"] for r in db.recent_events()] == ["young"]

    for i in range(4):
        _event_at(db, f"burst {i}", at=at)

    assert db.prune_history(cap_rows=2, ts=at)["events"] == 3
    assert [r["message"] for r in db.recent_events()] == ["burst 3", "burst 2"], "the cap wins: a minute-old row went too"


def test_the_sweep_retires_the_asks_and_nothing_the_chapters_owed(db):
    """A poll is written every interval for as long as the book is up; a translation is written once.

    The sweep knows the first kind only. `agent_result` counts `translate` rows to bound shape
    retries and `library` rows to send the librarian once per chapter, so retiring those two is how
    a chapter ends up translated a second time — ninety days of age is no reason to forget them.
    """
    at = repo.now() - 90 * 86400
    for type_ in ("poll", "scrape", "metadata"):
        _job_at(db, type_, "done", at=at)
    for type_ in ("translate", "library", "review", "fix", "adapter_draft", "adapter_review"):
        _job_at(db, type_, "done", at=at)
    for state in ("ready", "claimed", "parked", "failed"):
        _job_at(db, "poll", state, at=at)
    for job_id, role, state in (("came-back", "reviewer", "done"), ("still-working", "translator", "dispatched")):
        db.write(
            "insert into agent_runs(job_id, role, state, dispatched_at, finished_at) values(?,?,?,?,?)",
            (job_id, role, state, at, at),
        )

    counts = db.prune_history(ts=repo.now())

    # The three ask types go in every terminal state; live work (ready/claimed)
    # and the shelf-sized types stay, however old.
    assert counts == {"events": 0, "jobs": 5}, counts
    assert [(r["type"], r["state"]) for r in db.conn.execute("select type, state from jobs order by type, state")] == [
        ("adapter_draft", "done"),
        ("adapter_review", "done"),
        ("fix", "done"),
        ("library", "done"),
        ("poll", "claimed"),
        ("poll", "ready"),
        ("review", "done"),
        ("translate", "done"),
    ]
    assert {r["job_id"] for r in db.conn.execute("select job_id from agent_runs")} == {"came-back", "still-working"}, (
        "the run row is the only index into the evidence the guest left, and `_review_number` counts these"
    )


def test_the_sweep_keeps_an_archived_hold(db):
    """An archive park is a reversible hold, not a dead row: un-archiving requeues exactly it."""
    at = repo.now() - 90 * 86400
    db.write(
        "insert into jobs(type, payload_json, state, last_error, created_at, finished_at) values('poll','{}','parked',?, ?, ?)",
        ("archived: novel 1 is archived: un-archive it to run this", at, at),
    )
    _job_at(db, "poll", "parked", at=at)
    assert db.prune_history(ts=repo.now())["jobs"] == 1, "only the plain parked ask goes"
    assert db.conn.execute("select last_error from jobs").fetchone()[0].startswith("archived:")


def test_the_cap_reaches_only_the_types_the_sweep_owns(db):
    """A box that will not stop writing is a box asking a site over and over, so the cap is on asks."""
    at = repo.now()
    for _ in range(4):
        _job_at(db, "poll", "done", at=at)
    _job_at(db, "translate", "done", at=at)

    assert db.prune_history(cap_rows=2, ts=at)["jobs"] == 2, "the two newest asks stay"
    assert [(r["type"], r["state"]) for r in db.conn.execute("select type, state from jobs order by type")] == [
        ("poll", "done"),
        ("poll", "done"),
        ("translate", "done"),
    ]


def test_provider_v2_migration_moves_legacy_rows_once(tmp_path):
    """A DB seeded with the old top-level provider shape is rewritten to named providers on
    reopen, and the marker stops a later hand edit from being rewritten back."""
    from app.db import DB, PROVIDER_MIGRATION

    path = tmp_path / "legacy.sqlite3"
    a = DB.open(path)
    a.conn.execute("delete from settings where key = ?", (PROVIDER_MIGRATION,))
    a.set_setting(
        "provider",
        {
            "base_url": "https://llm.example/v1",
            "model": "slow",
            "run_window": {"start": "08:00", "end": "22:00"},
            "roles": {"translator": "fast-model", "reviewer": {"model": "judge", "base_url": "https://other.example/v1"}},
        },
    )
    a.close()
    b = DB.open(path)
    provider = b.setting("provider")
    assert provider["providers"]["default"]["base_url"] == "https://llm.example/v1"
    assert provider["providers"]["default"]["run_window"] == {"start": "08:00", "end": "22:00"}
    assert provider["roles"]["translator"] == {"provider": "default", "model": "fast-model"}
    assert provider["providers"]["reviewer"]["base_url"] == "https://other.example/v1"
    assert provider["roles"]["reviewer"] == {"provider": "reviewer", "model": "judge"}
    assert b.conn.execute("select 1 from settings where key = ?", (PROVIDER_MIGRATION,)).fetchone() is not None
    b.close()
    # A second open does not touch the row again.
    c = DB.open(path)
    assert c.setting("provider") == provider
    c.close()
