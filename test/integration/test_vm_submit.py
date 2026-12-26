"""App <-> scraper-VM contract over real HTTP: dispatch out, raw chapters back."""

from __future__ import annotations

import tempfile

import httpx
import pytest

from app import jobs, repo
from app.doctor import (
    check_agent_model_key,
    check_agent_router,
    check_vm,
    check_vm_firewall,
)
from app.env import Config
from app.llm import Provider
from app.pipeline import anomaly
from app.vm_client import VMClient, VMError
from app.worker import Worker
from test.mocks.llm_server import MOCK_KEY

BOOK_URL_TPL = "/read/27965/2.html"


@pytest.fixture
def vm_client(vm) -> VMClient:
    return VMClient("127.0.0.1", vm.port, "vm-token")


# --- dispatch ---------------------------------------------------------------


def test_probe_round_trip(vm_client, site):
    out = vm_client.probe(site.url("/read/27965/2.html"))
    assert out["title"] == "例书" and out["author"] == "示例作者"
    assert len(out["chapters"]) == 62
    assert out["bulk_links"], "the VM discovered the download links"
    assert out["site_id"] == "shape_a"


def test_wrong_token_is_a_401_the_app_reports_verbatim(vm, site):
    bad = VMClient("127.0.0.1", vm.port, "not-the-token")
    with pytest.raises(VMError) as exc:
        bad.probe(site.url("/read/27965/2.html"))
    assert exc.value.status == 401 and "ARMARIUM_SUBMIT_TOKEN" in exc.value.reason


def test_unreachable_vm_is_a_clear_error_not_a_hang(site):
    dead = VMClient("127.0.0.1", 1, "token", timeout=2.0)
    with pytest.raises(VMError) as exc:
        dead.healthz()
    assert "not answering" in exc.value.reason


# --- submit -----------------------------------------------------------------


def test_scrape_submission_lands_as_chapters_and_queued_work(db, store, vm, vm_client, submit_server, site):
    novel_id = repo.create_novel(db, site.url("/read/27965/"), title="例书")
    out = vm_client.dispatch_scrape(novel_id=novel_id, url=site.url(BOOK_URL_TPL), mode="bulk", submit_to=submit_server.base_url)
    assert out["submitted"] is True and out["chapters"] == 61, "bulk: 61 chapters in one dispatch"

    chapters = repo.chapters_in_order(db, novel_id)
    assert len(chapters) == 61
    assert [c["number"] for c in chapters[:5]] == [1, 2, 3, 4, 5]
    assert all(c["current_revision"] for c in chapters)
    assert all(c["state"] == "extracted" for c in chapters)
    assert jobs.counts(db)["ready"] == 62, "61 chapter translations plus one metadata job"
    first = jobs.queue(db, 3)
    assert first[0]["type"] == "metadata" and first[0]["chapter_id"] is None, "metadata goes first: it is quick"
    assert [j["chapter_id"] for j in first[1:]] == [c["id"] for c in chapters[:2]], "then the chapters, in reading order"

    rev = repo.get_revision(db, int(chapters[0]["current_revision"]))
    assert rev["raw_html_path"] and rev["extracted_text_path"]
    assert "第1章" not in store.text_of(rev["extracted_text_path"])
    assert len(store.read_bytes(rev["raw_html_path"], gzipped=True)) > 10_000
    novel = repo.get_novel(db, novel_id)
    assert novel["state"] == "translating", "the scrape is done, the pipeline is in flight"
    assert novel["progress"] == "61 chapters stored, 0 done, 62 queued", "the metadata job counts too"
    assert novel["last_poll"]


def test_bulk_blob_is_kept_for_re_splitting(db, store, vm, vm_client, submit_server, site):
    novel_id = repo.create_novel(db, site.url("/read/27965/"))
    vm_client.dispatch_scrape(novel_id=novel_id, url=site.url(BOOK_URL_TPL), mode="bulk", submit_to=submit_server.base_url)
    row = db.conn.execute("select * from novels where id = ?", (novel_id,)).fetchone()
    assert row["bulk_path"], "the TXT itself stays on disk so a bad split can be redone"
    assert len(store.read_bytes(row["bulk_path"], gzipped=True)) > 100_000


