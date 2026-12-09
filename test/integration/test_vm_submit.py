"""App <-> scraper-VM contract over real HTTP: dispatch out, raw chapters back.

The VM in these tests is the mock guest (it really runs the adapter and really posts back),
and the app half is a real uvicorn listener on a loopback port. What is asserted here is
the shape of the trust boundary: machine token both ways, allowlist owned by the app's DB,
and a submitted payload that becomes chapters + queued work or a loud rejection.
"""

from __future__ import annotations

import tempfile

import httpx
import pytest

from app import jobs, repo
from app.doctor import (
    check_agent_model_key,
    check_agent_router,
    check_allowlist,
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
    out = vm_client.dispatch_scrape(
        novel_id=novel_id, url=site.url(BOOK_URL_TPL), mode="bulk", submit_to=submit_server.base_url
    )
    assert out["submitted"] is True and out["chapters"] == 61, "bulk: 61 chapters in one dispatch"

    chapters = repo.chapters_in_order(db, novel_id)
    assert len(chapters) == 61
    assert [c["number"] for c in chapters[:5]] == [1, 2, 3, 4, 5]
    assert all(c["current_revision"] for c in chapters)
    assert all(c["state"] == "extracted" for c in chapters)
    assert jobs.counts(db)["ready"] == 61, "translation work is queued, in reading order"
    assert [j["chapter_id"] for j in jobs.queue(db, 3)] == [c["id"] for c in chapters[:3]]

    # the raw bytes and the extracted text are both stored, next to each other
    rev = repo.get_revision(db, int(chapters[0]["current_revision"]))
    assert rev["raw_html_path"] and rev["extracted_text_path"]
    assert "第1章" not in store.text_of(rev["extracted_text_path"])  # title dup stripped
    assert len(store.read_bytes(rev["raw_html_path"], gzipped=True)) > 10_000
    novel = repo.get_novel(db, novel_id)
    assert novel["state"] == "translating", "the scrape is done, the pipeline is in flight"
    assert novel["progress"] == "61 chapters stored, 0 done, 61 queued"
    assert novel["last_poll"]


def test_bulk_blob_is_kept_for_re_splitting(db, store, vm, vm_client, submit_server, site):
    novel_id = repo.create_novel(db, site.url("/read/27965/"))
    vm_client.dispatch_scrape(
        novel_id=novel_id, url=site.url(BOOK_URL_TPL), mode="bulk", submit_to=submit_server.base_url
    )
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


def test_a_partial_visit_queues_the_rest_of_the_book(db, store, vm, vm_client, submit_server, site):
    """One visit is not a book.

    A site with no whole-novel download can only be walked a page at a time, and `scrape_batch` - the
    cap that keeps a visit from becoming a ten-hour job on a disposable box - therefore leaves
    chapters missing by design. The first submit tells the app the site's own list, so the rest becomes
    an ordinary scrape job, ordinary on purpose: the pace gate is what puts it an hour away, so nothing
    new had to be invented to make a book arrive over hours instead of in one hang.
    """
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

    # A visit that fetched nothing new must not start a loop with an hour between iterations.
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


def test_the_worker_tells_the_guest_how_long_a_visit_may_take(db, store, vm, vm_client, submit_server, site):
    """`scrape_visit_budget_s` reaches the guest on every dispatch.

    The bound is only a bound if the box doing the fetching knows it. The app waits two minutes longer
    than the number it sends, so "the guest stops first" is a property of the pair and not a hope.
    """
    db.set_setting("scrape_visit_budget_s", 420)
    novel_id = repo.create_novel(db, site.url("/read/27965/"))
    worker = Worker(
        db,
        store,
        vm=vm_client,
        submit_url=submit_server.base_url,
        name="pace-test",
        types=("scrape",),
        log=lambda m: db.event("worker", m),
    )
    jobs.enqueue(db, "scrape", novel_id=novel_id, payload={"url": site.url(BOOK_URL_TPL), "mode": "chapters"})
    worker.tick(max_jobs=1)
    sent = vm.dispatches[-1]
    assert sent["budget_s"] == 420, "the visit travels with its own deadline"
    assert sent["limit"] == db.setting("scrape_batch"), "and with its page cap"


def test_a_scrape_job_that_names_its_pages_gets_those_pages(db, store, vm, vm_client, submit_server, site):
    """A job's chapter list is an instruction, and the worker used to throw it away.

    The follow-up row `ingest` queues says "pages 4 to 291", and the guest honours a list exactly. But
    the list travelled in the job payload and `handle_scrape` dispatched without it, so the guest got
    no list and started at the top - which for a bounded visit means the budget is spent on pages this
    novel already has, every hour, forever. A 292-page book crawls in place and the queue looks
    healthy the whole time. Every offline dispatch before this test went through `VMClient` with an
    explicit list instead of through this handler, which is how it survived.
    """
    novel_id = repo.create_novel(db, site.url("/read/27965/"))
    # The site is allowed, because that is the state a scrape needs. The worker pushes the database's
    # allowlist to the box before dispatching, and a box whose list arrives empty now denies every host
    # (the real proxy's semantics) instead of fetching whatever it is asked for.
    repo.allowlist_add(db, "127.0.0.1", note="test fixture site")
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
        log=lambda m: db.event("worker", m),
    )
    out = worker.tick(max_jobs=1)
    assert vm.dispatches[-1]["chapters"] == [5, 6], "the list reaches the guest"
    assert vm.dispatches[-1]["mode"] == "chapters", "and so does the mode the job asked for"
    assert out and "chapters" in out[0][1], f"the queue must describe the run it ran: {out}"
    stored = [c["number"] for c in repo.chapters_in_order(db, novel_id)]
    assert stored == [5, 6], f"a crawl with no position restarts at page 1 every visit: {stored}"


