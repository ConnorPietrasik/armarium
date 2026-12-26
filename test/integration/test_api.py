"""The UI-facing API: gates first, then the payloads the SPA renders."""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import asdict
from zoneinfo import ZoneInfo

import pytest

from app import drain, jobs, repo
from app.quiet import QuietWindow
from app.worker import Worker

HEADERS = {"x-armarium-edge-key": "edge-key-123", "remote-groups": "admins"}


# --- the gate ---------------------------------------------------------------

ROUTES = [
    ("get", "/api/novels"),
    ("get", "/api/novels/1"),
    ("post", "/api/novels"),
    ("get", "/api/chapters/1"),
    ("get", "/api/translations/1"),
    ("get", "/api/chapters/1/raw"),
    ("get", "/api/chapters/1/runs"),
    ("get", "/api/agent-runs/abc/artifact?name=job.json"),
    ("get", "/api/novels/1/notes"),
    ("get", "/api/queue"),
    ("post", "/api/chapters/1/retry"),
    ("post", "/api/novels/1/pause"),
    ("post", "/api/novels/1/resume"),
    ("post", "/api/novels/1/archive"),
    ("get", "/api/novels/1/space"),
    ("delete", "/api/novels/1"),
    ("post", "/api/novels/1/read/3"),
    ("get", "/api/novels/1/library"),
    ("get", "/api/novels/1/library/slug"),
    ("put", "/api/novels/1/library/slug"),
    ("post", "/api/novels/1/library"),
    ("post", "/api/novels/1/library/rebuild"),
    ("put", "/api/novels/1/library/text"),
    ("post", "/api/novels/1/library/rename"),
    ("get", "/api/adapters"),
    ("get", "/api/adapters/goodsite/source"),
    ("post", "/api/adapters/goodsite/quarantine"),
    ("get", "/api/settings"),
    ("put", "/api/settings"),
    ("post", "/api/settings/preflight"),
    ("get", "/api/doctor"),
    ("get", "/api/events"),
    ("get", "/api/stream"),
    ("get", "/"),
    ("get", "/novel/1"),
    ("get", "/static/app.js"),
    ("get", "/api/not-a-real-endpoint"),
    ("post", "/api/translations/1/current"),
    ("get", "/api/translations/1/names"),
]


@pytest.mark.parametrize("method,path", ROUTES)
def test_every_route_needs_the_edge_key(ui_client, method, path):
    r = ui_client.request(method.upper(), path, headers={"x-armarium-edge-key": "", "remote-groups": ""})
    assert r.status_code == 403, f"{method.upper()} {path} answered {r.status_code} without a key"
    assert "edge key" in r.text


@pytest.mark.parametrize("method,path", ROUTES)
def test_the_admins_group_is_required_too(ui_client, method, path):
    r = ui_client.request(method.upper(), path, headers={"remote-groups": "everyone"})
    assert r.status_code == 403 and "Remote-Groups" in r.text


def test_healthz_is_the_one_open_route_because_it_answers_nothing(ui_client):
    r = ui_client.get("/healthz", headers={"x-armarium-edge-key": "", "remote-groups": ""})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert "store_free_gb" in r.json()
    # update.sh reads the staleness bound from here rather than keeping its own copy of it
    assert r.json()["worker_stale_s"] > 0


def test_sse_stream_is_guarded_and_streams(seeded, ui_client):
    with ui_client.stream("GET", "/api/stream?until_s=0.6") as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        assert r.headers["x-accel-buffering"] == "no", "Traefik must not buffer this"
        lines = list(r.iter_lines())
    assert lines[0].startswith("retry:"), "first frame tells the browser how to reconnect"


def test_sse_replays_recent_progress_then_follows(seeded, ui_client):
    seeded["db"].event("unittest", "hello from the gate")
    with ui_client.stream("GET", "/api/stream?until_s=1.0") as r:
        data = [json.loads(line[5:].strip()) for line in r.iter_lines() if line.startswith("data:")]
    messages = [d["message"] for d in data]
    assert messages[-1] == "hello from the gate", "a reconnect sees what happened while away"
    assert all("id" in d and "type" in d for d in data)


# --- library ----------------------------------------------------------------


