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
# Empty means the first five chapters the probe finds. This test proves an adapter works on a real
# site; filling a library is a different run, and nobody asks a site for a whole book to test it.
# Five is the run the translation test below needs: a site that splits a chapter over several pages
# is only proven by a chapter that came back whole.
CHAPTERS = [int(n) for n in _env("ARMARIUM_LIVE_CHAPTERS", "").split(",") if n.strip().lstrip("-").isdigit()]
# Chrome words for this one site, when the operator knows them. The generic tells are asserted
# regardless: the site's own hostname must never reach the stored text.
JUNK = tuple(w.strip() for w in _env("ARMARIUM_LIVE_JUNK", "").split(",") if w.strip())

DRAFT_DEADLINE_S = float(_env("ARMARIUM_LIVE_DRAFT_DEADLINE_S", "5400"))
VISIT_DEADLINE_S = float(_env("ARMARIUM_LIVE_VISIT_DEADLINE_S", "5400"))
AGENT_TIMEOUT_S = int(_env("ARMARIUM_LIVE_AGENT_TIMEOUT_S", "1500"))
# Five chapters, each one translate -> review -> maybe fix -> librarian, and a draft refused for its
# shape is translated again. The box runs two agent runs at a time, so this is a wall-clock bound on
# the whole chain and not on any one run of it.
TRANSLATE_DEADLINE_S = float(_env("ARMARIUM_LIVE_TRANSLATE_DEADLINE_S", "14400"))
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
            "agent_concurrency": 2,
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
    # Set only once every skip below has passed, so a skipped run never leaves the deployment's
    # adapter shelf pointing at a temporary directory.
    shelf = os.environ.get("ARMARIUM_ADAPTER_DIR")
    os.environ["ARMARIUM_ADAPTER_DIR"] = str(root / "adapters")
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
        "loop": Worker(
            db,
            store,
            vm=vm,
            submit_url=submit_url,
            name="live-translate",
            purpose="agent",
            types=("translate", "review", "fix", "library"),
            log=lambda m: db.event("worker", m),
        ),
        # Filled in by `_draft_and_visit`, which either test may ask for first.
        "visited": {},
    }
    server.should_exit = True
    thread.join(timeout=10)
    if shelf is None:
        os.environ.pop("ARMARIUM_ADAPTER_DIR", None)
    else:
        os.environ["ARMARIUM_ADAPTER_DIR"] = shelf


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


def _draft_and_visit(live: dict) -> dict:
    """Draft an adapter for SITE and take the bounded visit, once per run.

    Both tests in this module need it and the second must not skip because the first was deselected:
    a live run that quietly translates nothing proves nothing.
    """
    if live["visited"]:
        return live["visited"]
    if live.get("attempted"):
        # The first entry spent the run's whole drafting and visit budget on this site and did not
        # finish. Drafting again would spend it a second time and tell the operator nothing the first
        # failure did not.
        pytest.skip("this run already tried to draft and visit this site; the failure above is the one to read")
    live["attempted"] = True
    from app import adapter_loop, jobs, repo

    db, store = live["db"], live["store"]
    site_id, host = live["site_id"], live["host"]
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

    review = db.conn.execute("select payload_json from jobs where type = 'adapter_review' order by id desc limit 1").fetchone()
    queued = json.loads(review["payload_json"]) if review is not None else {}
    draft = json.loads(store.text_of(queued["draft"])) if queued.get("draft") else {}
    checks = json.loads(store.text_of(queued["check"])) if queued.get("check") else {}
    runs = _runs(db)
    novel = dict(repo.get_novel(db, novel_id))
    refs = [c for c in repo.chapters_in_order(db, novel_id) if c["number"] is not None]

    # --- the visit: the job the product queued, bounded to a few chapters ---------------------------
    want = list(CHAPTERS) or [int(c["number"]) for c in refs[:5]]
    pending = [j for j in jobs.queue(db, 50, state="ready") if j["type"] == "scrape"]
    assert len(pending) == 1, f"activation queued {len(pending)} scrape jobs: {[j['id'] for j in pending]}"
    # Activation queues a bulk scrape. This asks for chapters instead: a whole-book download is not
    # the site's to give away because a test was curious, and it is not this test's to ask for.
    jobs.set_payload(db, int(pending[0]["id"]), {**pending[0]["payload"], "mode": "chapters", "chapters": want})
    db.set_setting("scrape_batch", len(want))
    # The refusal at the end is only observable if the gap outlasts the visit. At the default 240s a
    # live visit takes far longer than that, so the window has always closed by the last assertion.
    db.set_setting("site_request_gap_s", 86400)
    # And the window is drawn per host per day, so a run that starts inside one parks before its first
    # ask and burns the deadline waiting. A live run tests politeness, not the dark hours.
    db.set_setting("quiet_window", {"enabled": False})

    started = time.time()
    while time.time() - started < VISIT_DEADLINE_S:
        live["scraper"].tick(max_jobs=1)
        if any(c["current_revision"] for c in repo.chapters_in_order(db, novel_id)):
            break
        time.sleep(2)
    else:
        pytest.fail(f"the visit brought nothing back in {time.time() - started:.0f}s\n{_report(db, novel_id)}")

    got = [c for c in repo.chapters_in_order(db, novel_id) if c["current_revision"]]
    live["visited"] = {
        "novel_id": novel_id,
        "row": repo.adapter_row(db, site_id),
        "review": queued,
        "draft": draft,
        "checks": checks,
        "runs": runs,
        "novel": novel,
        "refs": refs,
        "want": want,
        "chapters": [dict(c) for c in got],
        "texts": {int(c["number"]): _body(db, store, c) for c in got},
    }
    return live["visited"]