def test_site_change_parks_the_chapter_instead_of_guessing(db, store, vm, vm_client, submit_server, site):
    novel_id = repo.create_novel(db, site.url("/read/27965/"))
    site.faults["truncated_bulk"] = True  # paywall-cut TXT: 60% of the novel + an error marker
    vm_client.dispatch_scrape(
        novel_id=novel_id, url=site.url(BOOK_URL_TPL), mode="bulk", submit_to=submit_server.base_url
    )
    states = {c["state"] for c in repo.chapters_in_order(db, novel_id)}
    assert "rejected" in states, "a paywall-cut TXT is parked, not translated"
    assert "anomaly" in (repo.get_novel(db, novel_id)["error"] or "")
    types = [r["type"] for r in db.recent_events(50, novel_id)]
    assert "anomaly" in types, "the park is in the log the UI reads"


def _submit(submit_server, novel_id, *, title, author="示例作者", number=1):
    """One chapter home from the guest, posted the way the guest really posts it.

    Direct to the listener rather than through a dispatch, because what these tests are about is what
    ingest *does* with the site's own claim about the book - and that claim has to differ from the one
    the novel was created with, which no honest mock-site fault produces.
    """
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
    """`specs.md`'s third site glitch: "suddenly giving a totally different novel".

    The comparison has to happen where a submit lands, because that is the only moment the site's own
    claim is in the same room as the row - and `set_novel_meta` overwrites title and author from it, so
    this used to be a book renaming itself on the library card with no event and nothing to look at.
    """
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
    """`novels.error` must be forgettable, or the library card is red forever.

    One flag on visit one - here a swapped title, anywhere else a site whose index carries bonus chapter
    numbers - used to be reported as a broken book through the rest of its life, including the two
    hundred clean chapters after it. The badge is on the screen `specs.md` asks for, so a permanent one
    teaches the operator to ignore the badge.
    """
    novel_id = repo.create_novel(db, "http://127.0.0.1/read/27965/", title="例书", author="示例作者")

    _submit(submit_server, novel_id, title="别的小说", number=1)
    assert anomaly.classify(repo.get_novel(db, novel_id)["error"]) == "flag"

    _submit(submit_server, novel_id, title="别的小说", number=2)  # agrees with the row now: a clean visit
    assert repo.get_novel(db, novel_id)["error"] is None, "the flag is off, and the card says so"


def test_a_clean_visit_never_forgets_a_failure_it_did_not_cause(db, store, submit_server):
    """The clear is limited to notes the anomaly module wrote, and this is why.

    The same column carries the adapter pipeline's failures and the blocked-site reason. A scrape that
    happens to succeed says nothing about either, and wiping the sentence that explains a parked novel
    would be a worse bug than the stale flag the test above fixes.
    """
    novel_id = repo.create_novel(db, "http://127.0.0.1/read/27965/", title="例书", author="示例作者")
    _submit(submit_server, novel_id, title="例书", number=1)
    repo.set_novel_state(db, novel_id, "failed", error="adapter pipeline: the drafter returned nothing")

    _submit(submit_server, novel_id, title="例书", number=2)

    row = repo.get_novel(db, novel_id)
    assert anomaly.classify(row["error"]) == "failure"
    assert "drafter returned nothing" in row["error"]