def test_novels_list_carries_progress(ui_client, seeded):
    r = ui_client.get("/api/novels")
    assert r.status_code == 200
    row = r.json()[0]
    assert row["title"] == "例书" and row["state"]
    assert row["progress"]["total"] == 1 and row["progress"]["final"] == 1


def test_novel_detail_carries_chapters_progress_and_events(ui_client, seeded):
    r = ui_client.get(f"/api/novels/{seeded['novel_id']}")
    body = r.json()
    assert body["chapters"][0]["number"] == 1
    assert body["progress"] == {"total": 1, "final": 1} or body["progress"]["final"] == 1
    assert "glossary" not in body and "pronouns" not in body
    assert "unittest" not in json.dumps(body["events"])
    assert body["events"], "the UI reads this list"


def test_unknown_ids_are_404_not_500(ui_client, seeded):
    assert ui_client.get("/api/novels/9999").status_code == 404
    assert ui_client.get("/api/chapters/9999").status_code == 404
    assert ui_client.get("/api/translations/9999").status_code == 404


def test_chapter_detail_carries_translation_annotations_findings_and_history(ui_client, seeded):
    r = ui_client.get(f"/api/chapters/{seeded['chapter_id']}")
    body = r.json()
    assert body["state"] == "final"
    assert body["translation"]["id"] == seeded["translation_id"]
    assert body["translation"]["model"] == "radiance"
    assert "prompt_version" in body["translation"] and body["translation"]["prompt_version"].startswith("agent:")
    assert all(a["span_end"] > a["span_start"] for a in body["annotations"]), "offsets resolved"
    assert body["findings"] == [], "a clean review leaves nothing open"
    assert [h["id"] for h in body["history"]] == [seeded["translation_id"]]


def test_translation_text_is_plain_text(ui_client, seeded):
    r = ui_client.get(f"/api/translations/{seeded['translation_id']}")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    assert "\n" in r.text and "<p>" not in r.text


def test_raw_view_is_text_plain_never_rendered(ui_client, seeded):
    r = ui_client.get(f"/api/chapters/{seeded['chapter_id']}/raw")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    assert "text/html" not in r.headers["content-type"], "scraped bytes are data, not markup"
    assert 'id="Content"' in r.text, "the stored HTML is exactly what was fetched"


def test_cultural_notes_are_listed_per_novel(db, store, ui_client, seeded):
    tid = seeded["translation_id"]
    store_text = store.text_of(repo.get_translation(db, tid)["target_path"])
    at = store_text.find("\n") + 1
    repo.add_annotations(
        db,
        tid,
        [
            {
                "span_start": at,
                "span_end": at + 5,
                "kind": "cultural",
                "note": "铁公鸡 rendered literally as iron rooster",
            }
        ],
    )
    r = ui_client.get(f"/api/novels/{seeded['novel_id']}/notes")
    assert r.status_code == 200
    notes = r.json()
    mine = [n for n in notes if "iron rooster" in n["note"]]
    assert mine and mine[0]["kind"] == "cultural" and mine[0]["chapter"] == 1
    assert all("translation_id" in n for n in notes), "each note is traceable to a candidate"


# --- operations -------------------------------------------------------------


def test_queue_and_reading_position_drive_priority(ui_client, db, seeded):
    q = ui_client.get("/api/queue").json()
    assert q["counts"]["ready"] == 1 and len(q["jobs"]) == 1
    assert q["jobs"][0]["chapter_number"] == 1
    assert q["worker_age_s"] is None
    assert q["worker_stale_s"] > 0, "the panel must not keep its own copy of the staleness bound"
    db.set_setting("worker_heartbeat:agent:1", {"at": repo.now(), "worker": "host:1:2:agent:1", "purpose": "agent"})
    assert float(ui_client.get("/api/queue").json()["worker_age_s"]) < 5

    other = ui_client.post("/api/novels", json={"url": "https://shape-a.example/read/42424/", "dispatch": False})
    nid = other.json()["novel_id"]
    r = ui_client.post(f"/api/novels/{nid}/read/7")
    assert r.json()["ok"] is True
    assert db_read_last_read(seeded["db"], nid) == 7