def test_chapter_mode_submits_only_what_was_asked(db, store, vm, vm_client, submit_server, site):
    novel_id = repo.create_novel(db, site.url("/read/27965/"))
    out = vm_client.dispatch_scrape(
        novel_id=novel_id,
        url=site.url(BOOK_URL_TPL),
        mode="chapter",
        chapters=[1, 2],
        submit_to=submit_server.base_url,
    )
    assert out["chapters"] == 2
    assert [c["number"] for c in repo.chapters_in_order(db, novel_id)] == [1, 2]


def test_rescrape_is_idempotent_and_adds_a_revision(db, store, vm, vm_client, submit_server, site):
    novel_id = repo.create_novel(db, site.url("/read/27965/"))
    vm_client.dispatch_scrape(
        novel_id=novel_id,
        url=site.url(BOOK_URL_TPL),
        mode="chapter",
        chapters=[1],
        submit_to=submit_server.base_url,
    )
    first = repo.chapters_in_order(db, novel_id)
    before = db.conn.execute("select count(*) n from chapter_revisions").fetchone()["n"]
    vm_client.dispatch_scrape(
        novel_id=novel_id,
        url=site.url(BOOK_URL_TPL),
        mode="chapter",
        chapters=[1],
        submit_to=submit_server.base_url,
    )
    after = db.conn.execute("select count(*) n from chapter_revisions").fetchone()["n"]
    assert after == before, "identical bytes -> identical revision, no duplicates"
    assert len(repo.chapters_in_order(db, novel_id)) == len(first) == 1


def _make_final(db, store, novel_id: int, chapter_id: int) -> int:
    """The state a chapter is in once the agent path has accepted it."""
    rev = db.conn.execute("select id from chapter_revisions where chapter_id = ?", (chapter_id,)).fetchone()
    _, path = store.put_text("translations", novel_id, "once upon a time")
    tid = repo.add_translation(db, chapter_id, int(rev["id"]), model="m", prompt_version="p", target_path=path, status="final")
    repo.set_current_translation(db, chapter_id, tid)
    repo.set_chapter_state(db, chapter_id, "final")
    return tid


def test_rescraping_a_translated_chapter_does_not_re_queue_it(db, store, vm, vm_client, submit_server, site):
    """Identical text is not new work: the chapter keeps its state and pays for no second run."""
    novel_id = repo.create_novel(db, site.url("/read/27965/"))
    vm_client.dispatch_scrape(
        novel_id=novel_id,
        url=site.url(BOOK_URL_TPL),
        mode="chapter",
        chapters=[1],
        submit_to=submit_server.base_url,
    )
    cid = int(repo.chapters_in_order(db, novel_id)[0]["id"])
    row = db.conn.execute("select id from jobs where chapter_id = ? and type = 'translate'", (cid,)).fetchone()
    jobs.finish(db, int(row["id"]), ok=True)
    _make_final(db, store, novel_id, cid)

    vm_client.dispatch_scrape(
        novel_id=novel_id,
        url=site.url(BOOK_URL_TPL),
        mode="chapter",
        chapters=[1],
        submit_to=submit_server.base_url,
    )

    state = db.conn.execute("select state from chapters where id = ?", (cid,)).fetchone()["state"]
    queued = db.conn.execute("select count(*) n from jobs where chapter_id = ? and state in ('ready','claimed')", (cid,)).fetchone()["n"]
    assert state == "final", f"a final chapter was moved back to {state!r} by a no-op rescrape"
    assert queued == 0, "a chapter that is already translated was queued for translation again"


def test_changed_text_still_requeues_the_chapter(db, store, vm, vm_client, submit_server, site):
    """The guard is on the text, not on the chapter: a real edit is new work."""
    novel_id = repo.create_novel(db, site.url("/read/27965/"))
    vm_client.dispatch_scrape(
        novel_id=novel_id,
        url=site.url(BOOK_URL_TPL),
        mode="chapter",
        chapters=[1],
        submit_to=submit_server.base_url,
    )
    cid = int(repo.chapters_in_order(db, novel_id)[0]["id"])
    row = db.conn.execute("select id from jobs where chapter_id = ? and type = 'translate'", (cid,)).fetchone()
    jobs.finish(db, int(row["id"]), ok=True)
    _make_final(db, store, novel_id, cid)
    db.write("update chapters set content_hash = 'stale' where id = ?", (cid,))

    vm_client.dispatch_scrape(
        novel_id=novel_id,
        url=site.url(BOOK_URL_TPL),
        mode="chapter",
        chapters=[1],
        submit_to=submit_server.base_url,
    )

    state = db.conn.execute("select state from chapters where id = ?", (cid,)).fetchone()["state"]
    assert state == "extracted", state
    assert (
        db.conn.execute("select count(*) n from jobs where chapter_id = ? and type = 'translate' and state = 'ready'", (cid,)).fetchone()[
            "n"
        ]
        == 1
    )