def test_a_site_with_no_adapter_gets_one_and_then_a_bounded_visit(live):
    """Draft → check → review → active → probe, then five chapters and the hour refusing to ask again."""
    from app import jobs, repo, scrape_contract

    db, store, vm = live["db"], live["store"], live["vm"]
    host = live["host"]
    bare = host.removeprefix("www.")
    site = _draft_and_visit(live)
    novel_id, got, want, refs = site["novel_id"], site["chapters"], site["want"], site["refs"]

    row = site["row"]
    assert row is not None and str(row["state"]) == "active", f"no adapter for {live['site_id']} after the visit\n{_report(db, novel_id)}"
    assert site["review"], f"a draft was installed without ever being reviewed\n{_report(db, novel_id)}"
    checks = site["checks"]
    assert checks["graded"] and checks["evidence_pages"] >= 2, f"the draft was never graded: {checks['findings']}"
    assert checks["guest_said"] is True, f"the guest did not agree the draft runs: {checks['findings']}"
    assert not checks["blocking"], checks["blocking"]
    assert host in json.loads(str(row["hosts_json"] or "[]")), f"the adapter does not claim {host}: {row['hosts_json']}"
    assert store.text_of(site["draft"]["evidence"]), "the pages it was written from are the proof, and they are gone"

    runs = site["runs"]
    assert [r["role"] for r in runs][0] == "adapter_drafter" and runs[-1]["role"] == "adapter_reviewer", runs
    assert all(r["state"] == "done" for r in runs), runs
    assert all(int(r["tokens_out"] or 0) > 0 for r in runs), [(r["role"], r["tokens_in"], r["tokens_out"]) for r in runs]
    for r in runs:
        assert r["events_path"] and "message_end" in store.text_of(r["events_path"]), r

    assert site["novel"]["state"] in ("queued", "scraping"), dict(site["novel"])
    assert site["novel"]["title"], f"the adapter was written for {SITE} and the probe read no title from it"
    assert len(refs) > 1, f"the probe found {len(refs)} numbered chapter(s) on {SITE}"

    assert [c["number"] for c in got] == want, f"asked for {want}, got {[c['number'] for c in got]}"
    for chapter in got:
        text = site["texts"][int(chapter["number"])]
        assert len(text) > 400, f"chapter {chapter['number']} came back {len(text)} chars, not prose"
        assert bare not in text, f"the site's own name reached the stored text: {bare}"
        for junk in JUNK:
            assert junk not in text, f"the site's chrome reached the stored text: {junk}"
        # A chapter whose heading still says which piece of itself it is was stored as a piece. The
        # marker is the site's pagination and has no business in the book — and it lives in the
        # heading, so it is looked for on the chapter's first line and read with the check's own
        # patterns: a bare "(1/2)" anywhere in a chapter is as likely to be a score as a page index,
        # and a second copy of the rule here would only ever disagree with the first.
        head = text.split("\n", 1)[0]
        marks = [m.group(0) for rx in (scrape_contract._PART_BRACKET, scrape_contract._PART_PAGE) if (m := rx.search(head))]
        assert not marks, f"chapter {chapter['number']} is a piece of one: {marks}"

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