def test_set_novel_state_can_clear_a_reason_it_is_asked_to_clear():
    """`error=None` means "say nothing", which under coalesce *keeps* the old reason.

    One caller on a success path passed `error=None` meaning the opposite, and no test noticed, because
    the assertion nobody writes is the one about the absence of a stale error.
    """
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


def test_vm_side_crash_surfaces_as_a_500_the_worker_parks(db, vm, vm_client, submit_server, site):
    novel_id = repo.create_novel(db, site.url("/read/27965/"))
    vm.faults["fail_scrape"] = "crash"
    with pytest.raises(VMError) as exc:
        vm_client.dispatch_scrape(
            novel_id=novel_id, url=site.url(BOOK_URL_TPL), submit_to=submit_server.base_url
        )
    assert exc.value.status == 500
    assert any("crash" in str(j) for j in vm.journal)


def test_blocked_scrape_is_reported_as_blocked_not_retried_forever(db, vm, vm_client, submit_server, site):
    novel_id = repo.create_novel(db, site.url("/read/27965/"))
    vm.faults["fail_scrape"] = "blocked"
    with pytest.raises(VMError) as exc:
        vm_client.dispatch_scrape(
            novel_id=novel_id, url=site.url(BOOK_URL_TPL), submit_to=submit_server.base_url
        )
    assert exc.value.status == 409, "the guest says the site refused, the app records it as blocked"
    assert repo.get_novel(db, novel_id)  # novel row still there, state set by the worker


# --- allowlist --------------------------------------------------------------


def test_allowlist_is_owned_by_the_db_and_pushed_to_the_guest(db, vm_client, vm):
    repo.allowlist_add(db, "shape-a.example")
    repo.allowlist_add(db, "dl-one.example")
    out = vm_client.push_allowlist(["shape-a.example", "dl-one.example"], note="test push")
    assert out["applied"] == ["dl-one.example", "shape-a.example"]
    assert out["sha256"] == vm.allowlist_sha256
    assert "127.0.0.1" in vm.proxy_conf.read_text(), "the proxy config names the allowlist"
    assert any("test push" in j["message"] for j in vm.journal)


def test_doctor_sees_allowlist_drift_as_a_warning(db, vm, vm_client):
    repo.allowlist_add(db, "shape-a.example")
    vm_client.push_allowlist(["shape-a.example"])
    cfg = Config(db_path=db.path, submit_token="vm-token", vm_ip="127.0.0.1", vm_port=vm.port)
    assert check_allowlist(cfg, db, vm_client).state == "ok"

    vm.faults["drift_allowlist"] = True
    repo.allowlist_add(db, "dl-one.example")
    vm_client.push_allowlist(["shape-a.example", "dl-one.example"])
    drift = check_allowlist(cfg, db, vm_client)
    assert drift.state == "warn" and "drift" in drift.detail


def test_doctor_names_a_missing_machine_token_before_it_names_the_guest(db, vm, vm_client):
    """The token is the one empty setting every other check survives.

    With `ARMARIUM_SUBMIT_TOKEN` unset the submit listener answers 403 to everything and a guest baked
    with the same empty value exits at startup, while the app starts, serves the UI and looks merely idle.
    Nothing else in the report asks the question, so `check_vm` gets blamed for a box that was never
    reachable because the caller had no credential — which is how a first deploy ends up debugging libvirt
    instead of one blank line in a config file.
    """
    from app.doctor import check_submit_token

    cfg = Config(db_path=db.path, submit_token="", vm_ip="127.0.0.1", vm_port=vm.port)
    out = check_submit_token(cfg, vm=vm_client)
    assert out.state == "fail", "a configured guest and no token is a broken system, not a dev box"
    assert "submit listener" in out.detail and "setup.sh" in out.detail

    # the same empty value with no guest configured is a laptop, and a laptop is told rather than failed
    laptop = Config(db_path=db.path, submit_token="")
    assert check_submit_token(laptop).state == "warn"

    good = Config(db_path=db.path, submit_token="vm-token" + "a" * 32, vm_ip="127.0.0.1", vm_port=vm.port)
    assert check_submit_token(good, vm=vm_client).state == "ok", "the guest answered, so it holds this value"


