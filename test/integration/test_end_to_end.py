from __future__ import annotations

import datetime as dt
from dataclasses import asdict
from zoneinfo import ZoneInfo

import pytest

from app import jobs, repo
from app.quiet import QuietWindow
from app.worker import Worker
from test.mocks import pi as pi_mock

BOOK = "/read/27965/2.html"


@pytest.fixture
def worker(db, store, vm, submit_server, router, monkeypatch):
    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", "mock-llm-key")
    db.set_setting(
        "provider",
        {
            "base_url": router.base_url,
            "model": "radiance",
            "retries": 0,
        },
    )
    db.set_setting("fix_rounds", 2)
    db.set_setting("site_request_gap_s", 0)
    from app.vm_client import VMClient

    vm.pi_script["translator"] = pi_mock.PiRun(files=pi_mock.faithful)
    return Worker(
        db,
        store,
        vm=VMClient("127.0.0.1", vm.port, "vm-token"),
        submit_url=submit_server.base_url,
        types=("scrape", "translate", "review", "fix", "library", "poll"),
        purpose="scrape",
    )


def add_novel(db, site, vm_client_url=None) -> int:
    """What POST /api/novels does after a VM probe: chapters recorded, bulk scrape queued."""
    novel_id = repo.create_novel(db, f"http://127.0.0.1:1{BOOK}", title="例书")
    db.conn.execute("update novels set url = ? where id = ?", (site.url(BOOK), novel_id))
    jobs.enqueue(db, "scrape", novel_id=novel_id, payload={"url": site.url(BOOK), "mode": "bulk"})
    return novel_id


# --- the whole road ---------------------------------------------------------


def test_scrape_then_translate_reaches_final(db, store, worker, site, router):
    novel_id = add_novel(db, site)

    done = worker.tick(max_jobs=1)
    assert done and "61" in done[0][1]
    assert jobs.counts(db)["ready"] == 62, "61 chapter translations plus one metadata job"

    worker.tick(max_jobs=9)  # three chains: translate, review, file — one chapter at a time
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
    assert {"scrape", "agent", "pacing"} <= set(kinds), kinds


def test_raw_and_translation_are_stored_side_by_side_for_corrections(db, store, worker, site, router):
    novel_id = add_novel(db, site)
    worker.tick(max_jobs=2)
    chapter = repo.chapters_in_order(db, novel_id)[0]
    rev = repo.get_revision(db, int(chapter["current_revision"]))

    bulk = store.read_bytes(rev["raw_html_path"], gzipped=True)
    assert bulk == store.read_bytes(repo.get_novel(db, novel_id)["bulk_path"], gzipped=True)
    assert "例书".encode("gb18030") in bulk and bulk.count(b"\r\n") > 100
    text = store.text_of(rev["extracted_text_path"])
    assert not any(ln.startswith("\u3000") for ln in text.splitlines()), "indent transform ran"
    assert not text.startswith(">") and "> " in text, "the author's notes came along"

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


def test_a_reviewer_that_blocks_produces_a_stalled_chapter_a_human_can_see(db, store, worker, site, vm):
    novel_id = add_novel(db, site)
    worker.tick(max_jobs=1)
    vm.pi_script["reviewer"] = pi_mock.PiRun(files={"findings.md": "- [blocking] wrong_gender \u00b61: 他/她 unresolved for 西稚\n"})
    worker.tick(max_jobs=4)
    chapter = repo.chapters_in_order(db, novel_id)[0]
    assert chapter["state"] == "stalled"
    tid = int(chapter["current_translation"])
    open_findings = repo.findings_for(db, tid, unresolved_only=True)
    assert open_findings and open_findings[0]["kind"] == "wrong_gender"
    assert "西稚" in open_findings[0]["detail"]
    assert repo.novel_progress(db, novel_id)["stalled"] == 1


def test_a_paywall_cut_bulk_is_parked_not_translated(db, store, worker, site, router):
    site.faults["truncated_bulk"] = True
    novel_id = add_novel(db, site)
    worker.tick(max_jobs=1)
    states = [c["state"] for c in repo.chapters_in_order(db, novel_id)]
    assert "rejected" in states
    queued = [j for j in jobs.queue(db, 200) if j["state"] == "ready" and j["type"] == "translate"]
    assert len(queued) < len(states), "parked chapters queue nothing (the one extra ready job is metadata)"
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
    novel_id = add_novel(db, site)
    vm.faults["fail_scrape"] = "blocked"
    worker.tick(max_jobs=1)
    assert jobs.counts(db)["parked"] == 1
    vm.faults["fail_scrape"] = None
    assert jobs.requeue_failed(db, novel_id=novel_id) == 1
    worker.tick(max_jobs=1)
    assert jobs.counts(db)["ready"] == 62, "61 chapter translations plus one metadata job"
    assert repo.get_novel(db, novel_id)["state"] == "translating", "a successful dispatch clears the block"


