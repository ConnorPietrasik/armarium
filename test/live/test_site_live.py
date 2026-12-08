"""A real site, asked once, politely, for real.

Never part of `make test`. This is `make test-live`, and it is the only suite allowed to ask a site
for anything:

    ARMARIUM_LIVE=1 ARMARIUM_VM_IP=… ARMARIUM_SUBMIT_TOKEN=… make test-live

Generated pages prove a parser reads the bytes it was given. Only a real site can prove the rest of the
road: that the guest's proxy and the pushed allowlist let an installed adapter reach the host, that
the politeness tier actually spaces the pages, that `scrape_batch` bounds a visit, that a book longer
than one visit asks for the next one instead of hanging, and that the hour ledger refuses the next ask
before it costs anybody a request.

What it costs, stated here so nobody discovers it: **up to three requests to one host** - the probe,
then as many of two pages as fit the visit's time budget, spaced by the adapter's politeness tier.
At the `safe` tier with its first-twenty-pages doubling that is three to six minutes of waiting, and
a visit that runs out of budget comes back with one page and a queue row rather than running long.
The second visit is deliberately *not* made: the test proves the bound by showing the queue refusing
it. Run it twice inside an hour and the second run is the one that gets paced, which is also the point.

The repository names no site, so this suite names none either: it refuses to run until you tell it
what to ask, because a live test with a real URL baked into it is the one place a site name could
survive this decision.

    ARMARIUM_LIVE=1 ARMARIUM_LIVE_SITE_URL=https://… ARMARIUM_LIVE_ADAPTER=… make test-live

`JUNK` is what must never reach stored text on the page-is-a-chapter shape (a page stepper, an app
promo, a topic line). Override it with `ARMARIUM_LIVE_JUNK="下一页,尾页"` for a site whose chrome uses
other words; the assertions about bounds, pacing and the queue do not depend on it.
"""

from __future__ import annotations

import os
import threading
import time

import pytest

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("ARMARIUM_LIVE") != "1", reason="set ARMARIUM_LIVE=1 to ask a real site"
    ),
    pytest.mark.skipif(
        not (os.environ.get("ARMARIUM_LIVE_SITE_URL") or "").strip()
        or not (os.environ.get("ARMARIUM_LIVE_ADAPTER") or "").strip(),
        reason="ARMARIUM_LIVE_SITE_URL and ARMARIUM_LIVE_ADAPTER name the site; this repo names none",
    ),
]


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


#: named by the operator, never by this file
SITE = _env("ARMARIUM_LIVE_SITE_URL")
ADAPTER = _env("ARMARIUM_LIVE_ADAPTER")
# Two pages. Enough to prove the visit is bounded and the rest is queued; two is also the smallest
# number that shows the politeness tier spacing pages rather than firing them together.
PAGES = [1, 2]
JUNK = tuple(
    w.strip()
    for w in _env("ARMARIUM_LIVE_JUNK", "哦豁,传送门,下一页,尾页,App下载,所属专题").split(",")
    if w.strip()
)


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    """A booted guest, a submit listener to post home to, and a worker whose only job type is scrape."""
    import uvicorn

    from app import repo
    from app.api.submit import create_submit_app
    from app.db import DB
    from app.store import Store
    from app.vm_client import VMClient
    from app.worker import Worker

    vm_ip = _env("ARMARIUM_VM_IP") or _env("ARMARIUM_GUEST_ADDR")
    vm_port = int(_env("ARMARIUM_GUEST_PORT", "8790"))
    token = _env("ARMARIUM_SUBMIT_TOKEN")
    host_addr = _env("ARMARIUM_HOST_ADDR", "192.168.122.1")
    submit_port = int(_env("ARMARIUM_SUBMIT_PORT", "8791"))
    if not (vm_ip and token):
        pytest.skip("needs ARMARIUM_VM_IP and ARMARIUM_SUBMIT_TOKEN")

    vm = VMClient(vm_ip, vm_port, token, timeout=8.0)
    try:
        health = vm.healthz()
    except Exception as e:  # a laptop with no booted guest is an expected answer, not a failure
        pytest.skip(f"no guest answering on {vm_ip}:{vm_port}: {type(e).__name__}: {e}")
    if ADAPTER not in (health.get("adapters") or {}):
        pytest.skip(
            f"the installed guest has no {ADAPTER} adapter ({sorted(health.get('adapters') or {})}); "
            "rebuild: sudo -A -E bash deploy/guest/build.sh"
        )

    root = tmp_path_factory.mktemp("site-live")
    db = DB.open(root / "db.sqlite3")
    store = Store(root / "store")

    app = create_submit_app(db, store, token)
    server = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=submit_port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 15
    while time.time() < deadline and not server.started:
        time.sleep(0.05)
    if not server.started:
        pytest.skip(f"nothing could listen on :{submit_port} for the guest to post home to")

    from urllib.parse import urlparse

    host = urlparse(SITE).netloc
    repo.allowlist_add(db, host, note="live site test")
    worker = Worker(
        db,
        store,
        vm=vm,
        submit_url=f"http://{host_addr}:{submit_port}",
        name="live-site",
        # Scrape only, and deliberately so: this test's whole subject is one bounded visit to a real
        # site, and a worker that could also translate would need a router and a model to answer.
        types=("scrape",),
        log=lambda m: db.event("worker", m),
    )
    # The production path for getting the list into the box, digest-checked, rather than a hand-rolled
    # push: the guest refuses any host that is not on the list *it* holds, and the list it holds is the
    # one its proxy file read back.
    for _ in range(20):
        worker.sync_allowlist()
        if (vm.healthz().get("allowlist_sha256") or "") == _digest(host):
            break
        time.sleep(1)
    else:
        pytest.fail(f"the guest would not take {host} onto its allowlist")

    yield {"db": db, "store": store, "vm": vm, "worker": worker, "host": host}
    server.should_exit = True
    thread.join(timeout=10)