def test_a_partial_visit_queues_the_rest_of_the_book(db, store, vm, vm_client, submit_server, site):
    """One visit is not a book."""
    novel_id = repo.create_novel(db, site.url("/read/27965/"))
    out = vm_client.dispatch_scrape(
        novel_id=novel_id,
        url=site.url(BOOK_URL_TPL),
        mode="chapter",
        chapters=[1, 2],
        limit=2,
        submit_to=submit_server.base_url,
    )
    assert out["chapters"] == 2
    scrapes = [j for j in jobs.queue(db, 300) if j["type"] == "scrape"]
    assert len(scrapes) == 1, "the rest of the book is queued rather than silently absent"
    payload = scrapes[0]["payload"]
    assert payload["mode"] == "chapters" and payload["chapters"] == list(range(3, 62)), payload
    assert payload["adapter"] == "shape_a", "and it names its adapter, like every other dispatch"
    assert any("still missing" in e["message"] for e in db.recent_events(20, novel_id))

    db.write("delete from jobs where type = 'scrape'")
    vm_client.dispatch_scrape(
        novel_id=novel_id,
        url=site.url(BOOK_URL_TPL),
        mode="chapter",
        chapters=[1],
        limit=1,
        submit_to=submit_server.base_url,
    )
    assert not [j for j in jobs.queue(db, 300) if j["type"] == "scrape"], (
        "no progress means no next visit: a person decides whether the site is holding back"
    )
    assert any("stored no text" in e["message"] for e in db.recent_events(20, novel_id))


def test_a_probed_book_still_queues_the_rest_after_a_bounded_visit(db, store, vm, vm_client, submit_server, site):
    """The probe writes the whole chapter list before anything is fetched, so "have this chapter" cannot mean "has a row".

    This is the order the product actually runs in — activate, probe, upsert every number, queue one
    bounded visit — and with rows as the measure the follow-up comes back empty and the book stops at
    whatever one visit fetched.
    """
    novel_id = repo.create_novel(db, site.url("/read/27965/"))
    probe = vm_client.probe(site.url(BOOK_URL_TPL), "shape_a")
    for c in probe["chapters"]:
        repo.upsert_chapter(db, novel_id, number=c.get("number"), title=c.get("title"), url=c.get("url"), kind=c.get("kind"))
    listed = [c["number"] for c in probe["chapters"] if c.get("number") is not None]
    assert len(listed) > 2, "a book with two chapters proves nothing about the rest of it"

    vm_client.dispatch_scrape(
        novel_id=novel_id,
        url=site.url(BOOK_URL_TPL),
        mode="chapters",
        chapters=listed[:2],
        limit=2,
        submit_to=submit_server.base_url,
    )
    scrapes = [j for j in jobs.queue(db, 300) if j["type"] == "scrape"]
    assert len(scrapes) == 1, "the rows existed and nothing was queued: the book would stop here"
    assert scrapes[0]["payload"]["chapters"] == listed[2:], scrapes[0]["payload"]["chapters"][:8]


def test_the_worker_tells_the_guest_how_long_a_visit_may_take(db, store, vm, vm_client, submit_server, site):
    """`scrape_visit_budget_s` reaches the guest on every dispatch."""
    db.set_setting("scrape_visit_budget_s", 420)
    novel_id = repo.create_novel(db, site.url("/read/27965/"))
    worker = Worker(
        db,
        store,
        vm=vm_client,
        submit_url=submit_server.base_url,
        name="pace-test",
        types=("scrape",),
        purpose="scrape",
        log=lambda m: db.event("worker", m),
    )
    jobs.enqueue(db, "scrape", novel_id=novel_id, payload={"url": site.url(BOOK_URL_TPL), "mode": "chapters"})
    worker.tick(max_jobs=1)
    sent = vm.dispatches[-1]
    assert sent["budget_s"] == 420, "the visit travels with its own deadline"
    assert sent["limit"] == db.setting("scrape_batch"), "and with its page cap"


