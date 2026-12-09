"""SQLite index, content-addressed store, and the job queue's claiming rules."""

from __future__ import annotations

import threading
import time

import pytest

from app import jobs, repo
from app.db import DB


def test_schema_matches_the_design_and_defaults_are_seeded(db):
    tables = {r["name"] for r in db.conn.execute("select name from sqlite_master where type='table'")}
    for t in (
        "novels",
        "chapters",
        "chapter_revisions",
        "translations",
        "annotations",
        "review_findings",
        "jobs",
        "sessions",
        "events",
        "allowlist",
        "settings",
        "adapters",
        "library_index",
        "agent_runs",
        "site_contacts",
    ):
        assert t in tables, t
    provider = db.setting("provider")
    assert provider["base_url"].endswith("/v1") and provider["model"]
    assert db.setting("fix_rounds") == 4
    # The settings that decide *how* work happens, not how much: a site is asked once every
    # `site_request_gap_s`, and there is exactly one way a chapter gets translated (a `pi` role in
    # the scraper VM), which is why `provider` has no `runtime` key to drift. These are here because a
    # default that moved would change the behaviour of every install silently.
    assert provider["roles"] == {}, "no role has a different model out of the box"
    assert db.setting("site_request_gap_s") == 240
    # Pages per visit: a book with no whole-novel download (292 pages) is a queue of bounded
    # visits, not one ten-hour job on a box meant to be disposable.
    assert db.setting("scrape_batch") == 25
    # …and a visit is bounded in seconds as well, below the dispatch timeout the app waits on.
    assert db.setting("scrape_visit_budget_s") == 420


def test_reopening_the_same_file_is_idempotent(tmp_path):
    a = DB.open(tmp_path / "x.sqlite3")
    repo.create_novel(a, "https://example/x")
    a.close()
    b = DB.open(tmp_path / "x.sqlite3")
    assert b.conn.execute("select count(*) n from novels").fetchone()["n"] == 1
    b.close()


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
    assert [c["kind"] for c in order] == ["chapter", "extra", "synopsis"]  # numbered first, by number


def test_next_unfinished_is_reading_order(db, novel):
    for n in (3, 1, 2):
        repo.upsert_chapter(db, novel, number=n, title=f"c{n}")
    ch = repo.next_unfinished(db, novel)
    assert ch["number"] == 1
    repo.set_chapter_state(db, ch["id"], "final")
    assert repo.next_unfinished(db, novel)["number"] == 2
    repo.set_chapter_state(db, int(repo.next_unfinished(db, novel)["id"]), "rejected")
    assert repo.next_unfinished(db, novel)["number"] == 3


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
    assert store.used_bytes() > 0 and store.free_space_gb() > 0


def test_translation_and_annotation_spans(db, store, novel, chapter):
    novel_id, chapter_id = chapter
    rev_id = int(repo.get_chapter(db, chapter_id)["current_revision"])
    _, path = store.put_text("translations", novel_id, "hello world")
    tid = repo.add_translation(
        db, chapter_id, rev_id, model="radiance", prompt_version="zh/x", target_path=path
    )
    assert (
        repo.add_annotations(db, tid, [{"span_start": 0, "span_end": 5, "kind": "idiom", "note": "n"}]) == 1
    )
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


def test_unknown_job_type_is_rejected(db):
    with pytest.raises(ValueError):
        jobs.enqueue(db, "translate_to_mars")


def test_claim_is_atomic_under_contention(db, novel, chapter):
    _, chapter_id = chapter
    for n in range(2, 12):
        cid, _ = repo.upsert_chapter(db, novel, number=n, title=f"c{n}")
        jobs.enqueue(db, "translate", novel_id=novel, chapter_id=cid)
    total = jobs.counts(db)["ready"]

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
    """Queue order is: priority (reading now), then lowest chapter number. A novel you are
    reading keeps its next few chapters ahead of every other novel's work."""
    other = repo.create_novel(db, "https://shape-a.example/read/99999/", title="other")
    db.conn.execute("update novels set last_read_number = 1 where id = ?", (novel,))
    for n in (2, 3, 4):  # novel A: the reader is at chapter 1
        cid, _ = repo.upsert_chapter(db, novel, number=n, title=f"a{n}")
        jobs.enqueue(db, "translate", novel_id=novel, chapter_id=cid)
    for n in (1, 2):  # novel B: nobody is reading it, and its numbers are lower
        cid, _ = repo.upsert_chapter(db, other, number=n, title=f"b{n}")
        jobs.enqueue(db, "translate", novel_id=other, chapter_id=cid)

    order = []
    for _ in range(5):
        job = jobs.claim(db, "w")
        assert job is not None
        order.append((job.novel_id, repo.get_chapter(db, job.chapter_id)["number"]))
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
    assert jobs.claim(db, "w").chapter_id == far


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


def test_settings_roundtrip_and_allowlist_events(db):
    db.set_setting("fix_rounds", 9)
    assert db.setting("fix_rounds") == 9
    assert repo.allowlist_add(db, "SHAPE-A.EXAMPLE") is True
    assert repo.allowlist_add(db, "shape-a.example") is False
    assert [r["domain"] for r in repo.allowlist_rows(db)] == ["shape-a.example"]
    assert repo.allowlist_remove(db, "shape-a.example") is True
    kinds = [r["type"] for r in db.recent_events(10)]
    assert "allowlist" in kinds, "every allowlist change is an event row"


