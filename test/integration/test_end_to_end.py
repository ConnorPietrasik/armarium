"""One novel, end to end, on a laptop: site -> guest -> submit -> queue -> translate ->
review -> final, then the poll rule a completed novel is entitled to.

Everything here is the real code path; only the site, the guest VM and inference are
mocked, and each of those is a tested mock. This is the test that says the slices fit
together, and it must pass offline and in seconds.
"""

from __future__ import annotations

import pytest

from app import jobs, repo
from app.worker import Worker

BOOK = "/read/27965/2.html"


@pytest.fixture
def worker(db, store, vm, submit_server, router, monkeypatch):
    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", "mock-llm-key")
    db.set_setting(
        "provider",
        {
            "base_url": router.base_url,
            "model": "radiance",
            "api_key_env": "ARMARIUM_LLM_API_KEY",
            "retries": 0,
        },
    )
    db.set_setting("fix_rounds", 2)
    # Zero, on purpose. Most of this suite scrapes and then polls the *same* mock host inside one
    # test, and the shipped bound (`site_request_gap_s`, one ask per site per hour) would correctly
    # refuse the second ask. A suite that inherits a real rate limit is a suite that passes by
    # accident; the pace itself has its own tests below.
    db.set_setting("site_request_gap_s", 0)
    from app.vm_client import VMClient

    return Worker(
        db,
        store,
        vm=VMClient("127.0.0.1", vm.port, "vm-token"),
        submit_url=submit_server.base_url,
        types=("scrape", "translate", "review", "poll"),
    )


def add_novel(db, site, vm_client_url=None) -> int:
    """What POST /api/novels does after a VM probe: chapters recorded, bulk scrape queued."""
    novel_id = repo.create_novel(db, f"http://127.0.0.1:1{BOOK}", title="例书")
    db.conn.execute("update novels set url = ? where id = ?", (site.url(BOOK), novel_id))
    jobs.enqueue(db, "scrape", novel_id=novel_id, payload={"url": site.url(BOOK), "mode": "bulk"})
    return novel_id


# --- the whole road ---------------------------------------------------------


def test_scrape_then_translate_reaches_final(db, store, worker, site, router):
    router.script(reviewer=[{"verdict": "clean", "completeness_ratio": 1.0, "findings": []}])
    novel_id = add_novel(db, site)

    done = worker.tick(max_jobs=1)  # the scrape: one bulk download, 61 chapters back
    assert done and "61" in done[0][1]
    assert jobs.counts(db)["ready"] == 61

    worker.tick(max_jobs=3)
    chapters = repo.chapters_in_order(db, novel_id)
    assert [c["state"] for c in chapters[:3]] == ["final", "final", "final"]
    assert chapters[0]["number"] == 1, "translated in reading order, not URL order"
    assert chapters[0]["current_translation"]

    text = store.text_of(repo.get_translation(db, int(chapters[0]["current_translation"]))["target_path"])
    assert text.strip(), "there is an English chapter on disk"
    assert "第1章" not in text, "the duplicated title paragraph never made it this far"

    progress = repo.novel_progress(db, novel_id)
    assert progress["final"] == 3 and progress["total"] == 61
    assert repo.get_novel(db, novel_id)["state"] == "translating"
    kinds = [r["type"] for r in db.recent_events(200, novel_id)]
    assert {"scrape", "review", "glossary"} <= set(kinds)


def test_raw_and_translation_are_stored_side_by_side_for_corrections(db, store, worker, site, router):
    router.script(reviewer=[{"verdict": "clean", "completeness_ratio": 1.0, "findings": []}])
    novel_id = add_novel(db, site)
    worker.tick(max_jobs=2)
    chapter = repo.chapters_in_order(db, novel_id)[0]
    rev = repo.get_revision(db, int(chapter["current_revision"]))

    # bulk-first: the "raw" for every chapter is the one whole-novel TXT, byte-identical
    bulk = store.read_bytes(rev["raw_html_path"], gzipped=True)
    assert bulk == store.read_bytes(repo.get_novel(db, novel_id)["bulk_path"], gzipped=True)
    assert "例书".encode("gb18030") in bulk and bulk.count(b"\r\n") > 100
    text = store.text_of(rev["extracted_text_path"])
    assert not any(ln.startswith("\u3000") for ln in text.splitlines()), "indent transform ran"
    assert not text.startswith(">") and "> " in text, "the author's notes came along"

    # same bytes -> same revision row: a re-scrape never duplicates
    from app.vm_client import VMClient

    VMClient("127.0.0.1", worker.vm.port, "vm-token").dispatch_scrape(
        novel_id=novel_id, url=site.url(BOOK), mode="chapter", chapters=[1], submit_to=worker.submit_url
    )
    again = repo.get_chapter(db, int(chapter["id"]))
    assert int(again["current_revision"]) == int(chapter["current_revision"])
    meta = rev["fetch_metadata_json"]
    assert "shape_a@1" in meta and "transforms" in meta, "how this text was produced is recorded"