def test_the_chapters_that_came_back_are_translated(live):
    """The other half of a real run: five chapters off a real site, translated, reviewed and filed.

    The visit proves an adapter reads the site. This proves what it read is worth translating —
    that the text in the store is a chapter and not a piece of one, and that the whole agent loop
    closes on it with a model that costs money per token.
    """
    from app import agent_result, jobs, repo
    from app.library import index as library_index
    from app.translate_contract import compare

    db, store = live["db"], live["store"]
    visited = _draft_and_visit(live)
    novel_id, chapters = visited["novel_id"], visited["chapters"]
    wanted = [int(c["id"]) for c in chapters]

    for chapter in chapters:
        jobs.enqueue(
            db, "translate", novel_id=novel_id, chapter_id=int(chapter["id"]), payload={"revision": int(chapter["current_revision"] or 0)}
        )

    started = time.time()
    while time.time() - started < TRANSLATE_DEADLINE_S:
        live["loop"].tick(max_jobs=2)
        rows = db.conn.execute(
            f"select id, state, current_translation from chapters where id in ({','.join('?' * len(wanted))})", wanted
        ).fetchall()
        if rows and all(str(r["state"]) in ("final", "stalled", "failed") for r in rows):
            break
        time.sleep(5)
    rows = {int(r["id"]): dict(r) for r in db.conn.execute("select id, state, current_translation from chapters").fetchall()}
    # `final` and nothing else: a chapter the review loop gave up on is not a chapter this run proved
    # anything about, and the wait above stops on `stalled` so that this is the assert that says so.
    stuck = [i for i in wanted if str((rows.get(i) or {}).get("state")) != "final"]
    assert not stuck, f"{len(stuck)} chapter(s) did not reach final\n{_report(db, novel_id)}"

    for chapter in chapters:
        number = int(chapter["number"])
        row = rows.get(int(chapter["id"])) or {}
        assert str(row.get("state")) == "final", f"chapter {number} is {row.get('state')}\n{_report(db, novel_id)}"
        assert row.get("current_translation"), f"chapter {number} is final with no translation\n{_report(db, novel_id)}"
        source = visited["texts"][number]
        translation = repo.get_translation(db, int(row["current_translation"]))
        text = store.text_of(translation["target_path"])
        assert len(text) > 800, f"chapter {number} translated to {len(text)} chars from {len(source)}"
        # Stray Chinese is the contract's own question, asked of the same text the same way the
        # review asks it: a second, looser copy of the rule here would only ever disagree with it.
        problems = compare(source, text)
        assert not problems, f"chapter {number}: {problems}"
        assert translation["status"] == "final", dict(translation)

    runs = _runs(db)
    translation_runs = [r for r in runs if r["role"] in ("translator", "reviewer", "fixer")]
    assert translation_runs, f"no agent ran on any chapter\n{_report(db, novel_id)}"
    # A draft the contract refused is a run that was thrown away and answered again, and the five
    # chapters above reaching final is what says the retry worked. A refusal here is a fact to read,
    # not a failure; a run that is neither done nor refused is.
    assert all(r["state"] in ("done", "refused") for r in translation_runs), translation_runs
    kept = [r for r in translation_runs if r["state"] == "done"]
    assert all(int(r["tokens_out"] or 0) > 0 for r in kept), [(r["role"], r["tokens_in"], r["tokens_out"]) for r in kept]
    for r in runs:
        assert r["events_path"] and "message_end" in store.text_of(r["events_path"]), r

    filing = [r for r in runs if r["role"] == "librarian"]
    assert filing, f"the final chapters queued no librarian\n{_report(db, novel_id)}"
    assert all(r["state"] == "done" for r in filing), filing
    library = agent_result.library_for(db, store, novel_id)
    rebuilt = library_index.rebuild(db, novel_id, library)
    assert not rebuilt.get("broken"), rebuilt
    cast = sorted(p.name for p in (library.root / "cast").glob("*.md")) if (library.root / "cast").is_dir() else []
    refused = [r for r in translation_runs if r["state"] == "refused"]
    print(
        f"\ntranslated {len(chapters)} chapter(s) in {time.time() - started:.0f}s; "
        f"{len(cast)} name(s) filed: {cast[:12]}" + (f"; {len(refused)} draft(s) refused and retried" if refused else "")
    )