def _at(hour: int, minute: int) -> float:
    import datetime as dt

    return dt.datetime(2026, 12, 5, hour, minute).timestamp()


def test_store_refuses_unknown_kind(store, novel):
    with pytest.raises(ValueError):
        store.path_for("secrets", novel, "0" * 64, "txt")


def test_a_transaction_begins_only_after_the_lock_is_won(db):
    """The transaction flag used to be cleared before the lock was taken, and two threads began at once.

    `in_txn` is a fact about a *held lock*, so setting it outside the lock advertised "no transaction
    is open" from a thread that was about to open one. A second thread that read that, won the lock and
    began, then met `begin` from the first: "cannot start a transaction within a transaction", raised in
    whichever thread lost and seen for months as a warning from a thread — the mock VM posting an answer
    home while the worker claimed a job — rather than as the race it was.
    """
    errors: list[str] = []

    def racer(tag: str) -> None:
        for _ in range(150):
            try:
                with db.write_transaction():
                    db.conn.execute(
                        "insert into events(novel_id, chapter_id, type, message, created_at) values(?,?,?,?,?)",
                        (None, None, tag, tag, 0.0),
                    )
            except Exception as e:  # the whole point is to collect whatever the race produces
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
    """A write that joined someone else's transaction would disappear when that transaction rolled back.

    `txn_owner` is a thread identity rather than a boolean for this reason: "a transaction is open" is
    not an answer to "may I commit this?", and the thread that opened the transaction is the only one
    whose statements belong in it. Everyone else waits for the lock — which is a short wait, because a
    transaction is a critical section and nothing that waits for a network belongs inside one.
    """
    release = threading.Event()

    def writer() -> None:
        release.wait(5)
        db.event("late", "written from another thread")

    thread = threading.Thread(target=writer)
    thread.start()
    with db.write_transaction():
        release.set()
        time.sleep(0.3)  # long enough for the other thread to reach the lock and stop there
        inside = db.conn.execute("select count(*) c from events where type = 'late'").fetchone()["c"]
    thread.join(timeout=10)
    assert inside == 0, "the other thread's write was enrolled in this transaction"
    after = db.conn.execute("select count(*) c from events where type = 'late'").fetchone()["c"]
    assert after == 1, "waiting for the lock is not allowed to lose the write"


def test_the_site_ledger_counts_asks_and_says_what_is_due(db):
    """The pace bound is a number in a setting; this is the arithmetic that turns it into a wait.

    A host is the unit, not a URL: two novels, two chapters, one site being asked twice. And `gap_s=0`
    means "do not pace", which the test suites of a mock site use out loud rather than by accident.
    """
    assert repo.site_host("https://User@shape-b.example:443/gl/19_b/bkbsP.html?x=1") == "shape-b.example"
    assert repo.site_host("shape-b.example/gl") == "shape-b.example"
    assert repo.site_host("   ") == ""

    assert repo.site_wait_s(db, "shape-b.example", 3600, ts=1000.0) == 0, "never asked is due now"
    repo.note_site_contact(db, "https://shape-b.example/gl/a.html", gap_s=3600, ts=1000.0)
    wait = repo.site_wait_s(db, "http://shape-b.example/gl/b.html", 3600, ts=1060.0)
    # Not an exact number on purpose: the wait is the bound plus noise, so the arithmetic test is a
    # range test, and the range is the noise (`SITE_PACE_JITTER`) rather than a hand-copied constant.
    assert 3600 * 0.75 - 60 <= wait <= 3600 * 1.25 - 60, wait
    assert repo.site_wait_s(db, "mirror.example", 3600, ts=1060.0) == 0, "another host is its own site"
    assert repo.site_wait_s(db, "shape-b.example", 0, ts=1060.0) == 0, "0 means no pacing"

    repo.note_site_contact(db, "shape-b.example", gap_s=3600, ts=4600.0)
    report = repo.site_pace_report(db, gap_s=3600)
    assert report[0]["host"] == "shape-b.example", report
    assert report[0]["fetches"] == 2 and report[0]["due"], report
    assert repo.site_last_contact(db, "shape-b.example") == 4600.0


def test_the_pace_noise_is_drawn_once_and_the_wait_therefore_closes(db):
    """Two properties of the same number, both of which break in ways an operator would call a bug.

    The spread is what keeps a crawl from arriving like clockwork; the *stability* is what lets a paced
    job ever run. Drawn on every read, the operations table would shift under the operator and a job
    whose `not_before` had passed could be pushed back to waiting by a fresh draw — a queue that reports
    itself paced and never drains.
    """
    waits = []
    for i in range(40):
        host = f"site{i}.example"
        repo.note_site_contact(db, f"https://{host}/a.html", gap_s=240, ts=1000.0)
        waits.append(repo.site_wait_s(db, host, 240, ts=1000.0))
    assert min(waits) >= 240 * 0.75 - 1 and max(waits) <= 240 * 1.25 + 1, (min(waits), max(waits))
    assert len({round(w) for w in waits}) > 10, f"every draw was the same number: {sorted(set(waits))[:3]}"

    first = repo.site_wait_s(db, "site0.example", 240, ts=1000.0)
    assert repo.site_wait_s(db, "site0.example", 240, ts=1000.0) == first, "the wait moved between reads"
    assert repo.site_wait_s(db, "site0.example", 240, ts=1000.0 + first + 1) == 0, "and it does close"
    assert repo.site_wait_s(db, "site0.example", 240, ts=1000.0) == first
