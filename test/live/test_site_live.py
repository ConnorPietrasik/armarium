"""A real site this box has never seen: the product writes its adapter, then visits it politely."""

from __future__ import annotations

import json
import os
import threading
import time
from urllib.parse import urlparse

import pytest

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(os.environ.get("ARMARIUM_LIVE") != "1", reason="set ARMARIUM_LIVE=1 to ask a real site"),
    pytest.mark.skipif(
        not (os.environ.get("ARMARIUM_LIVE_SITE_URL") or "").strip(),
        reason="ARMARIUM_LIVE_SITE_URL names the book; this repo names none",
    ),
]


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


SITE = _env("ARMARIUM_LIVE_SITE_URL")
# Empty means the first two chapters the probe finds. This test proves an adapter works on a real
# site; filling a library is a different run, and nobody asks a site for a whole book to test it.
CHAPTERS = [int(n) for n in _env("ARMARIUM_LIVE_CHAPTERS", "").split(",") if n.strip().lstrip("-").isdigit()]
# Chrome words for this one site, when the operator knows them. The generic tells are asserted
# regardless: the site's own hostname must never reach the stored text.
JUNK = tuple(w.strip() for w in _env("ARMARIUM_LIVE_JUNK", "").split(",") if w.strip())

DRAFT_DEADLINE_S = float(_env("ARMARIUM_LIVE_DRAFT_DEADLINE_S", "5400"))
VISIT_DEADLINE_S = float(_env("ARMARIUM_LIVE_VISIT_DEADLINE_S", "5400"))
AGENT_TIMEOUT_S = int(_env("ARMARIUM_LIVE_AGENT_TIMEOUT_S", "1500"))
# A visit inherits whatever the guest's pacer owes the site: the last page fetched sets the next
# wait, and a book whose list pages are 90k characters long can owe the visit half an hour before
# its first chapter. The budget is the visit's, and cutting it off measures the test.
VISIT_BUDGET_S = int(_env("ARMARIUM_LIVE_VISIT_BUDGET_S", "3600"))
# The guest bounds its own work, so this is that bound plus slack: a test that cuts a real run off
# measures the test, not the pipeline.
VM_TIMEOUT_S = max(AGENT_TIMEOUT_S, VISIT_BUDGET_S) + 600.0


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    """A booted guest that can run an agent, a router it can reach, and the two loops that use it."""
    import uvicorn

    from app import agent_dispatch, scrape_contract
    from app.api.submit import create_submit_app
    from app.db import DB
    from app.store import Store
    from app.vm_client import VMClient
    from app.worker import Worker
    from test.live.live_provider import live_provider

    vm_ip = _env("ARMARIUM_VM_IP") or _env("ARMARIUM_GUEST_ADDR")
    vm_port = int(_env("ARMARIUM_GUEST_PORT", "8790"))
    token = _env("ARMARIUM_SUBMIT_TOKEN")
    host_addr = _env("ARMARIUM_HOST_ADDR", "192.168.122.1")
    submit_port = int(_env("ARMARIUM_SUBMIT_PORT", "8791"))
    if not (vm_ip and token):
        pytest.skip("needs ARMARIUM_VM_IP and ARMARIUM_SUBMIT_TOKEN")

    lp = live_provider()
    if not lp or not lp.base_url:
        pytest.skip("no router to draft with: ARMARIUM_LIVE_BASE_URL, or a provider row in ARMARIUM_DB")

    vm = VMClient(vm_ip, vm_port, token, timeout=VM_TIMEOUT_S)
    try:
        health = vm.healthz()
    except Exception as e:
        pytest.skip(f"no guest answering on {vm_ip}:{vm_port}: {type(e).__name__}: {e}")
    agents = health.get("agents") or {}
    briefs = set(agents.get("briefs") or ())
    if "not installed" in str(agents.get("pi")) or not {"adapter_drafter", "adapter_reviewer"} <= briefs:
        pytest.skip(f"this image cannot draft an adapter (pi {agents.get('pi')}, briefs {sorted(briefs)}); rebuild it")

    root = tmp_path_factory.mktemp("site-live")
    db = DB.open(root / "db.sqlite3")
    store = Store(root / "store")
    roles = {role: {"model": (lp.roles.get(role) or lp.model).strip()} for role in ("adapter_drafter", "adapter_reviewer")}
    db.set_setting(
        "provider",
        {
            "base_url": lp.base_url,
            "model": lp.model or "default",
            "roles": roles,
            "api_key_env": "ARMARIUM_LLM_API_KEY",
            "extra_headers": {},
            "concurrency": 1,
            "agent_concurrency": 1,
            "agent_timeout_s": AGENT_TIMEOUT_S,
            "adapter_rounds": int(_env("ARMARIUM_LIVE_ADAPTER_ROUNDS", "3")),
            "adapter_evidence_pages": int(_env("ARMARIUM_LIVE_EVIDENCE_PAGES", "5")),
            "adapter_evidence_budget_s": int(_env("ARMARIUM_LIVE_EVIDENCE_BUDGET_S", "7200")),
        },
    )
    db.set_setting("scrape_visit_budget_s", VISIT_BUDGET_S)

    host, addrs, port = agent_dispatch.router_exception(db.setting("provider") or {})
    vm.push_router(host, addrs, port, note="live site test")
    for _ in range(30):
        egress = (vm.healthz().get("firewall") or {}).get("egress") or {}
        if addrs[0] in str(egress.get("router_exception") or ""):
            break
        time.sleep(1)
    else:
        pytest.skip(f"the guest never put {addrs[0]} in its own ruleset: {egress} — no nft unit in this image")

    app = create_submit_app(db, store, token, vm=vm)
    server = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=submit_port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 15
    while time.time() < deadline and not server.started:
        time.sleep(0.05)
    if not server.started:
        pytest.skip(f"nothing could listen on :{submit_port} for the guest to post home to")

    submit_url = f"http://{host_addr}:{submit_port}"
    yield {
        "db": db,
        "store": store,
        "vm": vm,
        "site_id": scrape_contract.site_id_for(SITE),
        "host": urlparse(SITE).hostname or "",
        "agents": Worker(
            db,
            store,
            vm=vm,
            submit_url=submit_url,
            name="live-adapters",
            purpose="agent",
            types=("adapter_draft", "adapter_review"),
            log=lambda m: db.event("worker", m),
        ),
        "scraper": Worker(
            db,
            store,
            vm=vm,
            submit_url=submit_url,
            name="live-visit",
            purpose="scrape",
            types=("scrape",),
            log=lambda m: db.event("worker", m),
        ),
    }
    server.should_exit = True
    thread.join(timeout=10)