def test_a_scrape_job_that_names_its_pages_gets_those_pages(db, store, vm, vm_client, submit_server, site):
    novel_id = repo.create_novel(db, site.url("/read/27965/"))
    jobs.enqueue(
        db,
        "scrape",
        novel_id=novel_id,
        payload={"url": site.url(BOOK_URL_TPL), "mode": "chapters", "chapters": [5, 6]},
    )
    worker = Worker(
        db,
        store,
        vm=vm_client,
        submit_url=submit_server.base_url,
        name="chapter-list",
        types=("scrape",),
        purpose="scrape",
        log=lambda m: db.event("worker", m),
    )
    out = worker.tick(max_jobs=1)
    assert vm.dispatches[-1]["chapters"] == [5, 6], "the list reaches the guest"
    assert vm.dispatches[-1]["mode"] == "chapters", "and so does the mode the job asked for"
    assert out and "chapters" in out[0][1], f"the queue must describe the run it ran: {out}"
    stored = [c["number"] for c in repo.chapters_in_order(db, novel_id)]
    assert stored == [5, 6], f"a crawl with no position restarts at page 1 every visit: {stored}"


def test_a_follow_up_dispatch_only_fetches_chapters_still_missing(db, store, vm, vm_client, submit_server, site):
    """A follow-up's list was computed when the previous visit submitted; dispatch re-checks
    what is stored now, so chapters an intervening visit fetched are not read again."""
    db.set_setting("site_request_gap_s", 0)
    novel_id = repo.create_novel(db, site.url("/read/27965/"))
    worker = Worker(db, store, vm=vm_client, submit_url=submit_server.base_url, name="follow-up", types=("scrape",), purpose="scrape")
    jobs.enqueue(db, "scrape", novel_id=novel_id, payload={"url": site.url(BOOK_URL_TPL), "mode": "chapters", "chapters": [1, 2]})
    worker.tick(max_jobs=1)
    assert vm.dispatches[-1]["chapters"] == [1, 2]

    db.write("delete from jobs where type = 'scrape'")
    jobs.enqueue(db, "scrape", novel_id=novel_id, payload={"url": site.url(BOOK_URL_TPL), "mode": "chapters", "chapters": [1, 2, 3]})
    worker.tick(max_jobs=1)
    assert vm.dispatches[-1]["chapters"] == [3], "1 and 2 already have their text"

    db.write("delete from jobs where type = 'scrape'")
    jobs.enqueue(db, "scrape", novel_id=novel_id, payload={"url": site.url(BOOK_URL_TPL), "mode": "chapters", "chapters": [1, 2, 3]})
    out = worker.tick(max_jobs=1)
    assert len(vm.dispatches) == 2, "nothing is dispatched when every named chapter is stored"
    assert "already stored" in out[0][1], out


def test_site_change_parks_the_chapter_instead_of_guessing(db, store, vm, vm_client, submit_server, site):
    novel_id = repo.create_novel(db, site.url("/read/27965/"))
    site.faults["truncated_bulk"] = True
    vm_client.dispatch_scrape(novel_id=novel_id, url=site.url(BOOK_URL_TPL), mode="bulk", submit_to=submit_server.base_url)
    states = {c["state"] for c in repo.chapters_in_order(db, novel_id)}
    assert "rejected" in states, "a paywall-cut TXT is parked, not translated"
    assert "anomaly" in (repo.get_novel(db, novel_id)["error"] or "")
    types = [r["type"] for r in db.recent_events(50, novel_id)]
    assert "anomaly" in types, "the park is in the log the UI reads"


def _submit(submit_server, novel_id, *, title, author="示例作者", number=1):
    """One chapter home from the guest, posted the way the guest really posts it."""
    body = {
        "novel_id": novel_id,
        "adapter": "shape_a@1.0.0",
        "mode": "chapters",
        "meta": {
            "title": title,
            "author": author,
            "chapters_list": [{"number": number, "title": f"第{number}章"}],
        },
        "chapters": [
            {
                "number": number,
                "title": f"第{number}章",
                "url": f"http://127.0.0.1/read/27965/{number + 1}.html",
                "text": f"第{number}章 " + "示例正文。" * 30,
            }
        ],
    }
    r = httpx.post(
        f"{submit_server.base_url}/machine/scrape",
        json=body,
        headers={"authorization": "Bearer vm-token"},
    )
    assert r.status_code == 200, r.text
    return r.json()