def _digest(*hosts: str) -> str:
    from app import scrape_contract

    return scrape_contract.allowlist_sha256(list(hosts))


def test_one_bounded_visit_to_a_real_paginated_site(live):
    """Probe, two pages, and then the hour refusing to ask again. Three requests, and the site knows."""
    from app import jobs, repo

    db, worker, novel_id = live["db"], live["worker"], None

    # --- the probe: identity read out of prose, because this site ships no fields ------------------
    from app.vm_client import VMError

    try:
        probe = live["vm"].probe(SITE, adapter=ADAPTER)
    except VMError as e:
        # A site that is slow from this laptop is not a defect in the app, and a suite that fails on
        # the internet's bad days trains everyone to ignore it. The reason is printed rather than
        # swallowed, because "the site did not answer" and "the guest has no route" look identical
        # from here and are nothing alike from there.
        pytest.skip(f"{live['host']} did not answer the probe: {e.reason}")
    assert probe["site_id"] == ADAPTER, probe["site_id"]
    assert probe["complete"] is True, "【完结】 in the title is the only finished stamp this site has"
    assert len(probe["chapters"]) > 100, f"a 292-page book, not a short story: {len(probe['chapters'])}"
    assert not probe["bulk_links"], "there is nothing to download here, and the adapter must say so"

    novel_id = repo.create_novel(db, url=SITE, adapter_id=ADAPTER, title=probe["title"], state="ready")
    jobs.enqueue(
        db,
        "scrape",
        novel_id=novel_id,
        payload={"url": SITE, "adapter": ADAPTER, "mode": "chapters", "chapters": PAGES},
    )

    # --- the visit: bounded in pages and in seconds, paced by the tier ----------------------------
    started = time.time()
    try:
        out = worker.tick(max_jobs=1)
    except VMError as e:
        pytest.skip(f"{live['host']} did not answer the visit: {e.reason}")
    assert out and "chapters" in out[0][1], out
    chapters = repo.chapters_in_order(db, novel_id)
    assert chapters, "a bounded visit still has to bring something back"
    assert all(c["current_revision"] for c in chapters), "text and raw bytes landed beside the rows"
    assert len(chapters) <= len(PAGES), f"the visit fetched {len(chapters)} pages, asked for {len(PAGES)}"
    pace = (live["vm"].healthz().get("pacer") or {}).get(live["host"]) or {}
    assert int(pace.get("requests") or 0) >= len(chapters), f"the tier counted the fetches: {pace}"
    assert float(pace.get("next_allowed_at") or 0) > float(pace.get("last_request_at") or 0), (
        f"the tier scheduled no wait after a page: {pace}"
    )
    if len(chapters) > 1:
        # Two pages in one visit means the tier's interval was actually *slept* between them, and the
        # `safe` tier promises at least a minute. A visit that came back in four seconds is fetching
        # pages as fast as the site will take them, which is the thing this whole feature is for.
        assert time.time() - started > 60, f"two pages in {time.time() - started:.0f}s: nothing paced them"

    assert repo.site_pace_report(db, gap_s=3600), "the ledger was written before the request was made"
    assert int(repo.site_pace_report(db, gap_s=3600)[0]["fetches"]) == 1, "one visit, one entry"

    text = _body(db, novel_id, chapters[0], live["store"])
    assert len(text) > 800, f"a page of prose, not a stub: {len(text)} chars"
    for junk in JUNK:
        assert junk not in text, f"the site's chrome reached the stored text: {junk}"

    # --- the rest of the book is a queue row, not a hang -------------------------------------------
    # Only what is still waiting: the queue list includes the row that just ran, and "the rest of the
    # book is queued" is a statement about the work left, not about how many rows the table has.
    follow = [j for j in jobs.queue(db, 300, state="ready") if j["type"] == "scrape"]
    assert len(follow) == 1, "a visit that could not finish the book queued what is left"
    rest = follow[0]["payload"]["chapters"]
    assert rest[0] == chapters[-1]["number"] + 1 and len(rest) > 200, rest[:8]
    assert rest[:3] == [rest[0], rest[0] + 1, rest[0] + 2], "forwards through the book, in order"
    assert follow[0]["payload"]["adapter"] == ADAPTER, "and it names its adapter, like every dispatch"
    log = [e["message"] for e in db.recent_events(30, novel_id)]
    assert any("still missing" in m for m in log), "the operator reads this, not a hang"
    if len(chapters) < len(PAGES):
        # The visit stopped inside its own time budget rather than running past the app's patience.
        # Saying so is the difference between a queue that looks stuck and one that is working.
        assert any("time budget" in m for m in log), log

    # --- the hour, refused before it costs a request -----------------------------------------------
    paced = worker.tick(max_jobs=1)
    assert paced and "site pace" in paced[0][1], f"the follow-up visit ran instead of waiting: {paced}"
    row = db.conn.execute(
        "select state, not_before from jobs where type = 'scrape' order by id desc limit 1"
    ).fetchone()
    assert row["state"] == "ready" and row["not_before"] > time.time(), "waiting, not failed and not parked"
    assert int(repo.site_pace_report(db, gap_s=3600)[0]["fetches"]) == 1, (
        "the refused visit did not count as an ask, because it was not one"
    )


def _body(db, novel_id: int, chapter, store) -> str:
    """The stored extracted text, read through the same store the submit listener wrote."""
    rev = db.conn.execute(
        "select extracted_text_path from chapter_revisions where id = ?",
        (chapter["current_revision"],),
    ).fetchone()
    return (store.root / str(rev["extracted_text_path"])).read_text(encoding="utf-8")