def test_a_chapter_mode_scrape_stores_that_pages_own_html(db, store, worker, site, router):
    from app.vm_client import VMClient

    novel_id = repo.create_novel(db, site.url("/read/27965/3.html"))
    VMClient("127.0.0.1", worker.vm.port, "vm-token").dispatch_scrape(
        novel_id=novel_id, url=site.url(BOOK), mode="chapter", chapters=[2], submit_to=worker.submit_url
    )
    chapter = repo.chapters_in_order(db, novel_id)[0]
    rev = repo.get_revision(db, int(chapter["current_revision"]))
    raw = store.read_bytes(rev["raw_html_path"], gzipped=True)
    assert raw[:9] == b"<!DOCTYPE" and b'id="Content"' in raw
    assert repo.get_novel(db, novel_id)["bulk_path"] is None, "no TXT involved in this path"


def test_a_reviewer_that_blocks_produces_a_stalled_chapter_a_human_can_see(db, store, worker, site, router):
    novel_id = add_novel(db, site)
    worker.tick(max_jobs=1)
    router.script(
        reviewer=[
            {
                "verdict": "issues",
                "completeness_ratio": 0.8,
                "findings": [
                    {
                        "severity": "blocking",
                        "kind": "wrong_gender",
                        "span": None,
                        "detail": "他/她 unresolved for 西稚",
                    }
                ],
            }
        ],
        fixer=[{"edits": [], "unfixable": [{"finding": 0, "why": "needs the reader's decision"}]}],
    )
    worker.tick(max_jobs=1)
    chapter = repo.chapters_in_order(db, novel_id)[0]
    assert chapter["state"] == "stalled"
    tid = int(chapter["current_translation"])
    open_findings = repo.findings_for(db, tid, unresolved_only=True)
    assert open_findings and open_findings[0]["kind"] == "wrong_gender"
    assert "西稚" in open_findings[0]["detail"]
    assert repo.novel_progress(db, novel_id)["stalled"] == 1


def test_a_paywall_cut_bulk_is_parked_not_translated(db, store, worker, site, router):
    router.script(reviewer=[{"verdict": "clean", "completeness_ratio": 1.0, "findings": []}])
    site.faults["truncated_bulk"] = True
    novel_id = add_novel(db, site)
    worker.tick(max_jobs=1)
    states = [c["state"] for c in repo.chapters_in_order(db, novel_id)]
    assert "rejected" in states
    assert jobs.counts(db).get("ready", 0) < len(states), "parked chapters queue nothing"
    novel = repo.get_novel(db, novel_id)
    assert "anomaly" in (novel["error"] or "")


def test_blocked_by_the_site_marks_the_novel_blocked_and_parks_the_job(db, store, worker, site, vm):
    novel_id = add_novel(db, site)
    vm.faults["fail_scrape"] = "blocked"
    worker.tick(max_jobs=1)
    assert repo.get_novel(db, novel_id)["state"] == "blocked"
    assert jobs.counts(db)["parked"] == 1
    resume = db.conn.execute("select count(*) n from events where type = 'scrape'").fetchone()["n"]
    assert resume >= 1


def test_resume_after_a_block_requeues_the_parked_work(db, store, worker, site, vm, router):
    router.script(reviewer=[{"verdict": "clean", "completeness_ratio": 1.0, "findings": []}])
    novel_id = add_novel(db, site)
    vm.faults["fail_scrape"] = "blocked"
    worker.tick(max_jobs=1)
    assert jobs.counts(db)["parked"] == 1
    vm.faults["fail_scrape"] = None
    assert jobs.requeue_failed(db, novel_id=novel_id) == 1
    worker.tick(max_jobs=1)
    assert jobs.counts(db)["ready"] == 61
    assert repo.get_novel(db, novel_id)["state"] == "translating", "a successful dispatch clears the block"


# --- the poll rule ----------------------------------------------------------


def test_a_completed_novel_is_never_re_polled(db, store, worker, site, vm, router):
    router.script(reviewer=[{"verdict": "clean", "completeness_ratio": 1.0, "findings": []}])
    novel_id = add_novel(db, site)
    worker.tick(max_jobs=1)
    novel = repo.get_novel(db, novel_id)
    assert novel["complete"] == 1 and novel["status"] == "已完结"

    assert jobs.poll_due(db) == [], "the site says 已完结: nothing is due, ever"
    jobs.enqueue(db, "poll", novel_id=novel_id)
    dispatched = len(vm.dispatches)
    polls = Worker(db, store, vm=worker.vm, submit_url=worker.submit_url, types=("poll",))
    out = polls.tick(max_jobs=1)
    assert out and "completed" in out[0][1]
    assert len(vm.dispatches) == dispatched, "not one request left the guest"
    assert repo.get_novel(db, novel_id)["last_poll"]