def test_a_site_that_turns_out_to_be_a_different_novel_is_flagged(db, store, submit_server):
    novel_id = repo.create_novel(db, "http://127.0.0.1/read/27965/", title="例书", author="示例作者")

    out = _submit(submit_server, novel_id, title="别的小说", author="别的作者")

    assert {"title_changed", "author_changed"} <= {a["kind"] for a in out["anomalies"]}, out["anomalies"]
    row = repo.get_novel(db, novel_id)
    assert anomaly.classify(row["error"]) == "flag", row["error"]
    assert row["title"] == "别的小说", "the site's title is still stored; the flag is what makes it visible"
    assert "anomaly" in [r["type"] for r in db.recent_events(50, novel_id)], "the UI reads the event log"


def test_a_title_that_grew_a_completion_suffix_is_not_a_swapped_novel(db, store, submit_server):
    """Sites append 完结 to the same book. A check that lights up for that is a flag nobody reads twice."""
    novel_id = repo.create_novel(db, "http://127.0.0.1/read/27965/", title="例书", author="示例作者")

    out = _submit(submit_server, novel_id, title="例书（完结）")

    assert out["anomalies"] == [], out["anomalies"]
    assert repo.get_novel(db, novel_id)["error"] is None


def test_a_flag_a_later_visit_supersedes_comes_off_the_novel(db, store, submit_server):
    """`novels.error` must be forgettable, or the library card is red forever."""
    novel_id = repo.create_novel(db, "http://127.0.0.1/read/27965/", title="例书", author="示例作者")

    _submit(submit_server, novel_id, title="别的小说", number=1)
    assert anomaly.classify(repo.get_novel(db, novel_id)["error"]) == "flag"

    _submit(submit_server, novel_id, title="别的小说", number=2)
    assert repo.get_novel(db, novel_id)["error"] is None, "the flag is off, and the card says so"


def test_a_clean_visit_never_forgets_a_failure_it_did_not_cause(db, store, submit_server):
    """The clear is limited to notes the anomaly module wrote, and this is why."""
    novel_id = repo.create_novel(db, "http://127.0.0.1/read/27965/", title="例书", author="示例作者")
    _submit(submit_server, novel_id, title="例书", number=1)
    repo.set_novel_state(db, novel_id, "failed", error="adapter pipeline: the drafter returned nothing")

    _submit(submit_server, novel_id, title="例书", number=2)

    row = repo.get_novel(db, novel_id)
    assert anomaly.classify(row["error"]) == "failure"
    assert "drafter returned nothing" in row["error"]


def test_set_novel_state_can_clear_a_reason_it_is_asked_to_clear():
    from app.db import DB

    with tempfile.TemporaryDirectory() as tmp:
        db = DB.open(f"{tmp}/p.sqlite3")
        try:
            nid = repo.create_novel(db, "http://127.0.0.1/x", title="例书")
            repo.set_novel_state(db, nid, "failed", error="the adapter refused")
            repo.set_novel_state(db, nid, "queued", progress="still queued")
            assert "refused" in repo.get_novel(db, nid)["error"], "a bare state change keeps the reason"
            repo.set_novel_state(db, nid, "queued", clear_error=True)
            assert repo.get_novel(db, nid)["error"] is None
        finally:
            db.conn.close()


# --- the submit listener's own gate ----------------------------------------


def test_submit_requires_the_machine_token(db, store, submit_server):
    assert httpx.get(f"{submit_server.base_url}/machine/healthz").status_code == 401
    ok = httpx.get(f"{submit_server.base_url}/machine/healthz", headers={"authorization": "Bearer vm-token"})
    assert ok.status_code == 200 and ok.json()["ok"] is True


def test_submit_rejects_garbage_with_422_and_leaves_the_db_alone(submit_server):
    r = httpx.post(
        f"{submit_server.base_url}/machine/scrape",
        json={"novel_id": 1},
        headers={"authorization": "Bearer vm-token"},
    )
    assert r.status_code == 422
    assert r.headers.get("content-type", "").startswith("application/json")
    assert "Traceback" not in r.text and 'File "' not in r.text, "no stack traces over the wire"


def test_vm_side_crash_surfaces_as_a_500(db, vm, vm_client, submit_server, site):
    novel_id = repo.create_novel(db, site.url("/read/27965/"))
    vm.faults["fail_scrape"] = "crash"
    with pytest.raises(VMError) as exc:
        vm_client.dispatch_scrape(novel_id=novel_id, url=site.url(BOOK_URL_TPL), submit_to=submit_server.base_url)
    assert exc.value.status == 500
    assert any("crash" in str(j) for j in vm.journal)