def test_doctor_says_when_no_site_is_allowed_yet(db):
    """In sync and configured are two facts, and a fresh install passes only one of them.

    `check_allowlist` correctly reports OK when the database and the box both hold an empty list — that
    agreement is what `test_an_empty_applied_allowlist_reports_the_digest_of_empty` protects. But a green
    line reading "0 domain(s) applied", on a box whose proxy then refuses every host, is the last thing an
    operator reads before pasting a URL that cannot work. So the emptiness gets its own line.
    """
    from app.doctor import check_allowlist_configured

    empty = check_allowlist_configured(db)
    assert empty.state == "warn" and "Operations" in empty.detail

    repo.allowlist_add(db, "shape-a.example")
    out = check_allowlist_configured(db)
    assert out.state == "ok" and "1 domain" in out.detail


def test_doctor_reads_the_guest_firewall_report(vm, vm_client):
    active, egress = check_vm_firewall(vm_client)
    assert active.state == "ok" and egress.state == "ok"
    assert check_vm(vm_client).state == "ok"


def test_doctor_reports_a_dead_vm(db):
    dead = VMClient("127.0.0.1", 1, "token", timeout=2.0)
    assert check_vm(dead).state == "fail"


def test_the_worker_pushes_the_allowlist_the_guest_is_missing(db, store, vm, vm_client, tmp_path):
    """A novel whose site is not on the guest's list fails with `not on the site
    allowlist`, which reads like the guest being broken. The app owns the list and the
    worker is what gets it onto the machine that enforces it."""
    from app.worker import Worker

    repo.allowlist_add(db, "www.shape-a.example")
    repo.allowlist_add(db, "dl-one.example")
    assert "dl-one.example" not in vm.allowlist, "the guest has not been given this"

    worker = Worker(db, store, vm=vm_client)
    assert worker.sync_allowlist() is not None, "the digests differ, so it pushes"
    assert sorted(vm.allowlist) == ["dl-one.example", "www.shape-a.example"]
    assert worker.sync_allowlist() is None, "the second pass agrees and says nothing"
    pushed = db.conn.execute(
        "select message from events where type = 'allowlist' and message like 'pushed%'"
    ).fetchall()
    assert len(pushed) == 1, "the push is an event an operator can see; the no-op is not"
    assert "2 domain(s)" in (pushed[0]["message"] or "")


def test_an_unreachable_guest_does_not_stop_the_worker(db, store, tmp_path):
    """The guest being down is the doctor's news, not a reason for the worker to stop
    translating chapters that are already stored."""
    from app.worker import Worker

    repo.allowlist_add(db, "www.shape-a.example")
    dead = VMClient("127.0.0.1", 1, "vm-token", timeout=1.0)
    worker = Worker(db, store, vm=dead)
    assert worker.sync_allowlist() is None
    row = db.conn.execute(
        "select message from events where type = 'allowlist' order by id desc limit 1"
    ).fetchone()
    assert row and "sync skipped" in row["message"]


def test_every_dispatch_names_the_adapter_the_novel_was_recorded_with(db, store, vm, vm_client):
    """`no adapter matches` from the guest, after a probe that worked, is the worst kind of
    failure: the API named the adapter and the worker did not."""
    from app.worker import Worker

    novel_id = repo.create_novel(db, "http://127.0.0.1:9/read/27965/", adapter_id="shape_a")
    jobs.enqueue(db, "scrape", novel_id=novel_id, payload={"url": "http://127.0.0.1:9/read/27965/"})
    job = jobs.claim(db, "test", ("scrape",))
    assert job is not None
    worker = Worker(db, store, vm=vm_client)
    worker.dispatch(job, mode="bulk")
    sent = vm.dispatches[-1]
    assert sent["adapter"] == "shape_a", sent