def db_read_last_read(db, novel_id):
    return db.conn.execute("select last_read_number n from novels where id = ?", (novel_id,)).fetchone()["n"]


def test_the_queue_says_when_an_update_is_holding_it(ui_client, db):
    """A drain stops every loop claiming while the loops keep beating, which is what a queue that has
    stopped looks like from the outside. The panel needs the hold and its countdown to tell the two
    apart, and the doctor is behind a button on the same page — it cannot be the only place."""
    assert ui_client.get("/api/queue").json()["drain"] == {"held": False, "left_s": None, "by": None}

    drain.hold(db, 600, by="deploy/update.sh")

    held = ui_client.get("/api/queue").json()["drain"]
    assert held["held"] is True
    assert held["by"] == "deploy/update.sh"
    assert 590 < held["left_s"] <= 600, held

    drain.release(db)

    assert ui_client.get("/api/queue").json()["drain"]["held"] is False


def test_an_expired_hold_is_not_a_hold(ui_client, db):
    """A flag left behind by a killed update has expired; reporting it as a live hold would keep an
    operator waiting on a queue that is in fact free to claim again."""
    drain.hold(db, -1, by="deploy/update.sh")

    assert ui_client.get("/api/queue").json()["drain"] == {"held": False, "left_s": None, "by": None}


def test_mark_incomplete_clears_the_verdict_and_makes_the_poll_due(ui_client, seeded, db):
    """A false complete is the operator's to undo: the flag clears, the last poll is
    forgotten, and the next scrape-loop pass polls again instead of waiting out the
    poll interval. The stored status stays as the site wrote it."""
    novel_id = seeded["novel_id"]
    db.write("update novels set complete = 1, status = '完本', last_poll = ? where id = ?", (repo.now(), novel_id))
    assert jobs.poll_due(db, ts=repo.now()) == []
    out = ui_client.post(f"/api/novels/{novel_id}/mark-incomplete")
    assert out.status_code == 200 and out.json() == {"ok": True, "complete": 0}
    row = repo.get_novel(db, novel_id)
    assert (row["complete"], row["status"], row["last_poll"]) == (0, "完本", None)
    assert novel_id in {int(r["id"]) for r in jobs.poll_due(db, ts=repo.now())}
    assert ui_client.post("/api/novels/999999/mark-incomplete").status_code == 404


def test_retry_and_resume_requeue_work(ui_client, seeded, db):
    repo.set_chapter_state(seeded["db"], seeded["chapter_id"], "failed", "router 503")
    r = ui_client.post(f"/api/chapters/{seeded['chapter_id']}/retry")
    assert r.json()["ok"] is True
    assert jobs.counts(seeded["db"])["ready"] == 1, "one job per chapter: retry never piles up"

    jobs.enqueue(seeded["db"], "translate", novel_id=seeded["novel_id"])
    job = jobs.claim(seeded["db"], "w")
    jobs.finish(seeded["db"], int(job.id), ok=False, error="boom", park=True)
    out = ui_client.post(f"/api/novels/{seeded['novel_id']}/resume").json()
    assert out["requeued"] >= 1 and jobs.counts(seeded["db"])["ready"] >= 1


def test_pause_holds_the_novels_work_until_the_resume(ui_client, seeded, db):
    """Pause is a person's stop: the ready chapter work is no longer claimed, and nothing is
    taken off the queue; the resume releases it. This is the quiet window a retranslate in
    the middle of a book waits for."""
    novel_id = seeded["novel_id"]
    jobs.enqueue(db, "scrape", novel_id=novel_id, payload={"url": "https://shape-a.example/", "mode": "bulk"})
    assert ui_client.post(f"/api/novels/{novel_id}/pause").json() == {"ok": True, "held": 2}
    assert repo.get_novel(db, novel_id)["state"] == "paused"
    assert jobs.claim(db, "w", ("translate",)) is None, "held work is not claimed"
    assert jobs.claim(db, "w", ("scrape",)) is None, "a scrape is held with the book, not just its chapters"
    assert jobs.counts(db).get("ready") == 2, "…and it is not lost"
    ui_client.post(f"/api/novels/{novel_id}/resume")
    assert jobs.claim(db, "w", ("translate",)) is not None, "the resume releases it"
    assert jobs.claim(db, "w", ("scrape",)) is not None, "the resume releases the scrape too"