def _runs(db) -> list[dict]:
    return [
        dict(r)
        for r in db.conn.execute(
            "select role, state, reason, tokens_in, tokens_out, events_path from agent_runs order by dispatched_at"
        ).fetchall()
    ]


def _report(db, novel_id: int) -> str:
    """Everything an operator would ask for after a failed live run: the row, the runs, the timeline."""
    from app import repo

    lines = [f"novel: {dict(repo.get_novel(db, novel_id) or {})}"]
    for row in db.conn.execute("select site_id, adapter_version, state, source, model from adapters").fetchall():
        lines.append(f"adapter: {dict(row)}")
    for r in _runs(db):
        lines.append(f"  {r['role']:<17} {r['state']:<9} in {r['tokens_in']} out {r['tokens_out']} reason={r['reason']!r}")
    for j in db.conn.execute("select id, type, state, attempts, last_error from jobs order by id").fetchall():
        lines.append(f"  job {dict(j)}")
    for e in reversed(db.recent_events(40, novel_id)):
        lines.append(f"  [{e['type']}] {e['message']}")
    return "\n".join(lines)


def _body(db, store, chapter) -> str:
    """The stored extracted text, read through the same store the submit listener wrote."""
    rev = db.conn.execute(
        "select extracted_text_path from chapter_revisions where id = ?",
        (chapter["current_revision"],),
    ).fetchone()
    return (store.root / str(rev["extracted_text_path"])).read_text(encoding="utf-8")