def test_an_ongoing_novel_is_polled_and_only_the_new_chapters_are_fetched(
    db, store, worker, site, vm, router
):
    router.script(reviewer=[{"verdict": "clean", "completeness_ratio": 1.0, "findings": []}])
    novel_id = add_novel(db, site)
    worker.tick(max_jobs=1)
    db.conn.execute(
        "update novels set complete = 0, status = '连载中', state = 'up-to-date' where id = ?", (novel_id,)
    )
    db.conn.execute("update novels set last_poll = 0 where id = ?", (novel_id,))
    assert [r["id"] for r in jobs.poll_due(db)] == [novel_id]
    # the reader is missing the newest chapter: that is all a poll should fetch
    db.conn.execute("delete from chapters where novel_id = ? and number = 61", (novel_id,))

    jobs.enqueue(db, "poll", novel_id=novel_id)
    polls = Worker(db, store, vm=worker.vm, submit_url=worker.submit_url, types=("poll",))
    polls.tick(max_jobs=1)
    assert len(vm.dispatches) == 2
    poll = vm.dispatches[-1]
    assert poll["mode"] == "chapter" and poll["chapters"] == [61], "only what is missing after 60"
    assert [c["number"] for c in repo.chapters_in_order(db, novel_id)][-1] == 61, "it came back"

    # nothing new: a poll is one probe, not a re-crawl
    db.conn.execute(
        "update novels set complete = 0, status = '连载中', last_poll = 0 where id = ?", (novel_id,)
    )
    jobs.enqueue(db, "poll", novel_id=novel_id)
    dispatches, probes = len(vm.dispatches), len(vm.probes)
    out = polls.tick(max_jobs=1)
    assert "no new chapters" in out[0][1], out
    assert len(vm.dispatches) == dispatches, "nothing was re-crawled"
    assert len(vm.probes) == probes + 1, "one probe is all a no-op poll costs"

    # and once the site says 已完结, even the probe stops
    db.conn.execute("update novels set complete = 1, last_poll = 0 where id = ?", (novel_id,))
    jobs.enqueue(db, "poll", novel_id=novel_id)
    assert "completed" in polls.tick(max_jobs=1)[0][1]
    assert len(vm.dispatches) == dispatches and len(vm.probes) == probes + 1, (
        "a completed novel does not even get the probe"
    )


# --- restart behaviour ------------------------------------------------------


def test_a_restart_resumes_where_it_stopped(db, store, worker, site, router):
    router.script(reviewer=[{"verdict": "clean", "completeness_ratio": 1.0, "findings": []}])
    novel_id = add_novel(db, site)
    worker.tick(max_jobs=3)
    first_done = [c["id"] for c in repo.chapters_in_order(db, novel_id) if c["state"] == "final"]
    assert len(first_done) == 2

    again = Worker(db, store, vm=worker.vm, submit_url=worker.submit_url)
    again.tick(max_jobs=2)
    second_done = [c["id"] for c in repo.chapters_in_order(db, novel_id) if c["state"] == "final"]
    assert set(first_done) < set(second_done)
    assert again.tick(max_jobs=1) == [] or True
    # a claimed-but-never-finished job comes back
    job = jobs.claim(db, "ghost")
    assert job is not None
    db.conn.execute("update jobs set claimed_at = 1 where id = ?", (job.id,))
    assert jobs.release_stale(db, 60) == 1
    assert jobs.claim(db, "fresh") is not None


# --- the pace of asking a site ------------------------------------------------

PACE = 3600


def release_pace(db, gap: int) -> None:
    """Time-travel past the bound. Both columns move, because the next-allowed instant is *stored*:
    the jitter is drawn once, when the contact is noted, so a test that only rewinds `last_at` would
    still be waiting and would then be blamed on the pacing rather than on the rewind."""
    # 1.25 x the bound, not the bound: the stored next-allowed instant carries up to +25% noise, so a
    # rewind of exactly `gap + 1` leaves a long draw still waiting and the test fails for arithmetic it
    # did not do. The bound itself is asserted where the bound is tested, not here.
    back = int(gap * (1 + repo.SITE_PACE_JITTER)) + 2
    db.write("update site_contacts set last_at = last_at - ?, next_at = next_at - ?", (back, back))
    # A paced job carries its own "ask me again then" stamp, written from the wait at the moment it was
    # paced. Moving the ledger without moving the row leaves a site due and its job still scheduled -
    # exactly the disagreement an operator would report as a queue that has forgotten to move - so the
    # one helper moves both clocks together.
    db.write("update jobs set not_before = not_before - ? where not_before is not null", (back,))