def test_pause_held_counts_only_work_claimable_now(ui_client, seeded, db):
    """`held` is the work that just stopped being claimable: a ready job still
    waiting out its `not_before` was not claimable either way, so it is not
    counted — but it stays on the queue, held like the rest."""
    novel_id = seeded["novel_id"]
    delayed = jobs.enqueue(db, "scrape", novel_id=novel_id, payload={"url": "https://shape-a.example/", "mode": "bulk"})
    db.write("update jobs set not_before = ? where id = ?", (repo.now() + 3600, delayed))
    assert ui_client.post(f"/api/novels/{novel_id}/pause").json() == {"ok": True, "held": 1}
    assert jobs.counts(db).get("ready") == 2, "the delayed job is held, not dropped"
    ui_client.post(f"/api/novels/{novel_id}/resume")
    assert jobs.claim(db, "w", ("translate",)) is not None, "resuming releases the due work"
    assert jobs.claim(db, "w", ("scrape",)) is None, "the delayed scrape waits out its own delay"


def test_pause_and_resume_refuse_drafting_and_archived(ui_client, seeded, db):
    """Pause/resume flip the state, so they refuse a `drafting` novel (whose adapter
    pipeline already holds its work) and an archived one (off the shelf)."""
    novel_id = seeded["novel_id"]
    repo.set_novel_state(db, novel_id, "drafting")
    assert ui_client.post(f"/api/novels/{novel_id}/pause").status_code == 409
    assert ui_client.post(f"/api/novels/{novel_id}/resume").status_code == 409
    assert repo.get_novel(db, novel_id)["state"] == "drafting", "a refusal moves nothing"
    repo.set_novel_state(db, novel_id, "translating")
    repo.set_novel_archived(db, novel_id, True)
    assert ui_client.post(f"/api/novels/{novel_id}/pause").status_code == 409
    assert ui_client.post(f"/api/novels/{novel_id}/resume").status_code == 409
    assert repo.get_novel(db, novel_id)["state"] == "translating"


def test_archiving_takes_a_novel_off_the_shelf_without_deleting_it(ui_client, seeded, db):
    """Archived means hidden, un-polled and idle — never gone."""
    novel_id = seeded["novel_id"]
    assert len(ui_client.get("/api/novels").json()) == 1

    out = ui_client.post(f"/api/novels/{novel_id}/archive", json={"archived": True}).json()
    assert out["ok"] is True and out["archived"] == 1
    assert out["jobs"] == 1, "the queued job the fixture left waiting is parked"
    assert ui_client.get("/api/novels").json() == [], "off the shelf"
    shown = ui_client.get("/api/novels?archived=1").json()
    assert [n["id"] for n in shown] == [novel_id], "and one parameter away"
    detail = ui_client.get(f"/api/novels/{novel_id}")
    assert detail.status_code == 200 and detail.json()["chapters"], "still readable"
    assert jobs.poll_due(db) == [], "not polled: an archive is how you say stop asking that site"
    assert jobs.counts(db)["parked"] == 1

    back = ui_client.post(f"/api/novels/{novel_id}/archive", json={"archived": False}).json()
    assert back["archived"] == 0 and back["jobs"] == 1, "the same door puts it back"
    assert len(ui_client.get("/api/novels").json()) == 1
    assert jobs.counts(db)["ready"] == 1


def test_unarchiving_does_not_wake_work_a_reviewer_parked(ui_client, seeded, db):
    """`requeue_failed` would wake a stalled chapter too, and nobody asked for that."""
    novel_id, chapter_id = seeded["novel_id"], seeded["chapter_id"]
    jobs.finish(db, int(jobs.claim(db, "w1").id), ok=False, error="blocked: 2 blocking findings", park=True)
    jobs.enqueue(db, "translate", novel_id=novel_id, chapter_id=chapter_id)

    ui_client.post(f"/api/novels/{novel_id}/archive", json={"archived": True})
    assert jobs.counts(db)["parked"] == 2
    out = ui_client.post(f"/api/novels/{novel_id}/archive", json={"archived": False}).json()
    assert out["jobs"] == 1, "only the row archiving stopped"
    assert jobs.counts(db)["ready"] == 1 and jobs.counts(db)["parked"] == 1


