"""The whole agent loop, in a real box, against a real model.

Never part of `make test` or `make integration`, and the only file besides
`test/live/test_real_model.py` that may send text to a model:

    set -a; . ./.env; set +a
    ARMARIUM_LIVE=1 ARMARIUM_VM_IP=192.168.122.91 ARMARIUM_SUBMIT_TOKEN=… \
      ARMARIUM_ROUTER_BASE_URL=https://tp2.pietrasik.top/v1 \
      ARMARIUM_LIVE_TRANSLATOR_MODEL=Qwen4-35B ARMARIUM_LIVE_REVIEWER_MODEL=Qwen3.8-27B \
      make test-live

Everything here is a question a stub cannot answer. The offline suite can prove the app assembles a
job and applies an answer; only a booted guest can prove `pi` is in there, that the router exception
the app installs is the one the guest's own ruleset reports, and that a real thinking model's answer
survives the read-back on the way in. The `usage` columns are asserted for the reason the first live
run gave: a chapter can come back beautifully translated with `0 in / 0 out` on its run row, because
the reader was written against a shape only the mock emitted.

The app never holds the model key. The guest has its own in `/etc/armarium/guest.env`; what crosses
the wire is the router's address and the model name, which are the app's settings.
"""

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
# Two paragraphs, two names, one of them a sect whose literal meaning ("blue cloud") is the wrong
# translation the reviewer role is supposed to catch. Short on purpose: this test proves the loop
# closes, and every extra paragraph is model time.
# Three paragraphs, the first being the chapter's own title line: that is how the pilot site's
# extracted text arrives (`第一章` and then the prose), and a fixture without it would be testing a
# shape the scraper never produces — which is exactly what the first live run discovered.
SOURCE = (
    "第一章 山门\n\n"
    "青云宗的山门在云上，风很大。\n\n"
    "明野站了很久，还是没有上去。他袖中那枚青玉佩忽然发烫起来，烫得他几乎要叫出声来。"
)
# The sect arrives as a row in the name table and the person as a file, so the live run exercises
# both ways a name can be decided: the table refresh that creates the missing card, and a card that
# was written by hand.
# The table cannot say `kind: org` or hold a `literal` — those are entry-file fields, and it is on
# the deletion list for exactly this reason. What it *can* say is the spelling and the aliases, and
# that is what has to reach the chapter.
TABLE_NAME = {
    "term": "青云宗",
    "target": "Qingyun Sect",
    "aliases": ["青云门"],
    "notes": "The protagonist's sect; its gate sits above the clouds.",
    "source": "human",
}
FILE_NAME = (
    "---\nterm: 明野\nkind: person\ngender: male\ntarget: Ming Ye\n---\n\n"
    "## who\n\nA young man standing outside that gate, not going up.\n"
)
# A live loop is minutes per role with thinking on. The bound is wall-clock, not passes: the number
# of passes depends on how many findings the reviewer decides to raise.
# The filing is one run on the cheap model; it is bounded separately because a chapter that reached
# `final` has already spent the first deadline's worth of patience.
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
    base = _env("ARMARIUM_ROUTER_BASE_URL") or _env("ARMARIUM_LIVE_BASE_URL")
    if not (vm_ip and token and base):
        pytest.skip("needs ARMARIUM_VM_IP, ARMARIUM_SUBMIT_TOKEN and ARMARIUM_ROUTER_BASE_URL")

    vm = VMClient(vm_ip, vm_port, token, timeout=8.0)
    try:
        health = vm.healthz()
    except Exception as e:  # a laptop with no booted guest is an expected answer, not a failure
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
    # No `library_root` in the settings: the submit listener resolves the library as a neighbour of
    # the object store, exactly as the UI does, and pointing the test at another directory would
    # exercise a library the app never reads.
    # The config exists for the same reason the app's does: the ports the guest posts home to come
    # from it, and a test that invented its own would not be starting the listener the app starts.
    cfg = Config(db_path=str(root / "db.sqlite3"), store_root=str(root / "store"))
    db.event("loop", "live agent loop starts")

    roles = {}
    for role, model in (
        ("translator", _env("ARMARIUM_LIVE_TRANSLATOR_MODEL", "Qwen4-35B")),
        ("reviewer", _env("ARMARIUM_LIVE_REVIEWER_MODEL", "Qwen3.8-27B")),
        ("fixer", _env("ARMARIUM_LIVE_FIXER_MODEL", "Qwen3.8-27B")),
        # The librarian files what the chapter learned and writes no prose, so it is the role with the
        # least excuse for the expensive model - which is also what the settings panel should say.
        ("librarian", _env("ARMARIUM_LIVE_LIBRARIAN_MODEL", "Qwen3.8-27B")),
    ):
        if model:
            roles[role] = {"model": model, "runtime": "pi"}
    db.set_setting(
        "provider",
        {
            "base_url": base,
            "model": _env("ARMARIUM_PI_MODEL") or roles.get("translator", {}).get("model") or "default",
            "runtime": "pi",
            "roles": roles,
            "api_key_env": "ARMARIUM_LLM_API_KEY",
            "extra_headers": {},
            "concurrency": 1,
            "agent_concurrency": 1,
            "timeout_s": 0,
            "thinking": _env("ARMARIUM_LIVE_THINKING", "auto"),
        },
    )

    # The router exception, pushed and *waited for*, before any job leaves this box. `dispatch`
    # pushes it too, but the guest installs it with a systemd path unit a second later, and a `pi`
    # that starts before the rule exists fails every call for a reason the model has nothing to do
    # with. The guest reports the list its proxy file holds and what its own ruleset says; that pair
    # is the only answer worth waiting on, because a write that failed quietly is the failure that
    # made every scrape die three layers from its cause.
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
        # The shipped set minus `scrape`: this loop never asks a site for anything (the chapter text is
        # already in the store), and a worker that *could* scrape would go and ask the real site.
        # Derived from `Worker.types` rather than listed by hand because a type the app gains and this
        # fixture forgets starves here in silence - which is exactly how a librarian pass that was never
        # claimed looked for seven minutes: like a model that had nothing to say.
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
    repo.upsert_glossary(db, novel_id, **TABLE_NAME)
    library = agent_result.library_for(db, store, novel_id)
    library.ensure()
    # The entry *file*, not just its index row: an entry file is the truth and `library_index` is a
    # cache rebuilt from the files, so a row written without a file is gone by the next dispatch —
    # which is exactly how the first live run lost 明野 from the cast and never checked the spelling.
    person = from_text(FILE_NAME)
    write_entry(library.entry_path(slug_of(person.term)), person)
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
    """translate → review → (fix → re-review) → `final`, with a model that costs money per token.

    This is the proof the whole cutover was for, and each assertion is a failure that already
    happened once in the real thing: a run that reported no tokens because the reader chased a shape
    only the mock emitted; a draft that came back and was never reviewed; a review that queued a
    fixer whose job no worker claimed; a chapter that could not be called finished by anything.
    """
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
    # The accounting. A chapter can translate perfectly and still report nothing spent, which is what
    # the first live run did: `usage` was read from a key real pi never emits.
    assert all(int(r["tokens_out"] or 0) > 0 for r in runs), [
        (r["role"], r["tokens_in"], r["tokens_out"]) for r in runs
    ]
    assert all(int(r["tokens_in"] or 0) > 0 for r in runs), [
        (r["role"], r["tokens_in"], r["tokens_out"]) for r in runs
    ]
    # What the box actually did is stored, not lost with the box.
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
    # A name the *table* decided has to have become a card the agent was shown, and the person who
    # arrived as a file stays the authority on himself.
    library = agent_result.library_for(db, store, novel_id)
    sect = (library.root / "cast" / "青云宗.md").read_text(encoding="utf-8")
    assert "Qingyun Sect" in sect, sect
    person = (library.root / "cast" / "明野.md").read_text(encoding="utf-8")
    assert "not going up" in person, person

    # A chapter that is settled files its names. Offline this is a mock returning a card; here a real
    # model reads the cast and rewrites one, which is the only way to learn whether the brief, the
    # `out/library/` shape and the patch gate hold with something that has opinions.
    _run_librarian(live)
    runs = _runs(db)
    filing = [r for r in runs if r["role"] == "librarian"]
    assert filing, f"the final chapter queued no librarian\n{_report(db, novel_id, chapter_id)}"
    assert filing[0]["state"] == "done", filing[0]
    assert int(filing[0]["tokens_out"] or 0) > 0, filing[0]
    assert filing[0]["events_path"] and "message_end" in store.text_of(filing[0]["events_path"])
    # Whatever it proposed, what was decided is still decided: an unlocked field may move and a locked
    # one may not, and either way the file has to still be an entry the app can read.
    after_sect = from_text((library.root / "cast" / "青云宗.md").read_text(encoding="utf-8"))
    assert after_sect.target == "Qingyun Sect", after_sect
    after_person = from_text((library.root / "cast" / "明野.md").read_text(encoding="utf-8"))
    assert after_person.target == "Ming Ye" and after_person.gender == "male", after_person
    refused = json.loads(filing[0]["problems_json"] or "[]")
    for problem in refused:
        assert "refused" in str(problem), problem
    # The index is a cache of the files and the librarian just changed some of them.
    from app.library import index as library_index

    rebuilt = library_index.rebuild(db, novel_id, library)
    assert not rebuilt.get("broken"), rebuilt
    # name → slug, not name → filename: the slug is the entry's identity and `.md` is how it is stored.
    assert library_index.claims(db, novel_id, ["青云宗"]) == {"青云宗": "青云宗"}, "the sect's own file"
    assert (library.root / "cast" / "青云宗.md").exists()


def _runs(db) -> list[dict]:
    return [dict(r) for r in db.conn.execute("select * from agent_runs order by dispatched_at").fetchall()]


def _run_librarian(live, deadline_s: int = LIBRARIAN_DEADLINE_S) -> None:
    """Tick until the chapter's librarian pass has answered, or the clock says stop.

    The pass loop above leaves the moment the chapter is `final`, and the filing is what a final
    chapter asks for *next* - so it gets its own bounded wait rather than a longer deadline on a test
    whose first job was to finish translating.
    """
    started = time.time()
    while time.time() - started < deadline_s:
        live["worker"].tick(max_jobs=1)
        if any(r["role"] == "librarian" and r["state"] != "running" for r in _runs(live["db"])):
            return
        time.sleep(2)
    raise AssertionError(f"the librarian did not answer in {deadline_s}s\n{_runs(live['db'])}")