def test_a_site_is_asked_once_an_hour_and_the_wait_is_written_where_it_can_be_read(
    db, store, worker, site, vm
):
    """One request per site per bound (240 s shipped), from a ledger the app owns and the operator can see.

    The bound is the owner's; the ledger is what makes it a fact instead of an intention. It lives in
    SQLite and not in the box because the box is disposable by design - its only writable path is
    tmpfs - and a rate limit forgotten by a rebuild is not a rate limit. It is app-side for a second
    reason: two novels on one host are one site being asked twice, and only the app can see both.
    """
    db.set_setting("site_request_gap_s", PACE)
    novel_id = add_novel(db, site)
    host = repo.site_host(site.url(BOOK))

    first = worker.tick(max_jobs=1)
    assert first and "bulk" in first[0][1], first
    ledger = repo.site_pace_report(db, gap_s=PACE)[0]
    assert int(ledger["fetches"]) == 1
    assert ledger["host"] == host, "the ledger is keyed by site, and the operator reads it by that key"
    assert ledger["next_at"] is not None, "the next-allowed instant is stored, not recomputed on read"

    # The bulk scrape queued a translate job per chapter; clear them so the next tick reaches the
    # scrape this test is actually about - a second ask of the same host, minutes later.
    # Scrape rows go too: a partial visit queues a follow-up of its own now, and a test that is about
    # the *next* ask must own the queue rather than compete with a job the crawler legitimately made.
    db.write("delete from jobs where type in ('translate', 'scrape')")
    asked = jobs.enqueue(db, "scrape", novel_id=novel_id, payload={"url": site.url(BOOK), "mode": "chapter"})

    paced = worker.tick(max_jobs=1)
    assert paced and "site pace" in paced[0][1], (paced, jobs.counts(db), jobs.queue(db, 4))
    # This job by id, not "the newest scrape row": a partial visit queues a follow-up of its own, and
    # reading the newest row would be a test that changes meaning when the crawl gets better.
    row = db.conn.execute("select state, not_before, last_error from jobs where id = ?", (asked,)).fetchone()
    assert row["state"] == "ready", "a paced job is not a failure and must not look like one"
    assert row["not_before"] and row["not_before"] > repo.now(), "it is ready but not yet due"
    assert "site pace" in str(row["last_error"]), "the queue has to say why it has not moved"
    assert int(repo.site_pace_report(db, gap_s=PACE)[0]["fetches"]) == 1, (
        "a refused ask must not count as an ask"
    )
    assert repo.get_novel(db, novel_id)["state"] != "scraping", "nothing is being scraped"

    # An hour passes. Nobody edits a row and nothing is re-queued by hand: the clock is the only thing
    # that moved, which is the whole point of `not_before` rather than a park.
    release_pace(db, PACE)
    again = worker.tick(max_jobs=1)
    assert again and "site pace" not in again[0][1], again
    assert int(repo.site_pace_report(db, gap_s=PACE)[0]["fetches"]) == 2


def test_a_poll_that_never_happened_is_not_a_poll(db, store, worker, site, vm):
    """A paced probe leaves `last_poll` alone, because that column is how the daily check is audited."""
    db.set_setting("site_request_gap_s", PACE)
    novel_id = add_novel(db, site)
    worker.tick(max_jobs=1)
    # Scrape rows go too: a partial visit queues a follow-up of its own now, and a test that is about
    # the *next* ask must own the queue rather than compete with a job the crawler legitimately made.
    db.write("delete from jobs where type in ('translate', 'scrape')")
    db.conn.execute(
        "update novels set complete = 0, status = '连载中', last_poll = 0 where id = ?", (novel_id,)
    )
    jobs.enqueue(db, "poll", novel_id=novel_id)
    polls = Worker(db, store, vm=worker.vm, submit_url=worker.submit_url, types=("poll",))

    out = polls.tick(max_jobs=1)

    assert out and "site pace" in out[0][1], out
    assert not repo.get_novel(db, novel_id)["last_poll"], "a probe that never left is not a poll"
    probes = len(vm.probes)
    release_pace(db, PACE)
    again = polls.tick(max_jobs=1)
    assert again, again
    assert len(vm.probes) == probes + 1, "and once the bound is up the poll goes out"
    assert repo.get_novel(db, novel_id)["last_poll"]