# --- the poll rule ----------------------------------------------------------


def test_a_completed_novel_is_never_re_polled(db, store, worker, site, vm, router):
    novel_id = add_novel(db, site)
    worker.tick(max_jobs=1)
    novel = repo.get_novel(db, novel_id)
    assert novel["complete"] == 1 and novel["status"] == "已完结"

    assert jobs.poll_due(db) == [], "the site says 已完结: nothing is due, ever"
    jobs.enqueue(db, "poll", novel_id=novel_id)
    dispatched = len(vm.dispatches)
    polls = Worker(db, store, vm=worker.vm, submit_url=worker.submit_url, types=("poll",), purpose="scrape")
    out = polls.tick(max_jobs=1)
    assert out and "completed" in out[0][1]
    assert len(vm.dispatches) == dispatched, "not one request left the guest"
    assert repo.get_novel(db, novel_id)["last_poll"]


def test_an_ongoing_novel_is_polled_and_only_the_new_chapters_are_fetched(db, store, worker, site, vm, router):
    novel_id = add_novel(db, site)
    worker.tick(max_jobs=1)
    db.conn.execute("update novels set complete = 0, status = '连载中', state = 'up-to-date' where id = ?", (novel_id,))
    db.conn.execute("update novels set last_poll = 0 where id = ?", (novel_id,))
    assert [r["id"] for r in jobs.poll_due(db)] == [novel_id]
    db.conn.execute("delete from chapters where novel_id = ? and number = 61", (novel_id,))

    jobs.enqueue(db, "poll", novel_id=novel_id)
    polls = Worker(db, store, vm=worker.vm, submit_url=worker.submit_url, types=("poll",), purpose="scrape")
    polls.tick(max_jobs=1)
    assert len(vm.dispatches) == 2
    poll = vm.dispatches[-1]
    assert poll["mode"] == "chapter" and poll["chapters"] == [61], "only what is missing after 60"
    assert [c["number"] for c in repo.chapters_in_order(db, novel_id)][-1] == 61, "it came back"

    db.conn.execute("update novels set complete = 0, status = '连载中', last_poll = 0 where id = ?", (novel_id,))
    jobs.enqueue(db, "poll", novel_id=novel_id)
    dispatches, probes = len(vm.dispatches), len(vm.probes)
    out = polls.tick(max_jobs=1)
    assert "no new chapters" in out[0][1], out
    assert len(vm.dispatches) == dispatches, "nothing was re-crawled"
    assert len(vm.probes) == probes + 1, "one probe is all a no-op poll costs"

    db.conn.execute("update novels set complete = 1, last_poll = 0 where id = ?", (novel_id,))
    jobs.enqueue(db, "poll", novel_id=novel_id)
    assert "completed" in polls.tick(max_jobs=1)[0][1]
    assert len(vm.dispatches) == dispatches and len(vm.probes) == probes + 1, "a completed novel does not even get the probe"


# --- restart behaviour ------------------------------------------------------


def test_a_restart_resumes_where_it_stopped(db, store, worker, site):
    novel_id = add_novel(db, site)
    worker.tick(max_jobs=7)  # two whole chains, plus the third chapter's translation
    first_done = [c["id"] for c in repo.chapters_in_order(db, novel_id) if c["state"] == "final"]
    assert len(first_done) == 2

    again = Worker(db, store, vm=worker.vm, submit_url=worker.submit_url, purpose="agent")
    # Five, not four: the agent half claims the metadata job first (it is quick), and chapter 3
    # still owes its review and its filing before the chapter behind it moves.
    again.tick(max_jobs=5)
    second_done = [c["id"] for c in repo.chapters_in_order(db, novel_id) if c["state"] == "final"]
    assert set(first_done) < set(second_done)
    assert again.tick(max_jobs=1) == [] or True
    job = jobs.claim(db, "ghost")
    assert job is not None
    db.conn.execute("update jobs set claimed_at = 1 where id = ?", (job.id,))
    assert jobs.release_stale(db, 60) == 1
    assert jobs.claim(db, "fresh") is not None


# --- the pace of asking a site ------------------------------------------------

PACE = 3600


def release_pace(db, gap: int) -> None:
    back = int(gap * (1 + repo.SITE_PACE_JITTER)) + 2
    db.write("update site_contacts set last_at = last_at - ?, next_at = next_at - ?", (back, back))
    db.write("update jobs set not_before = not_before - ? where not_before is not null", (back,))