def test_an_archived_novel_gets_no_new_work(ui_client, seeded, db, store):
    """Archiving parks what is waiting; this is what arrives afterwards."""
    novel_id, chapter_id = seeded["novel_id"], seeded["chapter_id"]
    ui_client.post(f"/api/novels/{novel_id}/archive", json={"archived": True})
    jobs.enqueue(db, "translate", novel_id=novel_id, chapter_id=chapter_id)

    worker = Worker(db, store, name="archive-gate", purpose="agent")
    out = worker.tick(max_jobs=1)
    assert out and "archived" in out[0][1], out
    assert jobs.counts(db)["parked"] >= 1, "parked, not failed: un-archiving is meant to be enough"


def test_settings_never_echo_the_key_and_preflight_reports_the_router(ui_client, seeded, router):
    s = ui_client.get("/api/settings").json()
    assert s["provider"]["model"] == "radiance"
    assert "api_key_env" not in s["provider"], "the key is one fixed env var, not a setting"
    assert "mock-llm-key" not in json.dumps(s), "the secret never enters the DB or this response"

    r = ui_client.post("/api/settings/preflight")
    assert r.status_code == 200 and r.json()["ok"] is True and r.json()["latency_ms"] >= 0

    router.faults(models=["other-model"])
    bad = ui_client.post("/api/settings/preflight")
    assert bad.status_code == 409 and "not served" in bad.json()["reason"]
    assert ui_client.get("/api/settings").json()["preflight"]["ok"] is False


def test_settings_put_is_recorded_as_an_event(ui_client, seeded, db):
    ui_client.put("/api/settings", json={"fix_rounds": 2, "site_request_gap_s": 300})
    assert db.setting("fix_rounds") == 2 and db.setting("site_request_gap_s") == 300
    assert any(e["type"] == "settings" for e in db.recent_events(10))


def test_the_quiet_window_is_only_saved_if_it_would_be_used(ui_client, seeded, db):
    """The window is drawn from what is stored, on every ask, so a value that would be discarded
    has to be refused at the door rather than quietly running as the default."""
    window = {"start": "03:30", "tz": "Asia/Tokyo", "mean_s": 21600, "spread_s": 1800, "open_jitter_s": 900}
    r = ui_client.put("/api/settings", json={"quiet_window": window})
    assert r.status_code == 200, r.text
    assert db.setting("quiet_window") == window

    for bad in (
        {"quiet_window": "nope"},
        {"quiet_window": {"start": "4pm"}},
        {"quiet_window": {"enabled": "no"}},
        {"quiet_window": {"mean_s": 30}},
        {"quiet_window": {"spread_s": 32400}},
        {"quiet_window": {"mean_s": 32400, "hours": 9}},
    ):
        r = ui_client.put("/api/settings", json=bad)
        assert r.status_code == 400, (bad, r.status_code)
        assert r.json()["error"], bad

    assert db.setting("quiet_window") == window, "and a refused window is the one already stored"


def test_the_queue_says_which_sites_are_dark(ui_client, db, monkeypatch):
    """The panel's sites table has to read the same window the worker refuses with, or it tells
    the operator a dark site is due while the queue is holding it."""
    quiet = QuietWindow(start="00:00", tz="UTC", mean_s=6 * 3600.0, spread_s=0.0, open_jitter_s=0.0)
    db.set_setting("quiet_window", asdict(quiet))
    day = dt.datetime.now(ZoneInfo("UTC")).date()
    opened, closes = quiet.draw("shape-b.example", day)
    monkeypatch.setattr(repo, "now", lambda: (opened + closes) / 2)
    repo.claim_site(db, "shape-b.example", 240, quiet=QuietWindow(enabled=False))
    sites = {s["host"]: s for s in ui_client.get("/api/queue").json()["sites"]}
    assert sites["shape-b.example"]["due"] is False
    assert sites["shape-b.example"]["due_in_s"] == round(closes - (opened + closes) / 2)