def test_blocked_scrape_is_reported_as_blocked_not_retried_forever(db, vm, vm_client, submit_server, site):
    novel_id = repo.create_novel(db, site.url("/read/27965/"))
    vm.faults["fail_scrape"] = "blocked"
    with pytest.raises(VMError) as exc:
        vm_client.dispatch_scrape(novel_id=novel_id, url=site.url(BOOK_URL_TPL), submit_to=submit_server.base_url)
    assert exc.value.status == 409, "the guest says the site refused, the app records it as blocked"
    assert repo.get_novel(db, novel_id)


def test_doctor_names_a_missing_machine_token_before_it_names_the_guest(db, vm, vm_client):
    """The token is the one empty setting every other check survives."""
    from app.doctor import check_submit_token

    cfg = Config(db_path=db.path, submit_token="", vm_ip="127.0.0.1", vm_port=vm.port)
    out = check_submit_token(cfg, vm=vm_client)
    assert out.state == "fail", "a configured guest and no token is a broken system, not a dev box"
    assert "submit listener" in out.detail and "setup.sh" in out.detail

    laptop = Config(db_path=db.path, submit_token="")
    assert check_submit_token(laptop).state == "warn"

    good = Config(db_path=db.path, submit_token="vm-token" + "a" * 32, vm_ip="127.0.0.1", vm_port=vm.port)
    assert check_submit_token(good, vm=vm_client).state == "ok", "the guest answered, so it holds this value"


def test_doctor_reads_the_guest_firewall_report(vm, vm_client):
    active, egress = check_vm_firewall(vm_client)
    assert active.state == "ok" and egress.state == "ok"
    assert check_vm(vm_client).state == "ok"


def test_doctor_reports_a_dead_vm(db):
    dead = VMClient("127.0.0.1", 1, "token", timeout=2.0)
    assert check_vm(dead).state == "fail"


def test_every_dispatch_names_the_adapter_the_novel_was_recorded_with(db, store, vm, vm_client):
    from app.worker import Worker

    novel_id = repo.create_novel(db, "http://127.0.0.1:9/read/27965/", adapter_id="shape_a")
    jobs.enqueue(db, "scrape", novel_id=novel_id, payload={"url": "http://127.0.0.1:9/read/27965/"})
    job = jobs.claim(db, "test", ("scrape",))
    assert job is not None
    worker = Worker(db, store, vm=vm_client, purpose="scrape")
    worker.dispatch(job, mode="bulk")
    sent = vm.dispatches[-1]
    assert sent["adapter"] == "shape_a", sent


def test_a_box_with_no_site_knowledge_is_given_it_before_the_site_is_asked(db, store, vm, vm_client, tmp_path, rehost):
    """A rebuilt guest has no adapters at all, and a scrape must not spend the site's bound finding that out."""
    import pathlib as _pathlib

    from adapters import examples
    from app.adapters_runtime import install
    from app.worker import Worker

    source = _pathlib.Path(examples.shape_a.__file__).with_suffix(".py").read_text()
    source = rehost(source, "127.0.0.1")
    install(db, store, site_id="shape_a", source=source, version="1.0.0", hosts=("127.0.0.1",))
    url = "http://127.0.0.1:9/read/27965/"
    novel_id = repo.create_novel(db, url, adapter_id="shape_a")
    db.set_setting("site_request_gap_s", 3600)
    job = jobs.enqueue(db, "scrape", novel_id=novel_id, payload={"url": url, "adapter": "shape_a"})
    assert vm.adapters == {}, "the box is fresh: nothing loaded, exactly what a rebuild looks like"

    worker = Worker(db, store, vm=vm_client, purpose="scrape")
    claimed = jobs.claim(db, "test", ("scrape",))
    assert claimed is not None and int(claimed.id) == int(job)
    out = worker.handle_scrape(claimed)

    assert vm.adapters.get("shape_a"), f"the box was given the adapter it was missing: {out}"
    assert vm.dispatches, "and the site was asked only once the box could answer"
    row = db.conn.execute("select fetches from site_contacts where host = '127.0.0.1'").fetchone()
    assert row and int(row["fetches"]) == 1, "one contact for one visit that actually happened"