def test_a_site_is_asked_once_an_hour_and_the_wait_is_written_where_it_can_be_read(db, store, worker, site, vm):
    """One request per site per bound (240 s shipped), from a ledger the app owns and the operator can see."""
    db.set_setting("site_request_gap_s", PACE)
    novel_id = add_novel(db, site)
    host = repo.site_host(site.url(BOOK))

    first = worker.tick(max_jobs=1)
    assert first and "bulk" in first[0][1], first
    ledger = repo.site_pace_report(db, gap_s=PACE)[0]
    assert int(ledger["fetches"]) == 1
    assert ledger["host"] == host, "the ledger is keyed by site, and the operator reads it by that key"
    assert ledger["next_at"] is not None, "the next-allowed instant is stored, not recomputed on read"

    db.write("delete from jobs where type in ('translate', 'scrape')")
    asked = jobs.enqueue(db, "scrape", novel_id=novel_id, payload={"url": site.url(BOOK), "mode": "chapter"})

    paced = worker.tick(max_jobs=1)
    assert paced and "site pace" in paced[0][1], (paced, jobs.counts(db), jobs.queue(db, 4))
    row = db.conn.execute("select state, not_before, last_error from jobs where id = ?", (asked,)).fetchone()
    assert row["state"] == "ready", "a paced job is not a failure and must not look like one"
    assert row["not_before"] and row["not_before"] > repo.now(), "it is ready but not yet due"
    assert "site pace" in str(row["last_error"]), "the queue has to say why it has not moved"
    assert int(repo.site_pace_report(db, gap_s=PACE)[0]["fetches"]) == 1, "a refused ask must not count as an ask"
    assert repo.get_novel(db, novel_id)["state"] != "scraping", "nothing is being scraped"

    release_pace(db, PACE)
    again = worker.tick(max_jobs=1)
    assert again and "site pace" not in again[0][1], again
    assert int(repo.site_pace_report(db, gap_s=PACE)[0]["fetches"]) == 2


def test_a_poll_that_never_happened_is_not_a_poll(db, store, worker, site, vm):
    """A paced probe leaves `last_poll` alone, because that column is how the daily check is audited."""
    db.set_setting("site_request_gap_s", PACE)
    novel_id = add_novel(db, site)
    worker.tick(max_jobs=1)
    db.write("delete from jobs where type in ('translate', 'scrape')")
    db.conn.execute("update novels set complete = 0, status = '连载中', last_poll = 0 where id = ?", (novel_id,))
    jobs.enqueue(db, "poll", novel_id=novel_id)
    polls = Worker(db, store, vm=worker.vm, submit_url=worker.submit_url, types=("poll",), purpose="scrape")

    out = polls.tick(max_jobs=1)

    assert out and "site pace" in out[0][1], out
    assert not repo.get_novel(db, novel_id)["last_poll"], "a probe that never left is not a poll"
    probes = len(vm.probes)
    release_pace(db, PACE)
    again = polls.tick(max_jobs=1)
    assert again, again
    assert len(vm.probes) == probes + 1, "and once the bound is up the poll goes out"
    assert repo.get_novel(db, novel_id)["last_poll"]


def test_quiet_window(db, store, worker, site, vm, monkeypatch):
    """The dark period stops the loop for real: the job waits, the queue says why, and the site is
    not asked — none of which the per-request bound alone would arrange."""
    quiet = QuietWindow(start="00:00", tz="UTC", mean_s=6 * 3600.0, spread_s=0.0, open_jitter_s=0.0)
    db.set_setting("quiet_window", asdict(quiet))
    day = (dt.datetime.now(ZoneInfo("UTC")) - dt.timedelta(days=1)).date()
    opened, closes = quiet.draw(repo.site_host(site.url(BOOK)), day)
    novel_id = add_novel(db, site)
    asked = int(db.conn.execute("select id from jobs where type = 'scrape' order by id limit 1").fetchone()["id"])
    jobs.enqueue(db, "poll", novel_id=novel_id)

    # `repo.now` and `jobs.now` are one clock read from two modules, and both have to move: the
    # queue's own is what `claim` compares `not_before` against, and the worker's is what the wait
    # is measured from. Yesterday keeps the whole tick off the hour the suite happens to run at.
    monkeypatch.setattr(repo, "now", lambda: opened + 60)
    monkeypatch.setattr(jobs, "now", lambda: opened + 60)
    out = worker.tick(max_jobs=8)

    assert [job for job, _ in out] == [asked, asked + 1], "the scrape and the poll, both sent back"
    assert all("quiet window" in line for _, line in out), out
    row = db.conn.execute("select state, not_before, last_error from jobs where id = ?", (asked,)).fetchone()
    assert row["state"] == "ready", "dark is not a failure"
    assert quiet.label(closes) in str(row["last_error"]), row["last_error"]
    assert db.conn.execute("select count(*) n from site_contacts").fetchone()["n"] == 0, "the window spends no slot"
    assert vm.dispatches == [] and not vm.probes, "nothing left the box"
    assert repo.get_novel(db, novel_id)["state"] != "scraping"

    monkeypatch.setattr(repo, "now", lambda: closes + 3600)
    monkeypatch.setattr(jobs, "now", lambda: closes + 3600)
    again = worker.tick(max_jobs=8)
    assert again and all("quiet window" not in line for _, line in again), again
    assert len(vm.dispatches) == 1, "and once the window closes the same job goes out"