def test_doctor_reports_locally_without_lying_about_the_server(ui_client, seeded):
    r = ui_client.get("/api/doctor")
    assert r.status_code == 200
    body = r.json()
    checks = {c["name"]: c for c in body["checks"]}
    assert checks["app_healthz"]["state"] == "ok"
    assert checks["db_writable"]["state"] == "ok"
    assert checks["adapter_registry"]["state"] == "ok"
    assert checks["model_router"]["state"] in ("ok", "skip")
    assert checks["edge_key"]["state"] == "skip", "host .env files are not this machine's business"
    assert body["state"] in ("ok", "warn"), "a laptop run never reports fail for server-only checks"


# --- the SPA shell ----------------------------------------------------------


def test_the_app_serves_the_shell_for_any_client_route(ui_client):
    for path in ("/", "/novel/3", "/read/12", "/ops"):
        r = ui_client.get(path)
        assert r.status_code == 200 and "Armarium" in r.text
        assert 'src="/static/app.js"' in r.text, "one shell: the hash route is the client's business"


def test_static_assets_are_served(ui_client):
    for path in ("/static/app.js", "/static/style.css"):
        r = ui_client.get(path)
        assert r.status_code == 200 and len(r.text) > 400, path


def test_unknown_api_paths_answer_json_not_the_shell(ui_client):
    r = ui_client.get("/api/not-a-real-endpoint")
    assert r.status_code == 404 and r.json()["error"] == "no such endpoint"


def test_the_candidate_view_carries_what_the_reader_shows(ui_client, seeded):
    body = ui_client.get(f"/api/chapters/{seeded['chapter_id']}").json()
    t = body["translation"]
    assert t["status"] == "final" and t["target_path"].endswith(".md")
    assert t["tokens_in"] > 0 and t["tokens_out"] > 0, "each candidate records what it cost"
    assert json.loads(t["reviewer_verdict_json"])["verdict"] == "clean"
    assert body["history"] and body["history"][-1]["id"] == seeded["translation_id"]


def test_moving_the_current_pointer_never_touches_history(ui_client, seeded, db, store):
    tid = seeded["translation_id"]
    cur = db.conn.execute("select * from translations where id = ?", (tid,)).fetchone()
    _, path = store.put_text("translations", seeded["novel_id"], "a corrected reading\n\nsecond paragraph")
    tid2 = db.conn.execute(
        "insert into translations(chapter_id, revision_id, created_at, model, status, target_path, fix_rounds_used) values(?,?,?,?,?,?,?)",
        (cur["chapter_id"], cur["revision_id"], repo.now(), "other-model", "final", path, 0),
    ).lastrowid

    assert ui_client.post(f"/api/translations/{tid2}/current").json()["previous"] == tid
    assert int(repo.get_chapter(db, seeded["chapter_id"])["current_translation"]) == tid2
    assert ui_client.get(f"/api/translations/{tid2}").text.startswith("a corrected reading")
    assert ui_client.get(f"/api/translations/{tid}").status_code == 200, "the old candidate survives"
    assert any("is now current" in e["message"] for e in db.recent_events(20, seeded["novel_id"]))


def test_the_spa_only_calls_endpoints_that_exist(ui_client):
    import re
    from pathlib import Path

    js = (Path(__file__).resolve().parents[2] / "static" / "app.js").read_text(encoding="utf-8")
    used = {re.sub(r"\$\{[^}]*\}", "1", p) for p in re.findall(r"""[`"'](/(?:api|healthz|static)/[^`"'?]*)""", js)}
    assert len(used) >= 10, f"the extraction found almost nothing: {sorted(used)}"

    templates = [r.path for r in ui_client.app.routes if hasattr(r, "path")]
    patterns = {
        t: re.compile("^" + "".join("/[^/]+" if seg.startswith("{") else "/" + re.escape(seg) for seg in t.strip("/").split("/")) + "$")
        for t in templates
    }
    dead = [u for u in sorted(used) if not any(rx.fullmatch(u) for rx in patterns.values())]
    assert not dead, f"the SPA calls paths that do not exist: {dead}"