def test_a_box_with_no_site_knowledge_is_given_it_before_the_site_is_asked(
    db, store, vm, vm_client, tmp_path
):
    """A rebuilt guest has no adapters at all, and a scrape must not spend the site's bound finding that out.

    Adapters are not shipped in the image and the guest's only writable path is tmpfs, so the box comes back
    from a rebuild or a reboot with no site knowledge whatsoever. The worker's own pass pushes them, but a
    job can be claimed by anything that calls `tick()` — and a real rebuilt box answered the first scrape
    with 422 *after* the app had written the site's contact, so the operator saw "site pace: 4m" covering a
    request that never left the building. The dispatch path now asks the box what it holds, pushes once if
    the answer is nothing, and re-reads the box rather than believing its own write.
    """
    import pathlib as _pathlib

    from adapters import examples
    from app.adapters_runtime import install
    from app.worker import Worker

    source = _pathlib.Path(examples.shape_a.__file__).with_suffix(".py").read_text()
    install(db, store, site_id="shape_a", source=source, version="1.0.0", hosts=("127.0.0.1",))
    url = "http://127.0.0.1:9/read/27965/"
    novel_id = repo.create_novel(db, url, adapter_id="shape_a")
    repo.allowlist_add(db, "127.0.0.1")
    db.set_setting("site_request_gap_s", 3600)
    job = jobs.enqueue(db, "scrape", novel_id=novel_id, payload={"url": url, "adapter": "shape_a"})
    assert vm.adapters == {}, "the box is fresh: nothing loaded, exactly what a rebuild looks like"

    worker = Worker(db, store, vm=vm_client, adapter_dir=str(tmp_path / "adapters"))
    claimed = jobs.claim(db, "test", ("scrape",))
    assert claimed is not None and int(claimed.id) == int(job)
    out = worker.handle_scrape(claimed)

    assert vm.adapters.get("shape_a"), f"the box was given the adapter it was missing: {out}"
    assert vm.dispatches, "and the site was asked only once the box could answer"
    row = db.conn.execute("select fetches from site_contacts where host = '127.0.0.1'").fetchone()
    assert row and int(row["fetches"]) == 1, "one contact for one visit that actually happened"


def test_a_box_that_refuses_before_it_leaves_gives_the_site_its_wait_back(db, store, tmp_path):
    """A refusal from the box is not a request to the site, and the pace ledger must know the difference.

    The ledger is written before the dispatch on purpose — a scrape that dies halfway still woke the site,
    and a ledger that counts only successes retries a site at the rate of its failures. But 400/401/422 is
    the box refusing to start: no adapter, bad payload, wrong token. Leaving that as "we asked" makes the
    operator wait out our own bug, which is how a table meant to prove politeness becomes decorative.
    """
    from app.vm_client import VMError
    from app.worker import Worker

    class Refusing:
        def __init__(self, status: int) -> None:
            self.status = status

        def healthz(self) -> dict:
            from app.scrape_contract import allowlist_sha256

            return {
                "adapter_digests": {"shape_a": "0" * 64},
                "allowlist_sha256": allowlist_sha256(["127.0.0.1"]),
            }

        def push_allowlist(self, rows, note: str = "") -> dict:
            from app.scrape_contract import allowlist_sha256

            return {"sha256": allowlist_sha256(list(rows))}

        def dispatch_scrape(self, **kwargs) -> dict:
            raise VMError("this box refuses", status=self.status)

    url = "http://127.0.0.1:9/read/27965/"
    novel_id = repo.create_novel(db, url, adapter_id="shape_a")
    db.set_setting("site_request_gap_s", 3600)
    jobs.enqueue(db, "scrape", novel_id=novel_id, payload={"url": url, "adapter": "shape_a"})
    worker = Worker(db, store, vm=Refusing(422), adapter_dir=str(tmp_path / "adapters"))

    out = worker.handle_scrape(jobs.claim(db, "test", ("scrape",)))
    assert out is not None and not out.get("ok")
    assert repo.site_wait_s(db, url, 3600) <= 0, "the site was never asked, so the site does not wait"
    assert any("was not asked" in (e["message"] or "") for e in db.recent_events(20, novel_id)), (
        "and the ledger explains itself in the operations view rather than looking broken"
    )

    # The other refusal — the site's own 403 — stays in the ledger, because that request happened.
    jobs.enqueue(db, "scrape", novel_id=novel_id, payload={"url": url, "adapter": "shape_a"})
    blocked = Worker(db, store, vm=Refusing(409), adapter_dir=str(tmp_path / "adapters"))
    blocked.handle_scrape(jobs.claim(db, "test", ("scrape",)))
    assert repo.site_wait_s(db, url, 3600) > 0, "a site that answered by blocking us has been asked"