def test_a_site_with_no_adapter_gets_one_and_then_a_bounded_visit(live):
    """Draft → check → review → active → probe, then two chapters and the hour refusing to ask again."""
    from app import adapter_loop, jobs, repo

    db, store, vm = live["db"], live["store"], live["vm"]
    site_id, host = live["site_id"], live["host"]
    bare = host.removeprefix("www.")

    assert repo.adapter_for_host(db, host) is None, "this run is about drafting: this host already has an adapter"
    novel_id = repo.create_novel(db, url=SITE, state="drafting", adapter_id=site_id)
    assert adapter_loop.enqueue_draft(db, novel_id=novel_id, url=SITE, site_id=site_id), "the draft was not queued"

    # --- the loop that makes an unseen site work: pages, a draft, the machine's verdict, a second model ---
    started = time.time()
    while time.time() - started < DRAFT_DEADLINE_S:
        live["agents"].tick(max_jobs=1)
        row = repo.adapter_row(db, site_id)
        if (row is not None and str(row["state"]) == "active") or repo.get_novel(db, novel_id)["state"] == "failed":
            break
        time.sleep(2)
    row = repo.adapter_row(db, site_id)
    assert row is not None and str(row["state"]) == "active", (
        f"no adapter for {site_id} after {time.time() - started:.0f}s\n{_report(db, novel_id)}"
    )

    review = db.conn.execute("select payload_json from jobs where type = 'adapter_review' order by id desc limit 1").fetchone()
    assert review is not None, f"a draft was installed without ever being reviewed\n{_report(db, novel_id)}"
    queued = json.loads(review["payload_json"])
    draft = json.loads(store.text_of(queued["draft"]))
    checks = json.loads(store.text_of(queued["check"]))
    assert checks["graded"] and checks["evidence_pages"] >= 2, f"the draft was never graded: {checks['findings']}"
    assert checks["app_said"] is True, checks["findings"]
    assert checks["guest_said"] is True, f"the guest did not agree the draft runs: {checks['findings']}"
    assert not checks["blocking"], checks["blocking"]
    assert host in json.loads(str(row["hosts_json"] or "[]")), f"the adapter does not claim {host}: {row['hosts_json']}"
    assert store.text_of(draft["evidence"]), "the pages it was written from are the proof, and they are gone"

    runs = _runs(db)
    assert [r["role"] for r in runs][0] == "adapter_drafter" and runs[-1]["role"] == "adapter_reviewer", runs
    assert all(r["state"] == "done" for r in runs), runs
    assert all(int(r["tokens_out"] or 0) > 0 for r in runs), [(r["role"], r["tokens_in"], r["tokens_out"]) for r in runs]
    for r in runs:
        assert r["events_path"] and "message_end" in store.text_of(r["events_path"]), r

    novel = repo.get_novel(db, novel_id)
    assert novel["state"] in ("queued", "scraping"), dict(novel)
    assert novel["title"], f"the adapter was written for {SITE} and the probe read no title from it"
    refs = [c for c in repo.chapters_in_order(db, novel_id) if c["number"] is not None]
    assert len(refs) > 1, f"the probe found {len(refs)} numbered chapter(s) on {SITE}"

    # --- the visit: the job the product queued, bounded to a couple of chapters ---------------------
    want = list(CHAPTERS) or [int(c["number"]) for c in refs[:2]]
    pending = [j for j in jobs.queue(db, 50, state="ready") if j["type"] == "scrape"]
    assert len(pending) == 1, f"activation queued {len(pending)} scrape jobs: {[j['id'] for j in pending]}"
    # Activation queues a bulk scrape. This asks for chapters instead: a whole-book download is not
    # the site's to give away because a test was curious, and it is not this test's to ask for.
    jobs.set_payload(db, int(pending[0]["id"]), {**pending[0]["payload"], "mode": "chapters", "chapters": want})
    db.set_setting("scrape_batch", len(want))
    # The refusal at the end is only observable if the gap outlasts the visit. At the default 240s a
    # live visit takes far longer than that, so the window has always closed by the last assertion.
    db.set_setting("site_request_gap_s", 86400)

    started = time.time()
    while time.time() - started < VISIT_DEADLINE_S:
        live["scraper"].tick(max_jobs=1)
        if any(c["current_revision"] for c in repo.chapters_in_order(db, novel_id)):
            break
        time.sleep(2)
    else:
        pytest.fail(f"the visit brought nothing back in {time.time() - started:.0f}s\n{_report(db, novel_id)}")

    got = [c for c in repo.chapters_in_order(db, novel_id) if c["current_revision"]]
    assert [c["number"] for c in got] == want, f"asked for {want}, got {[c['number'] for c in got]}"
    for chapter in got:
        text = _body(db, store, chapter)
        assert len(text) > 400, f"chapter {chapter['number']} came back {len(text)} chars, not prose"
        assert bare not in text, f"the site's own name reached the stored text: {bare}"
        for junk in JUNK:
            assert junk not in text, f"the site's chrome reached the stored text: {junk}"

    pace = (vm.healthz().get("pacer") or {}).get(host) or {}
    assert int(pace.get("requests") or 0) > len(got), f"the pacer did not count the fetches: {pace}"
    assert float(pace.get("next_allowed_at") or 0) > float(pace.get("last_request_at") or 0), f"the pacer scheduled no wait: {pace}"
    ledger = repo.site_pace_report(db, gap_s=86400)
    assert ledger and int(ledger[0]["fetches"]) == 1, f"the ledger was not written before the ask: {ledger}"

    # --- the rest of the book is a queue row, not a hang -------------------------------------------
    if len(refs) > len(want):
        rest = [j for j in jobs.queue(db, 50, state="ready") if j["type"] == "scrape"]
        assert len(rest) == 1, "a visit that could not finish the book queued what is left"
        todo = rest[0]["payload"]["chapters"]
        assert todo[0] == want[-1] + 1 and todo[:3] == [todo[0], todo[0] + 1, todo[0] + 2], todo[:8]
        assert any("still missing" in e["message"] for e in db.recent_events(30, novel_id)), "the operator reads this, not a hang"

        # --- the hour, refused before it costs a request -------------------------------------------
        paced = live["scraper"].tick(max_jobs=1)
        assert paced and "site pace" in paced[0][1], f"the follow-up visit ran instead of waiting: {paced}"
        waiting = db.conn.execute("select state, not_before from jobs where type = 'scrape' and state = 'ready'").fetchone()
        assert waiting and float(waiting["not_before"] or 0) > time.time(), dict(waiting or {})
        assert int(repo.site_pace_report(db, gap_s=86400)[0]["fetches"]) == 1, "a refused visit is not an ask"