def test_adding_a_novel_can_name_the_adapter(db, ui_client_with_vm, site):
    """The guest will not guess which adapter owns a URL, so the API has to carry the name."""
    from app import jobs

    r = ui_client_with_vm.post("/api/novels", json={"url": site.url("/read/27965/"), "adapter_id": "shape_a"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["novel_id"] and body["probe"]["title"] == "例书"
    assert isinstance(body["probe"]["chapters"], int), "the library line prints this as a count"
    row = db.conn.execute("select adapter_id from novels where id = ?", (body["novel_id"],)).fetchone()
    assert row["adapter_id"] == "shape_a", "stored: later dispatches name it instead of guessing"
    assert jobs.queue(db, 5), "the scrape job is queued"


def test_adding_the_same_url_twice_is_answered_once_and_never_a_500(ui_client, db):
    """A re-added URL is the same novel: the second add must name it again, not chase a phantom id."""
    url = "https://nowhere-yet.example/read/1.html"
    first = ui_client.post("/api/novels", json={"url": url})
    assert first.status_code == 200, first.text
    again = ui_client.post("/api/novels", json={"url": url})
    assert again.status_code == 200, again.text
    assert again.json()["novel_id"] == first.json()["novel_id"]
    assert db.conn.execute("select count(*) n from novels").fetchone()["n"] == 1
    assert db.conn.execute("select count(*) n from events where type = 'error'").fetchone()["n"] == 0


def test_the_shelf_badges_a_novel_that_gained_chapters_and_clears_when_looked_at(ui_client, db, novel):
    repo.upsert_chapter(db, novel, number=1, title="a")
    assert ui_client.get("/api/novels").json()[0]["new_chapters"] == 0, "never looked at: nothing is new"

    assert ui_client.post(f"/api/novels/{novel}/seen").json()["seen_chapter_id"] > 0
    repo.upsert_chapter(db, novel, number=2, title="b")
    repo.upsert_chapter(db, novel, number=3, title="c")
    assert ui_client.get("/api/novels").json()[0]["new_chapters"] == 2

    assert ui_client.post(f"/api/novels/{novel}/seen").status_code == 200
    assert ui_client.get("/api/novels").json()[0]["new_chapters"] == 0
    assert ui_client.post("/api/novels/999999/seen").status_code == 404


def test_role_models_round_trip_through_settings(ui_client, seeded):
    r = ui_client.put(
        "/api/settings",
        json={
            "provider": {
                "providers": {
                    "default": {
                        "base_url": "https://tp2.example/v1",
                        "model": "Qwen3.8-27B",
                    }
                },
                "roles": {
                    "translator": {"provider": "default", "model": "Qwen4-35B"},
                    "reviewer": {"provider": "default", "model": "Qwen3.8-27B"},
                },
            }
        },
    )
    assert r.status_code == 200, r.text
    roles = ui_client.get("/api/settings").json()["provider"]["roles"]
    assert roles["translator"]["model"] == "Qwen4-35B"
    assert roles["reviewer"]["model"] == "Qwen3.8-27B"


# --- the run inspector -------------------------------------------------------


def _one_run(seeded) -> str:
    """One refused translator run, with the three objects it left in the store."""
    db, store = seeded["db"], seeded["store"]
    novel_id, chapter_id = seeded["novel_id"], seeded["chapter_id"]
    _, job_path = store.put_text("agent_jobs", novel_id, '{"role": "translator", "files": {}}')
    _, events_path = store.put_text("agent_events", novel_id, '{"type":"tool_call","name":"read"}\n')
    _, kept_path = store.put_text("model_output", novel_id, "# Chapter 1\n\nXizhi looked up.\n")
    repo.record_agent_dispatch(
        db,
        job_id="run-inspect-1",
        role="translator",
        novel_id=novel_id,
        chapter_id=chapter_id,
        revision_id=None,
        library_digest="deadbeef",
        job_path=job_path,
    )
    repo.finish_agent_run(
        db,
        "run-inspect-1",
        state="refused",
        reason="no JSON object in model output",
        events_path=events_path,
        files=[f"draft.md:{kept_path}"],
        problems=[{"kind": "parse", "detail": "the answer opened an object and never closed it"}],
        directives=["> note: the last paragraph is cut off"],
    )
    return "run-inspect-1"


def test_a_chapter_shows_the_runs_behind_it(seeded, ui_client):
    _one_run(seeded)
    out = ui_client.get(f"/api/chapters/{seeded['chapter_id']}/runs", headers=HEADERS).json()
    assert len(out["runs"]) == 1
    run = out["runs"][0]
    assert run["role"] == "translator" and run["state"] == "refused"
    assert run["reason"] == "no JSON object in model output"
    assert run["problems"][0]["kind"] == "parse", "the problems a refusal was filed under are the point"
    assert run["directives"], "the draft's own `> note:` lines travel to the operator"
    assert {a["name"] for a in run["artifacts"]} == {"job.json", "events.jsonl", "draft.md"}


def test_the_job_and_the_answer_of_a_run_can_be_read_back(seeded, ui_client):
    job_id = _one_run(seeded)
    job = ui_client.get(f"/api/agent-runs/{job_id}/artifact?name=job.json", headers=HEADERS)
    assert job.status_code == 200 and '"role": "translator"' in job.text
    kept = ui_client.get(f"/api/agent-runs/{job_id}/artifact?name=draft.md", headers=HEADERS)
    assert kept.status_code == 200 and "Xizhi looked up" in kept.text, (
        "an answer that could not be parsed is kept precisely so it can be read here"
    )
    events = ui_client.get(f"/api/agent-runs/{job_id}/artifact?name=events.jsonl", headers=HEADERS)
    assert events.status_code == 200 and "tool_call" in events.text


def test_an_artifact_is_named_and_never_pathed(seeded, ui_client):
    """The client names an artifact; the path comes out of the run's own row and must be in the store."""
    job_id = _one_run(seeded)
    for attempt in ("../../etc/passwd", "/etc/passwd", "draft.md:/etc/passwd", "nope.json"):
        r = ui_client.get(f"/api/agent-runs/{job_id}/artifact?name={attempt}", headers=HEADERS)
        assert r.status_code == 404, f"{attempt} answered {r.status_code}"
        assert "it has" in r.text, "the refusal names what the run does have, or it is a dead end"
    assert ui_client.get("/api/agent-runs/no-such-run/artifact?name=job.json", headers=HEADERS).status_code == 404


def test_an_object_that_is_gone_says_so(seeded, ui_client):
    """A purged novel's run rows are deleted with it, but a store move is not: 410, not a stack trace."""
    job_id = _one_run(seeded)
    run = repo.get_agent_run(seeded["db"], job_id)
    from pathlib import Path

    Path(run["events_path"]).unlink()
    names = {
        a["name"]: a for a in ui_client.get(f"/api/chapters/{seeded['chapter_id']}/runs", headers=HEADERS).json()["runs"][0]["artifacts"]
    }
    assert names["events.jsonl"]["present"] is False and names["job.json"]["present"] is True
    r = ui_client.get(f"/api/agent-runs/{job_id}/artifact?name=events.jsonl", headers=HEADERS)
    assert r.status_code == 410 and "not in the store" in r.text


def test_provider_put_refuses_unknown_providers_and_roles(ui_client, seeded):
    bad = [
        {"providers": {"default": {"base_url": "https://x/v1"}}, "roles": {"fixer": {"provider": "gone"}}},
        {"providers": {"default": {"base_url": "https://x/v1"}}, "roles": {"typo": {"provider": "default"}}},
        {"providers": {"default": {"base_url": "ftp://x/v1"}}},
        {"providers": {}},
        {"providers": {"default": {"base_url": "https://x/v1", "retries": -1}}},
        {"providers": {"default": {"base_url": "https://x/v1"}}, "roles": {"fixer": {"provider": ["default"]}}},
    ]
    for body in bad:
        r = ui_client.put("/api/settings", json={"provider": body})
        assert r.status_code == 400, (body, r.text)
    good = ui_client.put(
        "/api/settings",
        json={
            "provider": {"providers": {"default": {"base_url": "https://x/v1", "model": "m"}}, "roles": {"fixer": {"provider": "default"}}}
        },
    )
    assert good.status_code == 200, good.text