def test_the_doctor_asks_whether_the_guest_can_reach_the_router(db, vm, vm_client):
    """`model_router` being green only ever proved the app could reach the router. The agents run
    in the guest, so the question that decides whether translation works at all is asked here."""
    provider = Provider(base_url="https://router.example/v1", model="m")
    none = check_agent_router(provider, vm_client)
    assert none.state == "warn" and "no router exception pushed" in none.detail

    vm_client.push_router("router.example", ["203.0.113.7"], 443)
    good = check_agent_router(provider, vm_client)
    assert good.state == "ok" and "router.example:443" in good.detail, good.detail

    # the provider moved in the UI, and the guest is still confined to the old address
    moved = check_agent_router(Provider(base_url="https://other.example/v1", model="m"), vm_client)
    assert moved.state == "warn" and "still confined" in moved.detail

    # pushed, but nothing reinstalled the rules: the file is intent, the ruleset is fact. The window
    # between them is real on a booted box (`armarium-nft.path` wakes a root unit after the write
    # answers) and the mock can hold it open, so the check is tested against the shape rather than
    # against a hand-edited internal.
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
    assert check_agent_router(provider, vm_client).state == "warn"
    assert check_agent_router(provider, None).state == "skip"


def test_the_doctor_asks_whether_the_router_takes_the_guests_key(vm, vm_client, router, monkeypatch):
    """Reachable is not usable: the model key exists twice (rule 43), and a panel rotation with no
    image rebuild leaves the guest presenting a key the router stopped accepting.

    `model_router` asks with the app's new key and passes, `vm_agent_router` reads the firewall and
    passes, `agents.key` says only that a string is present — and then every chapter fails with a 401
    that reads like a model problem. This is the one check that can tell those apart, so each of its
    three answers has to be reachable from a test, against a router that really enforces the key.
    """
    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", MOCK_KEY)
    provider = Provider(base_url=router.base_url, model=router.model)

    # Nothing pushed since this boot, and the two keys already differ: the probe cannot leave the box, but
    # the digest comparison that finds a stale key needs no network, so the check still says the useful
    # thing instead of reporting a timeout.
    dark = check_agent_model_key(vm_client, provider)
    assert dark.state == "warn" and "not the app's" in dark.detail, dark.detail

    vm.model_key = MOCK_KEY
    vm_client.push_router("router.example", ["203.0.113.7"], 443)
    good = check_agent_model_key(vm_client, provider)
    assert good.state == "ok", good.detail
    assert "accepted the key baked into the guest" in good.detail
    assert MOCK_KEY not in good.detail, "the sentence is safe to print in a terminal"

    # the image was built before the rotation: the router refuses it, and the answer names the act
    vm.model_key = "a-key-from-the-last-image"
    refused = check_agent_model_key(vm_client, provider)
    assert refused.state == "fail", refused.detail
    assert "401" in refused.detail and "rebuild" in refused.detail, refused.detail

    # and a box with no key at all, which is not the same failure and must not read like one
    vm.model_key = ""
    missing = check_agent_model_key(vm_client, provider)
    assert missing.state == "fail" and "no model key" in missing.detail, missing.detail

    # works, but with a key this app no longer holds: not broken today, broken the day it is revoked.
    # The mock router takes one key, so this is the shape where both sides are accepted and differ —
    # which is exactly what a partially-completed rotation looks like, and the reason `fail` is reserved
    # for a router that has already said no.
    vm.model_key = MOCK_KEY
    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", "a-key-the-router-has-not-been-told-about-yet")
    other = check_agent_model_key(vm_client, provider)
    assert other.state == "warn" and "not the app's" in other.detail, other.detail

    # and with the egress gone again — the state right after a boot, since the exception lives in tmpfs —
    # the box says which silence it is rather than timing out
    vm.router_exception = None
    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", MOCK_KEY)
    unpushed = check_agent_model_key(vm_client, provider)
    assert unpushed.state == "warn" and "no router exception" in unpushed.detail, unpushed.detail

    class OldImage(VMClient):
        def model_probe(self, models_url: str) -> dict:
            raise VMError("no such route", status=404)

    behind = check_agent_model_key(OldImage("127.0.0.1", vm.port, "vm-token"), provider)
    assert behind.state == "warn" and "predates" in behind.detail, behind.detail
    assert check_agent_model_key(None, provider).state == "skip"


def test_the_doctor_compares_the_agents_version_with_the_ones_is_dispatching(vm, vm_client, monkeypatch):
    """The disk behind the code, which nothing compared until now.

    `local-loop.sh` and `deploy/sync.sh` have printed `agent <version>` since the agent path existed, and
    every one of them prints it for a human to read: a box running an older `pi` invocation, older briefs
    and an older rendered `models.json` than the tree that is building its jobs answers healthz and looks
    healthy. Image 0.2.9 is the case — its `models.json.in` named a thinking level the router refuses, so
    the box could not translate one chapter while reporting itself fine.
    """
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