def test_a_box_that_refuses_before_it_leaves_gives_the_site_its_wait_back(db, store, tmp_path):
    """A refusal from the box is not a request to the site, and the pace ledger must know the difference."""
    from app.vm_client import VMError
    from app.worker import Worker

    class Refusing:
        def __init__(self, status: int) -> None:
            self.status = status

        def healthz(self) -> dict:
            return {"adapter_digests": {"shape_a": "0" * 64}}

        def dispatch_scrape(self, **kwargs) -> dict:
            raise VMError("this box refuses", status=self.status)

    url = "http://127.0.0.1:9/read/27965/"
    novel_id = repo.create_novel(db, url, adapter_id="shape_a")
    db.set_setting("site_request_gap_s", 3600)
    jobs.enqueue(db, "scrape", novel_id=novel_id, payload={"url": url, "adapter": "shape_a"})
    worker = Worker(db, store, vm=Refusing(422), purpose="scrape")

    first = jobs.claim(db, "test", ("scrape",))
    out = worker.handle_scrape(first)
    assert out is not None and not out.get("ok")
    assert repo.site_wait_s(db, url, 3600) <= 0, "the site was never asked, so the site does not wait"
    assert any("was not asked" in (e["message"] or "") for e in db.recent_events(20, novel_id)), (
        "and the ledger explains itself in the operations view rather than looking broken"
    )
    jobs.finish(db, first.id, ok=False, park=True)  # the next scrape is claimable only once this one is done

    jobs.enqueue(db, "scrape", novel_id=novel_id, payload={"url": url, "adapter": "shape_a"})
    blocked = Worker(db, store, vm=Refusing(409), purpose="scrape")
    blocked.handle_scrape(jobs.claim(db, "test", ("scrape",)))
    assert repo.site_wait_s(db, url, 3600) > 0, "a site that answered by blocking us has been asked"


def test_the_doctor_asks_whether_the_guest_can_reach_the_router(db, vm, vm_client):
    provider = Provider(base_url="https://router.example/v1", model="m")
    none = check_agent_router(provider, vm_client)
    assert none.state == "skip" and "nothing pushed yet" in none.detail

    vm_client.push_router("router.example", ["203.0.113.7"], 443)
    good = check_agent_router(provider, vm_client)
    assert good.state == "ok" and "router.example:443" in good.detail, good.detail

    moved = check_agent_router(Provider(base_url="https://other.example/v1", model="m"), vm_client)
    assert moved.state == "warn" and "still confined" in moved.detail

    vm.router_lag_s = 600.0
    vm_client.push_router("router.example", ["198.51.100.9"], 9999)
    stale = check_agent_router(Provider(base_url="https://router.example:9999/v1", model="m"), vm_client)
    assert stale.state == "warn" and "not" in stale.detail.lower(), stale.detail
    assert "armarium-nft" in stale.detail, "and it names the unit to go look at: " + stale.detail
    vm.router_lag_s = 0.0
    caught_up = check_agent_router(Provider(base_url="https://router.example:9999/v1", model="m"), vm_client)
    assert caught_up.state == "ok", caught_up.detail
    vm_client.push_router("router.example", ["203.0.113.7"], 443)
    vm.router_exception = None
    assert check_agent_router(provider, vm_client).state == "skip"
    assert check_agent_router(provider, None).state == "skip"


def test_the_doctor_asks_whether_the_router_takes_the_guests_key(vm, vm_client, router, monkeypatch):
    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", MOCK_KEY)
    provider = Provider(base_url=router.base_url, model=router.model)

    dark = check_agent_model_key(vm_client, provider)
    assert dark.state == "warn" and "not the app's" in dark.detail, dark.detail

    vm.model_key = MOCK_KEY
    vm_client.push_router("router.example", ["203.0.113.7"], 443)
    good = check_agent_model_key(vm_client, provider)
    assert good.state == "ok", good.detail
    assert "accepted the key baked into the guest" in good.detail
    assert MOCK_KEY not in good.detail, "the sentence is safe to print in a terminal"

    vm.model_key = "a-key-from-the-last-image"
    refused = check_agent_model_key(vm_client, provider)
    assert refused.state == "fail", refused.detail
    assert "401" in refused.detail and "rebuild" in refused.detail, refused.detail

    vm.model_key = ""
    missing = check_agent_model_key(vm_client, provider)
    assert missing.state == "fail" and "no model key" in missing.detail, missing.detail

    vm.model_key = MOCK_KEY
    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", "a-key-the-router-has-not-been-told-about-yet")
    other = check_agent_model_key(vm_client, provider)
    assert other.state == "warn" and "not the app's" in other.detail, other.detail

    vm.router_exception = None
    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", MOCK_KEY)
    unpushed = check_agent_model_key(vm_client, provider)
    # Nothing pushed yet is not a warning, and `check_agent_router` says the same about it.
    assert unpushed.state == "skip" and "no router exception" in unpushed.detail, unpushed.detail

    class OldImage(VMClient):
        def model_probe(self, models_url: str) -> dict:
            raise VMError("no such route", status=404)

    behind = check_agent_model_key(OldImage("127.0.0.1", vm.port, "vm-token"), provider)
    assert behind.state == "warn" and "predates" in behind.detail, behind.detail
    assert check_agent_model_key(None, provider).state == "skip"


