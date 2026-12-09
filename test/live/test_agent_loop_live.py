"""The whole agent loop, in a real box, against a real model."""

from __future__ import annotations

import json
import os
import re
import threading
import time

import pytest

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("ARMARIUM_LIVE") != "1", reason="set ARMARIUM_LIVE=1 to drive the real guest"
    ),
]

CJK = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")
SOURCE = (
    "第一章 山门\n\n"
    "青云宗的山门在云上，风很大。\n\n"
    "明野站了很久，还是没有上去。他袖中那枚青玉佩忽然发烫起来，烫得他几乎要叫出声来。"
)
ORG_NAME = (
    "---\nterm: 青云宗\nkind: org\ntarget: Qingyun Sect\naliases: [青云门]\n"
    'literal: "blue cloud sect"\n---\n\n'
    "## note\n\nThe protagonist's sect; its gate sits above the clouds.\n"
)
FILE_NAME = (
    "---\nterm: 明野\nkind: person\ngender: male\ntarget: Ming Ye\n---\n\n"
    "## who\n\nA young man standing outside that gate, not going up.\n"
)
LIBRARIAN_DEADLINE_S = 420
DEADLINE_S = float(os.environ.get("ARMARIUM_LIVE_LOOP_DEADLINE_S", 2400))


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    """A booted guest, a listening submit port, and a worker pointed at both."""
    import uvicorn

    from app import agent_result, repo
    from app.api.submit import create_submit_app
    from app.db import DB
    from app.env import Config
    from app.library.entries import from_text, slug_of
    from app.library.entries import write as write_entry
    from app.store import Store
    from app.vm_client import VMClient
    from app.worker import Worker

    vm_ip = _env("ARMARIUM_VM_IP") or _env("ARMARIUM_GUEST_ADDR")
    vm_port = int(_env("ARMARIUM_GUEST_PORT", "8790"))
    token = _env("ARMARIUM_SUBMIT_TOKEN")
    host_addr = _env("ARMARIUM_HOST_ADDR", "192.168.122.1")
    submit_port = int(_env("ARMARIUM_SUBMIT_PORT", "8791"))
    from test.live.live_provider import live_provider

    lp = live_provider()
    base = lp.base_url if lp else ""
    if not (vm_ip and token and base):
        pytest.skip(
            "needs a guest (ARMARIUM_VM_IP), its machine token (ARMARIUM_SUBMIT_TOKEN) and a router "
            "(ARMARIUM_ROUTER_BASE_URL, or a provider row in ARMARIUM_DB)"
        )

    vm = VMClient(vm_ip, vm_port, token, timeout=8.0)
    try:
        health = vm.healthz()
    except Exception as e:
        pytest.skip(f"no guest answering on {vm_ip}:{vm_port}: {type(e).__name__}: {e}")
    agents = health.get("agents") or {}
    if "not installed" in str(agents.get("pi")) or not agents.get("briefs"):
        pytest.skip(
            f"this image has no agent runner (pi {agents.get('pi')}, briefs {agents.get('briefs')}); "
            "rebuild with the current tree: sudo -A -E bash deploy/guest/build.sh"
        )

    root = tmp_path_factory.mktemp("agent-live")
    db = DB.open(root / "db.sqlite3")
    store = Store(root / "store")
    cfg = Config(db_path=str(root / "db.sqlite3"), store_root=str(root / "store"))
    db.event("loop", "live agent loop starts")

    roles = {}
    for role in ("translator", "reviewer", "fixer", "librarian"):
        model = (lp.roles.get(role) or lp.model).strip() if lp else ""
        if model:
            roles[role] = {"model": model}
    if not roles:
        pytest.skip(f"no model name to run with, from {lp.source if lp else 'nowhere'}")
    db.event("loop", f"live agent loop: {base} model {lp.model} roles {sorted(lp.roles) or '(default)'}")
    db.set_setting(
        "provider",
        {
            "base_url": base,
            "model": _env("ARMARIUM_PI_MODEL") or roles.get("translator", {}).get("model") or "default",
            "roles": roles,
            "api_key_env": "ARMARIUM_LLM_API_KEY",
            "extra_headers": {},
            "concurrency": 1,
            "agent_concurrency": 1,
            "timeout_s": 0,
            "thinking": _env("ARMARIUM_LIVE_THINKING", "auto"),
        },
    )

    from app import agent_dispatch

    provider = db.setting("provider") or {}
    host, addrs, port = agent_dispatch.router_exception(provider)
    vm.push_router(host, addrs, port, note="live loop")
    for _ in range(30):
        egress = (vm.healthz().get("firewall") or {}).get("egress") or {}
        if addrs[0] in str(egress.get("router_exception") or ""):
            break
        time.sleep(1)
    else:
        pytest.skip(
            f"the guest never put {addrs[0]} in its own ruleset: {egress} — no nft unit in this image"
        )

    app = create_submit_app(db, store, token)
    server = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=submit_port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 15
    while time.time() < deadline and not server.started:
        time.sleep(0.05)
    if not server.started:
        pytest.skip(f"nothing could listen on :{submit_port} for the guest to post home to")

    worker = Worker(
        db,
        store,
        vm=vm,
        submit_url=f"http://{host_addr}:{submit_port}",
        name="live-worker",
        types=tuple(t for t in Worker.types if t != "scrape"),
        log=lambda m: db.event("worker", m),
    )

    novel_id = repo.create_novel(
        db, url="https://shape-a.example/read/27965/", adapter_id="shape_a", title="Live loop", state="ready"
    )
    chapter_id, _ = repo.upsert_chapter(db, novel_id, number=1, title="第一章", url="/read/27965/2.html")
    _, raw = store.put_raw(novel_id, b"<html>live fixture</html>")
    _, extracted = store.put_text("txt", novel_id, SOURCE)
    revision_id = repo.add_revision(
        db,
        chapter_id,
        raw_html_path=raw,
        extracted_text_path=extracted,
        content_hash=store.digest(SOURCE.encode()),
        fetch_metadata={"live": True},
        adapter_version="1.0.0",
    )
    db.write(
        "update chapters set current_revision = ?, state = 'ready' where id = ?", (revision_id, chapter_id)
    )
    library = agent_result.library_for(db, store, novel_id)
    library.ensure()
    for card in (ORG_NAME, FILE_NAME):
        entry = from_text(card)
        write_entry(library.entry_path(slug_of(entry.term)), entry)
    from app.library import index as library_index

    library_index.rebuild(db, novel_id, library)

    yield {
        "db": db,
        "store": store,
        "cfg": cfg,
        "vm": vm,
        "worker": worker,
        "novel_id": novel_id,
        "chapter_id": chapter_id,
        "revision_id": revision_id,
        "health": health,
    }
    server.should_exit = True
    thread.join(timeout=10)


def _chapter(db, chapter_id: int) -> dict:
    return dict(db.conn.execute("select * from chapters where id = ?", (chapter_id,)).fetchone())


def _report(db, novel_id: int, chapter_id: int) -> str:
    runs = [dict(r) for r in db.conn.execute("select * from agent_runs order by dispatched_at").fetchall()]
    lines = [f"chapter state: {_chapter(db, chapter_id)}"]
    for r in runs:
        lines.append(
            f"  {r['role']:<10} {str(r['job_id'])[:12]} {r['state']:<9} "
            f"in {r['tokens_in']} out {r['tokens_out']} reason={r['reason']!r} "
            f"files={r['files_json']} problems={r['problems_json']} events={r['events_path']}"
        )
    for t in db.conn.execute("select id, model, status, fix_rounds_used from translations order by id"):
        lines.append(f"  candidate {dict(t)}")
    for e in reversed(db.recent_events(40, novel_id)):
        lines.append(f"  [{e['type']}] {e['message']}")
    return "\n".join(lines)


def test_one_chapter_is_translated_reviewed_and_made_final(live):
    """translate → review → (fix → re-review) → `final`, with a model that costs money per token."""
    from app import agent_result, jobs, repo
    from app.library.entries import from_text

    db, store, chapter_id, novel_id = live["db"], live["store"], live["chapter_id"], live["novel_id"]
    jobs.enqueue(db, "translate", novel_id=novel_id, chapter_id=chapter_id, payload={})

    started = time.time()
    passes = 0
    while time.time() - started < DEADLINE_S:
        passes += 1
        live["worker"].tick(max_jobs=1)
        state = _chapter(db, chapter_id)["state"]
        if state in ("final", "stalled", "failed"):
            break
        time.sleep(2)
    chapter = _chapter(db, chapter_id)
    assert chapter["state"] == "final", (
        f"the loop did not close in {passes} pass(es) over {time.time() - started:.0f}s\n{_report(db, novel_id, chapter_id)}"
    )

    runs = [dict(r) for r in db.conn.execute("select * from agent_runs order by dispatched_at").fetchall()]
    assert [r["role"] for r in runs][:2] == ["translator", "reviewer"], runs
    assert all(r["state"] == "done" for r in runs), runs
    assert all(int(r["tokens_out"] or 0) > 0 for r in runs), [
        (r["role"], r["tokens_in"], r["tokens_out"]) for r in runs
    ]
    assert all(int(r["tokens_in"] or 0) > 0 for r in runs), [
        (r["role"], r["tokens_in"], r["tokens_out"]) for r in runs
    ]
    for r in runs:
        assert r["events_path"], r
        text = store.text_of(r["events_path"])
        assert "message_end" in text, f"{r['role']} events are not pi's own JSONL"

    translation = repo.get_translation(db, int(chapter["current_translation"]))
    text = store.text_of(translation["target_path"])
    assert not CJK.search(text), text[:400]
    body = [p for p in (p.strip() for p in text.split("\n\n")) if p]
    assert len(body) == 3, f"paragraph structure is the contract: {body}"
    assert not body[0].startswith("#"), f"the title is a line of text, not markup: {body[0]!r}"
    assert "Qingyun Sect" in text, f"the decided spelling must survive a real model: {text[:400]}"
    assert "Ming Ye" in text, text[:400]
    assert translation["status"] == "final", dict(translation)
    verdict = json.loads(translation["reviewer_verdict_json"] or "{}")
    assert verdict.get("blocking") == 0, verdict
    library = agent_result.library_for(db, store, novel_id)
    sect = (library.root / "cast" / "青云宗.md").read_text(encoding="utf-8")
    assert "Qingyun Sect" in sect, sect
    person = (library.root / "cast" / "明野.md").read_text(encoding="utf-8")
    assert "not going up" in person, person

    _run_librarian(live)
    runs = _runs(db)
    filing = [r for r in runs if r["role"] == "librarian"]
    assert filing, f"the final chapter queued no librarian\n{_report(db, novel_id, chapter_id)}"
    assert filing[0]["state"] == "done", filing[0]
    assert int(filing[0]["tokens_out"] or 0) > 0, filing[0]
    assert filing[0]["events_path"] and "message_end" in store.text_of(filing[0]["events_path"])
    after_sect = from_text((library.root / "cast" / "青云宗.md").read_text(encoding="utf-8"))
    assert after_sect.target == "Qingyun Sect", after_sect
    after_person = from_text((library.root / "cast" / "明野.md").read_text(encoding="utf-8"))
    assert after_person.target == "Ming Ye" and after_person.gender == "male", after_person
    refused = json.loads(filing[0]["problems_json"] or "[]")
    for problem in refused:
        assert "refused" in str(problem), problem
    from app.library import index as library_index

    rebuilt = library_index.rebuild(db, novel_id, library)
    assert not rebuilt.get("broken"), rebuilt
    assert library_index.claims(db, novel_id, ["青云宗"]) == {"青云宗": "青云宗"}, "the sect's own file"
    assert (library.root / "cast" / "青云宗.md").exists()


def _runs(db) -> list[dict]:
    return [dict(r) for r in db.conn.execute("select * from agent_runs order by dispatched_at").fetchall()]


def _run_librarian(live, deadline_s: int = LIBRARIAN_DEADLINE_S) -> None:
    """Tick until the chapter's librarian pass has answered, or the clock says stop."""
    started = time.time()
    while time.time() - started < deadline_s:
        live["worker"].tick(max_jobs=1)
        if any(r["role"] == "librarian" and r["state"] != "running" for r in _runs(live["db"])):
            return
        time.sleep(2)
    raise AssertionError(f"the librarian did not answer in {deadline_s}s\n{_runs(live['db'])}")