def test_the_doctor_compares_the_agents_version_with_the_ones_is_dispatching(vm, vm_client, monkeypatch):
    """The disk behind the code, which nothing compared until now."""
    from app.doctor import check_agent_version
    from app.guest import agent as guest_agent

    assert vm.agent_version == guest_agent.AGENT_VERSION, "the mock drifted from the guest it mocks"
    assert check_agent_version(vm_client).state == "ok", check_agent_version(vm_client).detail

    vm.agent_version = "1.6.0"
    behind = check_agent_version(vm_client)
    assert behind.state == "warn" and "1.6.0" in behind.detail, behind.detail
    assert "make guest" in behind.detail, "the sentence has to name the act that fixes it"

    vm.agent_version = ""
    silent = check_agent_version(vm_client)
    assert silent.state == "warn" and "no agent_version" in silent.detail, silent.detail

    assert check_agent_version(None).state == "skip"


def test_the_doctor_names_an_adapter_the_guest_refused(vm, vm_client):
    """The guest keeps a boot refusal in its journal alone, so healthz is the only place the box can say it."""
    from app.doctor import check_guest_adapters

    ok = check_guest_adapters(vm_client)
    assert ok.state == "ok", ok.detail

    vm.refused_adapters["goodsite"] = ["adapter has no bulk_chapters()"]
    refused = check_guest_adapters(vm_client)
    assert refused.state == "fail" and "goodsite" in refused.detail, refused.detail
    assert "bulk_chapters" in refused.detail, refused.detail

    assert check_guest_adapters(None).state == "skip"


def test_the_doctor_compares_the_table_with_what_the_guest_actually_holds(vm, vm_client, db, store, rehost):
    """Nothing on this side executes an adapter any more, so the doctor cannot ask "can it run" — it has
    to ask the only box that knows, and compare.
    """
    import pathlib

    from adapters import examples
    from app import adapters_runtime, doctor

    assert doctor.check_guest_adapters(vm_client, db, store).detail == "0 active adapter(s), all loaded in the guest"

    source = rehost(pathlib.Path(examples.shape_a.__file__).with_suffix(".py").read_text(encoding="utf-8"), "127.0.0.1")
    adapters_runtime.install(db, store, site_id="shape_a", source=source, version="1.0.0", hosts=("127.0.0.1",))
    missing = doctor.check_guest_adapters(vm_client, db, store)
    assert missing.state == "fail" and "shape_a" in missing.detail, missing.detail

    adapters_runtime.sync_to_vm(VMClient("127.0.0.1", vm.port, "vm-token"), db, store)
    held = doctor.check_guest_adapters(vm_client, db, store)
    assert held.state == "ok", held.detail


def test_check_providers_single_definition_sees_role_assignments(router, monkeypatch):
    """One definition is still probed through the registry: a role assigned to
    a missing provider, or to a model the endpoint does not serve, fails."""
    from app.doctor import check_providers
    from app.llm import Providers

    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", MOCK_KEY)
    dangling = Providers.from_settings(
        {
            "providers": {"default": {"base_url": router.base_url, "model": router.model, "retries": 0}},
            "roles": {"fixer": {"provider": "gone"}},
        }
    )
    checks = check_providers(dangling)
    assert len(checks) == 1 and checks[0].name == "model_router" and checks[0].state == "fail", checks
    missing_model = Providers.from_settings(
        {
            "providers": {"default": {"base_url": router.base_url, "model": router.model, "retries": 0}},
            "roles": {"translator": {"model": "not-served"}},
        }
    )
    checks = check_providers(missing_model)
    assert checks[0].state == "fail" and "not-served" in checks[0].detail, checks
