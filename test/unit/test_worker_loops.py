"""The machinery that makes several loops in one queue safe: leases, heartbeats, site gates."""

from __future__ import annotations

import datetime as dt
import os
import socket
import subprocess
import sys
import threading
import time
from dataclasses import asdict
from zoneinfo import ZoneInfo

from app import jobs, repo
from app.quiet import QuietWindow
from app.worker import (
    HEARTBEAT_KEEP_S,
    HEARTBEAT_PREFIX,
    PLAN_PREFIX,
    PRUNE_AFTER_S,
    RETRY_S,
    Sites,
    Worker,
    _started,
    drop_plan,
    expected_beats,
    expected_loops,
    heartbeats,
    owner_alive,
    prune_heartbeats,
    record_plan,
)


def _job(db, *, state: str, claimed_by: str | None = None, claimed_at: float | None = None, type_: str = "translate") -> int:
    return db.insert(
        "insert into jobs(type, payload_json, state, claimed_by, claimed_at, created_at) values(?,?,?,?,?,?)",
        (type_, "{}", state, claimed_by, claimed_at, 0.0),
    )


def _claimed_at(db, job_id: int) -> float:
    row = db.conn.execute("select claimed_at from jobs where id = ?", (job_id,)).fetchone()
    return float(row["claimed_at"] or 0.0)


def test_renew_claims_only_touches_this_workers_live_claims(db):
    mine = _job(db, state="claimed", claimed_by="w1", claimed_at=1.0)
    theirs = _job(db, state="claimed", claimed_by="w2", claimed_at=1.0)
    done = _job(db, state="done", claimed_by="w1", claimed_at=1.0)

    assert jobs.renew_claims(db, "w1", ts=500.0) == 1

    assert _claimed_at(db, mine) == 500.0
    assert _claimed_at(db, theirs) == 1.0, "another worker's claim is not this worker's to renew"
    assert _claimed_at(db, done) == 1.0, "a finished job is not claimed at all"


def test_a_lease_renewal_refreshes_the_claim_and_beats_only_while_busy(db, store):
    """An idle loop is beaten by the loop itself; the keeper's beat is for the job in hand."""
    worker = Worker(db=db, store=store, name="host:1:2:agent:1", purpose="agent")
    jid = _job(db, state="claimed", claimed_by="host:1:2:agent:1", claimed_at=1.0)

    worker._renew_lease()

    assert _claimed_at(db, jid) > 1.0
    assert db.setting(worker.beat_key) is None

    worker._busy = {"job": jid, "type": "translate", "started_at": repo.now()}
    worker._renew_lease()

    beat = db.setting(worker.beat_key)
    assert beat and beat["purpose"] == "agent" and beat["worker"] == "host:1:2:agent:1"
    assert beat["job"] == jid and beat["busy_s"] >= 0, "a beat during a job says which job and how long"


def test_the_busy_beat_carries_the_job(db, store):
    worker = Worker(db=db, store=store, name="host:9:9:scrape:2", purpose="scrape", slot=2)
    worker._busy = {"job": 7, "type": "scrape", "started_at": repo.now() - 30.0}

    worker.heartbeat()

    beat = db.setting(worker.beat_key)
    assert beat["job"] == 7 and 29 <= beat["busy_s"] <= 31, beat


def test_two_processes_on_one_slot_are_two_beats(db, store):
    """Keyed by slot alone, a second process on the same slot would write over the first's beat:
    a dead process stops being reported the moment a sibling beats under its name. The process is
    part of the key."""
    a = Worker(db=db, store=store, name="host:1:1:scrape:1", purpose="scrape", owner="host:1")
    b = Worker(db=db, store=store, name="host:2:2:scrape:1", purpose="scrape", owner="host:2")
    a.heartbeat()
    b.heartbeat()

    beats = heartbeats(db)
    assert set(beats) == {"host:1:scrape:1", "host:2:scrape:1"}, beats
    assert beats["host:2:scrape:1"]["worker"] == "host:2:2:scrape:1"


def test_a_clean_stop_takes_its_beat_with_it(db, store):
    """A restart is not a death: the leaving process removes its own beat, so the doctor does not
    spend two minutes reporting a process that left on purpose."""
    Worker(db=db, store=store, name="host:1:1:scrape:1", purpose="scrape", owner="host:1").run(once=True)
    assert heartbeats(db) == {}


def test_a_loop_sweeps_on_its_first_pass(db, store):
    """The first pass sweeps rather than waiting out the interval, so a restart tidies too."""
    db.write("insert into events(type, message, created_at) values('sweep', 'old', ?)", (repo.now() - 90 * 86400,))

    Worker(db=db, store=store, name="host:1:1:agent:1", purpose="agent").run(once=True)

    # Age is the bound that can only be the sweep's doing: whatever else the pass writes is a minute
    # old, so the one row that went is the one that was ninety days old when the loop woke.
    kept = {r["message"] for r in db.conn.execute("select message from events where type = 'sweep'")}
    assert "old" not in kept, kept


def test_beats_of_slots_that_stopped_being_run_are_pruned(db, store):
    db.set_setting(HEARTBEAT_PREFIX + "scrape:2", {"at": repo.now() - PRUNE_AFTER_S - 10, "purpose": "scrape"})
    db.set_setting(HEARTBEAT_PREFIX + "scrape:1", {"at": repo.now(), "purpose": "scrape"})

    assert prune_heartbeats(db) == 1

    beats = heartbeats(db)
    assert set(beats) == {"scrape:1"}, "a live loop's beat is never pruned"


def test_a_dead_loop_is_still_reported_after_it_goes_stale(db, store):
    """Pruning must wait well past the stale bound. At the same age the dead loop is deleted at the
    moment it would have been reported, so the doctor's verdict clears itself and nobody is told."""
    assert PRUNE_AFTER_S > HEARTBEAT_KEEP_S * 4
    db.set_setting(HEARTBEAT_PREFIX + "scrape:2", {"at": repo.now() - HEARTBEAT_KEEP_S - 10, "purpose": "scrape"})

    assert prune_heartbeats(db) == 0, "stale is not gone: the doctor still has something to say"
    assert "scrape:2" in heartbeats(db)


def test_a_split_box_is_expected_to_have_only_the_halves_it_runs(db, store):
    """The doctor and the panel read the expectation from what the worker processes registered, not
    from the environment: a box split into `--purpose` processes must not be reported as missing
    the half it deliberately does not run."""
    record_plan(db, "host:1:1", {"scrape": 2})
    record_plan(db, "host:1:2", {"agent": 3})
    assert expected_loops(db) == {"scrape": 2, "agent": 3}

    record_plan(db, "host:3:3", {"scrape": 1})
    assert expected_loops(db) == {"scrape": 3, "agent": 3}, "two processes on one purpose run three loops between them"
    drop_plan(db, "host:3:3")

    drop_plan(db, "host:1:1")
    assert expected_loops(db) == {"agent": 3}, "a stopped half is no longer expected"
    assert expected_loops(db, fallback={"scrape": 2, "agent": 2}) == {"agent": 3}, "registrations win over the environment"

    drop_plan(db, "host:1:2")
    assert expected_loops(db, fallback={"scrape": 2, "agent": 2}) == {
        "scrape": 2,
        "agent": 2,
    }, "nothing registered: the environment stands in"


def test_expected_beats_name_the_process_that_registered_them(db, store):
    record_plan(db, "host:1:1", {"scrape": 2})
    assert expected_beats(db) == {"host:1:1:scrape:1", "host:1:1:scrape:2"}
    assert expected_beats(db, {"agent": 1}) == {"host:1:1:scrape:1", "host:1:1:scrape:2"}, "registrations win over the environment"
    drop_plan(db, "host:1:1")
    assert expected_beats(db, {"agent": 1}) == {"agent:1"}, "nothing registered: the environment stands in, nameless"


def test_a_stale_plan_is_pruned_like_a_stale_beat(db, store):
    db.set_setting(PLAN_PREFIX + "host:1:1", {"at": repo.now() - PRUNE_AFTER_S - 10, "loops": {"scrape": 2}})
    db.set_setting(PLAN_PREFIX + "host:1:2", {"at": repo.now(), "loops": {"agent": 1}})

    assert prune_heartbeats(db) == 1
    assert expected_loops(db) == {"agent": 1}


def test_a_garbled_plan_is_pruned_at_once(db, store):
    db.set_setting(PLAN_PREFIX + "host:1:1", "not a plan")
    db.set_setting(PLAN_PREFIX + "host:1:2", {"at": repo.now(), "loops": {"scrape": "many"}})

    assert prune_heartbeats(db) == 1, "the string goes at once; the bad `loops` is merely ignored"
    assert expected_loops(db) == {}


def test_a_loop_asked_to_stop_claims_no_more_work(db, store):
    """`ask_to_stop` has to hold for the rest of the tick, or a shutdown that arrives mid-tick still
    starts up to `max_jobs` more jobs — one of which can outlast the container's stop window."""
    for _ in range(6):
        _job(db, state="ready")
    seen: list[int] = []

    class StopAfterOne(Worker):
        def served_for(self, prov, *, force: bool = False):
            return (prov.model,) if prov.model else ()

        def handle(self, job):
            seen.append(job.id)
            self.ask_to_stop()
            return {"ok": True, "status": "x", "closed": True}

    StopAfterOne(db=db, store=store, name="host:1:2:agent:1", purpose="agent").tick(max_jobs=8)

    assert len(seen) == 1, f"the loop kept claiming after being told to stop: {len(seen)} jobs"


def test_a_beating_loop_prunes_now_and_then_every_so_often(db, store):
    worker = Worker(db=db, store=store, name="w-prunes", purpose="agent")
    db.set_setting(HEARTBEAT_PREFIX + "agent:9", {"at": 1.0, "purpose": "agent"})

    worker.heartbeat()
    assert db.setting(HEARTBEAT_PREFIX + "agent:9") is None

    worker._beats = 2
    db.set_setting(HEARTBEAT_PREFIX + "agent:8", {"at": 1.0, "purpose": "agent"})
    worker.heartbeat()
    assert db.setting(HEARTBEAT_PREFIX + "agent:8") is not None, "every beat sweeping is writes for nothing"


def test_the_keeper_thread_renews_while_the_loop_runs(db, store):
    worker = Worker(db=db, store=store, name="w-keeper", purpose="scrape")
    jid = _job(db, state="claimed", claimed_by="w-keeper", claimed_at=1.0)
    stop = threading.Event()
    thread = threading.Thread(target=worker._keep_claims, args=(4.0, stop), daemon=True)
    thread.start()
    try:
        end = time.monotonic() + 5.0
        while time.monotonic() < end and _claimed_at(db, jid) <= 1.0:
            time.sleep(0.1)
    finally:
        stop.set()
        thread.join(timeout=5.0)
    assert _claimed_at(db, jid) > 1.0, "the keeper never renewed the claim"


def test_two_loops_of_one_purpose_keep_their_own_heartbeat(db, store):
    """Keyed by purpose alone, a dead loop would hide behind its sibling's beat."""
    a = Worker(db=db, store=store, name="host:1:2:scrape:1", purpose="scrape", slot=1)
    b = Worker(db=db, store=store, name="host:1:2:scrape:2", purpose="scrape", slot=2)

    a.heartbeat()
    b.heartbeat()

    beats = heartbeats(db)
    assert set(beats) == {n.removeprefix(HEARTBEAT_PREFIX) for n in (a.beat_key, b.beat_key)}
    assert all(v["purpose"] == "scrape" for v in beats.values())


def _dead_pid() -> int:
    """A pid that is gone for good: a child, spawned and reaped."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def test_a_restarted_loop_takes_back_only_claims_whose_owner_is_gone(db, store):
    """The slot is the key, but a sibling process on the same slot is not gone: only the dead
    predecessor's claims come back, so two worker processes on one host never hand each
    other's in-flight job back and fetch the same site beside each other."""
    host = socket.gethostname()
    gone = _dead_pid()
    old = Worker(db=db, store=store, name=f"{host}:{gone}:9:scrape:1", purpose="scrape")
    mine = _job(db, state="claimed", claimed_by=f"{host}:{gone}:9:scrape:1", claimed_at=1.0)
    sibling = _job(db, state="claimed", claimed_by=f"{host}:{os.getpid()}:scrape:1", claimed_at=1.0)
    other_purpose = _job(db, state="claimed", claimed_by=f"{host}:{gone}:9:agent:1", claimed_at=1.0)
    other_slot = _job(db, state="claimed", claimed_by=f"{host}:{gone}:9:scrape:2", claimed_at=1.0)
    other_host = _job(db, state="claimed", claimed_by=f"somebody-else:{gone}:9:scrape:1", claimed_at=1.0)

    assert jobs.release_slot_claims(db, old.claim_pattern, alive=owner_alive) == 1

    for jid in (mine, sibling, other_purpose, other_slot, other_host):
        row = db.conn.execute("select state, claimed_by from jobs where id = ?", (jid,)).fetchone()
        assert row["state"] == ("ready" if jid == mine else "claimed"), (jid, row["state"])
        assert (row["claimed_by"] is None) == (jid == mine), (jid, row["claimed_by"])


def test_owner_alive_doubts_keep_the_claim():
    """Only a provably dead pid releases a claim; anything else waits for the stale sweep."""
    gone = _dead_pid()
    assert owner_alive(f"host:{gone}:9:scrape:1") is False
    assert owner_alive(f"host:{os.getpid()}:scrape:1") is True, "this process is here"
    assert owner_alive("host:not-a-pid:scrape:1") is True, "unparseable is not proof of death"
    assert owner_alive("host:with:colons:1:scrape:1") is True, "a name that does not have the shape is doubted, not guessed"
    assert owner_alive("") is True


def test_a_recycled_pid_is_not_the_claimer():
    """The start time in the claim name is what tells a reused pid from the process that claimed."""
    started = _started(os.getpid())
    assert owner_alive(f"host:{os.getpid()}:{started}:scrape:1") is True, "the name's own start time is this process"
    if started:
        assert owner_alive(f"host:{os.getpid()}:1:scrape:1") is False, "a live pid under another start time is gone"


def test_sites_lets_one_loop_fetch_a_site_at_a_time():
    sites = Sites()
    assert sites.take("a.example") is True
    assert sites.take("a.example") is False, "the second loop puts the job back, it does not fetch beside it"
    assert sites.take("b.example") is True, "different sites are the case that gains"
    sites.release("a.example")
    assert sites.take("a.example") is True
    sites.release("b.example")
    sites.release("never-held.example")  # giving back what was never held is not an error
    assert sites.take("") is False, "a job with no host is not a site gate"


# --- the poll schedule -------------------------------------------------------


def _polled_ago(db, novel_id: int, seconds: float) -> None:
    db.conn.execute("update novels set last_poll = ? where id = ?", (repo.now() - seconds, novel_id))


def test_a_novel_is_polled_weekly_give_or_take_a_couple_of_days(db):
    """Weekly, not daily. The chapters a serial published between two polls come in one visit either
    way, so the only thing weekly saves is the probe that asks — and it saves that a seventh as
    often. The days either side are what keeps a library's novels from all coming due together."""
    week, jitter = jobs.POLL_INTERVAL_S, jobs.POLL_JITTER_S
    assert (week, jitter) == (7 * 24 * 3600, 2 * 24 * 3600)

    now = repo.now()
    ids = [repo.create_novel(db, f"https://shape-b.example/read/{42000 + i}/", state="up-to-date") for i in range(12)]
    for i in ids:
        db.conn.execute("update novels set last_poll = ? where id = ?", (now, i))

    assert jobs.poll_due(db, ts=now + week - jitter - 1) == [], "nothing is due before the shortest week"
    late = {r["id"] for r in jobs.poll_due(db, ts=now + week + jitter + 1)}
    assert late == set(ids), "and all of it by the longest"

    when = sorted(jobs.poll_at(repo.get_novel(db, i)) for i in ids)
    assert len(set(when)) == len(ids), f"every novel came due at the same instant: {when}"
    assert when[0] < now + week < when[-1], f"the spread is not around a week: {when}"


def _window_that_blocks_now() -> dict:
    """A [start, end) the current clock sits outside of, whatever hour the suite runs at."""
    minutes = time.localtime().tm_hour * 60 + time.localtime().tm_min
    fmt = lambda m: f"{(m % 1440) // 60:02d}:{(m % 1440) % 60:02d}"  # noqa: E731
    return {"start": fmt(minutes + 60), "end": fmt(minutes + 120)}


def test_the_providers_run_window_stops_translation_and_not_scraping(db, store, novel, chapter):
    """It is a bound on the model — when the router will serve. A novel site has no opinion about
    it, and holding the fetch to the router's schedule leaves the scraper idle outside the
    router's hours and hammering inside them, which is the opposite of what either one wants."""
    _, chapter_id = chapter
    window = _window_that_blocks_now()
    db.set_setting("provider", {"base_url": "https://llm.example/v1", "model": "m", "run_window": window})
    jobs.enqueue(db, "scrape", novel_id=novel, chapter_id=chapter_id)

    scrape = Worker(db=db, store=store, name="host:1:1:scrape:1", purpose="scrape")
    agent = Worker(db=db, store=store, name="host:1:1:agent:1", purpose="agent")
    assert scrape.window_hold_for("translator") is None, "the router's hours are not the scraper's"
    assert agent.window_hold_for("translator"), "translation waits for the router"
    assert jobs.claim(db, "w", agent.types, window=window) is None, "translation waits for the router"
    assert jobs.counts(db)["ready"] == 1, "and the job is waiting, not lost"
    assert scrape.tick(), "a scrape loop fetches through the router's quiet hours"


def test_a_held_state_holds_the_novels_chapter_work_not_just_its_polls(db, store, novel, chapter):
    """`paused`/`blocked` are a person's stop: a stop the agent loops slip past gives a paused
    book nowhere to stop — it keeps translating under the old policy, and there is no quiet
    window to drain and retranslate in. The job waits, and resuming releases it."""
    _, chapter_id = chapter
    agent = Worker(db=db, store=store, name="host:1:1:agent:1", purpose="agent")
    jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id, payload={"revision": 1})
    claimed = jobs.claim(db, "w", agent.types)
    assert claimed is not None, "a queued novel's work is claimable"
    db.write("update jobs set state = 'ready', claimed_by = null, claimed_at = null, not_before = null where id = ?", (claimed.id,))
    for state in jobs.POLL_HELD_STATES:
        db.write("update novels set state = ? where id = ?", (state, novel))
        assert jobs.claim(db, "w", agent.types) is None, f"{state} holds the chapter work"
        assert jobs.counts(db)["ready"] == 1, "the job is waiting, not lost"
    db.write("update novels set state = 'scraping' where id = ?", (novel,))
    assert jobs.claim(db, "w", agent.types) is not None, "resuming releases the work"


def test_a_full_box_leaves_guest_jobs_ready_but_still_claims_metadata(db, store, novel, chapter):
    """Claiming a guest job the dispatch gate will refuse only burns an attempt on it and
    assembles a job spec to throw away. A full box leaves guest work ready; `metadata`,
    which runs in the worker process, still claims."""
    _, chapter_id = chapter
    db.set_setting("provider", {"agent_concurrency": 1, "agent_timeout_s": 3600})
    jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id, payload={"revision": 1})
    jobs.enqueue(db, "metadata", novel_id=novel)
    repo.record_agent_dispatch(
        db,
        job_id="run-1",
        role="translator",
        novel_id=novel,
        chapter_id=chapter_id,
        revision_id=1,
        library_digest="",
        job_path="agent_jobs/x.md",
    )
    agent = Worker(db=db, store=store, name="host:1:1:agent:1", purpose="agent")
    claimed = jobs.claim(db, "w", agent.types)
    assert claimed is not None and claimed.type == "metadata", claimed
    assert jobs.claim(db, "w", agent.types) is None, "no guest work is claimed while the box is full"
    row = db.conn.execute("select attempts from jobs where type = 'translate'").fetchone()
    assert row["attempts"] == 0, "a refused claim must not count as a try"


def test_agent_loop_count_is_the_boxs_concurrency(db):
    """One agent loop per run the box may hold; a provider that does not say falls back to 2."""
    assert jobs.agent_loop_count(db) == 2, "the seeded default"
    db.set_setting("provider", {"agent_concurrency": 4})
    assert jobs.agent_loop_count(db) == 4
    db.set_setting("provider", {"agent_concurrency": "many"})
    assert jobs.agent_loop_count(db) == 2, "an unusable value is the default, not a crash"
    db.set_setting("provider", {})
    assert jobs.agent_loop_count(db) == 2


def test_agent_loop_count_survives_an_unreadable_setting(db, monkeypatch):
    """A database that will not answer is the default, not a crash at worker start."""
    import sqlite3

    def boom(key):
        raise sqlite3.Error("boom")

    monkeypatch.setattr(db, "setting", boom)
    assert jobs.agent_loop_count(db) == 2


def test_box_full_falls_back_to_the_default_cap_on_unusable_values(db, novel, chapter):
    """An unusable `agent_concurrency` is the default cap, as the dispatch gate reads it —
    not 'never full' — so two dispatched runs fill the box."""
    _, chapter_id = chapter
    db.set_setting("provider", {"agent_concurrency": "many", "agent_timeout_s": 3600})
    for run in ("run-a", "run-b"):
        repo.record_agent_dispatch(
            db,
            job_id=run,
            role="translator",
            novel_id=novel,
            chapter_id=chapter_id,
            revision_id=1,
            library_digest="",
            job_path="agent_jobs/x.md",
        )
    assert jobs._box_full(db, ts=time.time()) is True
    db.conn.execute("delete from agent_runs where job_id = 'run-b'")
    assert jobs._box_full(db, ts=time.time()) is False


def test_a_held_state_holds_scrape_and_metadata_but_not_adapter_work(db, store, novel, chapter):
    """A scrape job is novel-scoped, not chapter-scoped: without it in the gate, a paused
    book's scrape loop resets the state to `scraping` and dispatches to the guest. Adapter
    jobs stay claimable — `drafting` is the adapter pipeline's working state."""
    _, chapter_id = chapter
    jobs.enqueue(db, "scrape", novel_id=novel, payload={"url": "https://shape-a.example/", "mode": "bulk"})
    jobs.enqueue(db, "metadata", novel_id=novel)
    jobs.enqueue(db, "adapter_draft", novel_id=novel, payload={"url": "https://shape-a.example/"})
    db.write("update novels set state = 'paused' where id = ?", (novel,))
    for types in (("scrape",), ("metadata",)):
        assert jobs.claim(db, "w", types) is None, f"{types[0]} is held with the book"
    adapter_job = jobs.claim(db, "w", ("adapter_draft",))
    assert adapter_job is not None, "the adapter pipeline is not the book's work"
    db.write("update jobs set state = 'ready', claimed_by = null, claimed_at = null where id = ?", (adapter_job.id,))
    db.write("update novels set state = 'drafting' where id = ?", (novel,))
    assert jobs.claim(db, "w", ("scrape",)) is None, "drafting holds the scrape too"
    assert jobs.claim(db, "w", ("adapter_draft",)) is not None, "drafting is when adapter work runs"
    db.write("update novels set state = 'scraping' where id = ?", (novel,))
    assert jobs.claim(db, "w", ("scrape",)) is not None, "resuming releases the scrape"


def test_a_held_state_waits_in_handle_agent_too(db, store, novel, chapter):
    """The `claim` gate is not enough: a job claimed just before the hold landed must not
    dispatch a new run. `handle_agent` waits, like `handle_metadata` and `handle_scrape`."""
    _, chapter_id = chapter
    agent = Worker(db=db, store=store, name="host:1:1:agent:1", purpose="agent")
    jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id, payload={"revision": 1})
    claimed = jobs.claim(db, "w", agent.types)
    assert claimed is not None
    for state in jobs.POLL_HELD_STATES:
        db.write("update novels set state = ? where id = ?", (state, novel))
        out = agent.handle_agent(claimed)
        assert out.get("ok") is False and out.get("wait_s"), (state, out)
        assert out.get("reason") == f"novel is {state}", (state, out)
        assert any(
            f"agent skipped ({state})" in str(r["message"]) for r in db.conn.execute("select message from events where type = 'agent'")
        )
    db.write("update novels set state = 'scraping' where id = ?", (novel,))
    out = agent.handle_agent(claimed)
    assert out.get("reason") == "no scraper VM configured", "past the hold, the guard lets the handler run"


def test_a_held_state_waits_in_handle_scrape_even_with_a_stale_novel(db, store, novel, chapter):
    """`handle` hands `handle_scrape` the novel it fetched at claim time; a pause landing
    after that fetch must still hold the scrape, so the handler re-reads the row instead
    of trusting the snapshot and resetting the state to `scraping`."""
    _, chapter_id = chapter
    scrape = Worker(db=db, store=store, vm=object(), name="host:1:1:scrape:1", purpose="scrape")
    jobs.enqueue(db, "scrape", novel_id=novel, payload={"url": "https://shape-a.example/", "mode": "bulk"})
    claimed = jobs.claim(db, "w", ("scrape",))
    assert claimed is not None
    stale = repo.get_novel(db, novel)
    assert str(stale["state"]) not in jobs.SCRAPE_HELD_STATES
    db.write("update novels set state = 'paused' where id = ?", (novel,))
    out = scrape.handle_scrape(claimed, novel=stale)
    assert out.get("ok") is False and out.get("wait_s"), out
    assert out.get("reason") == "novel is paused", out
    assert repo.get_novel(db, novel)["state"] == "paused", "the hold is not reset to scraping"
    assert any("scrape skipped (paused)" in str(r["message"]) for r in db.conn.execute("select message from events where type = 'scrape'"))


def test_run_window_survives_a_database_error(db, store, monkeypatch):
    import sqlite3

    def locked(key):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db, "setting", locked)
    agent = Worker(db=db, store=store, name="host:1:1:agent:1", purpose="agent")
    assert agent.window_hold_for("translator") is None, "a database error must not crash the loop before the handler can wait"


def test_a_malformed_run_window_defers_instead_of_crashing(db, store, novel, chapter):
    for bad in ({"start": "bogus", "end": "22:00"}, {"start": "25:00", "end": "22:00"}, {"start": "09:00"}, "09:00-22:00"):
        db.set_setting("provider", {"base_url": "https://llm.example/v1", "model": "m", "run_window": bad})
        agent = Worker(db=db, store=store, name="host:1:1:agent:1", purpose="agent")
        assert agent.window_hold_for("translator"), bad
        assert jobs.window_blocks(bad, repo.now()) is True, bad
    assert jobs.window_blocks({"start": "bogus", "end": "22:00"}, repo.now()) is True, "malformed bounds block, they do not raise"
    assert jobs.window_blocks("not a window", repo.now()) is True


def test_an_empty_run_window_is_no_window(db, store):
    for empty in ({}, {"start": None, "end": None}, {"start": "", "end": ""}):
        db.set_setting("provider", {"base_url": "https://llm.example/v1", "model": "m", "run_window": empty})
        agent = Worker(db=db, store=store, name="host:1:1:agent:1", purpose="agent")
        assert agent.window_hold_for("translator") is None, empty
        assert jobs.window_blocks(empty, repo.now()) is False, empty


def _dark_worker(db, store, *, purpose: str) -> tuple[Worker, QuietWindow, tuple[float, float]]:
    """A worker whose quiet window is the shipped one — the suite pins it off by default — plus the
    draw it is about to be placed inside."""
    worker = Worker(db=db, store=store, name=f"host:1:2:{purpose}:1", purpose=purpose)
    quiet = QuietWindow()
    db.set_setting("quiet_window", asdict(quiet))
    today = dt.datetime.now(ZoneInfo(quiet.tz)).date()
    return worker, quiet, quiet.draw("shape-b.example", today)


def test_a_site_in_its_dark_period_is_sent_back_with_a_reason_it_can_read(db, store, monkeypatch):
    """Eight hours of nothing with no reason on it is indistinguishable from a scraper that has
    stopped, so the wait says which site and until when."""
    worker, quiet, (opened, closes) = _dark_worker(db, store, purpose="scrape")
    host = "shape-b.example"
    dark = (opened + closes) / 2
    monkeypatch.setattr(repo, "now", lambda: dark)

    for kind in ("scrape", "poll"):
        job = jobs.Job(id=1, type=kind, novel_id=None, chapter_id=None, payload={}, attempts=0)
        out = worker.pace(job, f"https://{host}/read/1.html")
        assert out and out["waiting"].startswith("quiet window"), (kind, out)
        assert quiet.label(closes) in out["waiting"], out["waiting"]
        assert 0 < out["wait_s"] <= closes - dark + 1.0
    assert db.conn.execute("select count(*) n from site_contacts").fetchone()["n"] == 0, "the slot is untouched"

    monkeypatch.setattr(repo, "now", lambda: closes + 1)
    assert worker.pace(job, f"https://{host}/read/1.html") is None, "and the same job runs once the window closes"


def test_the_dark_period_covers_a_walk_that_only_renders_pages(db, store, monkeypatch):
    """An evidence walk asks the site for pages, so the same window bounds it — and it claims no
    pace slot, so the scrape loop is not serialised behind it for the length of the walk."""
    worker, _quiet, (opened, closes) = _dark_worker(db, store, purpose="agent")
    host = "shape-b.example"
    quiet = worker.quiet_window
    monkeypatch.setattr(repo, "now", lambda: (opened + closes) / 2)

    dark = worker.quiet_wait(f"https://{host}/read/1.html", quiet)
    assert dark and dark["waiting"].startswith("quiet window"), dark
    assert db.conn.execute("select count(*) n from site_contacts").fetchone()["n"] == 0, "no pace slot claimed"
    monkeypatch.setattr(repo, "now", lambda: closes + 3600)
    assert worker.quiet_wait(f"https://{host}/read/1.html", quiet) is None


def test_a_novel_with_a_poll_already_queued_is_not_due_again(db, novel):
    """Otherwise a loop that claims a poll and then takes its time leaves a second one behind for
    another loop to pick up, and the site is probed twice for one week's worth of chapters."""
    _polled_ago(db, novel, jobs.POLL_INTERVAL_S + jobs.POLL_JITTER_S + 1)
    assert [r["id"] for r in jobs.poll_due(db)] == [novel]

    jobs.enqueue(db, "poll", novel_id=novel)
    assert jobs.poll_due(db) == [], "a poll in the queue is the answer to this one"

    db.write("delete from jobs where type = 'poll'")
    assert [r["id"] for r in jobs.poll_due(db)] == [novel], "and once it is gone it is due again"


def test_a_novel_still_being_given_an_adapter_is_not_polled(db, novel):
    """Held states are not due: `drafting` has no adapter to probe with yet, and `last_poll` is
    null, so without this gate the scrape loop re-queued a doomed poll on every pass until the
    agent loop finished. `probing` is not held: it passes to the adapter gate, which skips it
    only if its named adapter is not yet in service."""
    for state in jobs.POLL_HELD_STATES:
        db.write("update novels set state = ?, last_poll = null where id = ?", (state, novel))
        assert jobs.poll_due(db) == [], state
    db.write("update novels set state = 'probing', last_poll = null where id = ?", (novel,))
    assert [r["id"] for r in jobs.poll_due(db)] == [novel]


def test_a_novel_whose_named_adapter_is_not_in_service_is_not_polled(db, novel):
    """The adapter clause is the enqueue half of the handler's skip: a named adapter with no row
    yet, or one taken out of service, must not be queued, or the skip re-queues on every pass."""
    db.write("update novels set state = 'up-to-date', last_poll = null, adapter_id = 'shape_a' where id = ?", (novel,))
    assert jobs.poll_due(db) == [], "no adapter row yet"
    repo.record_adapter(db, "shape_a", "1.0.0", state="quarantined")
    assert jobs.poll_due(db) == [], "quarantined"
    repo.record_adapter(db, "shape_a", "1.0.0")
    assert [r["id"] for r in jobs.poll_due(db)] == [novel], "active again"
    # The guest reports `site@version`; a row stored in that form still names the same site.
    db.write("update novels set adapter_id = 'shape_a@1.0.0' where id = ?", (novel,))
    assert [r["id"] for r in jobs.poll_due(db)] == [novel], "version-qualified adapter_id"
    repo.record_adapter(db, "shape_a", "1.0.0", state="quarantined")
    assert jobs.poll_due(db) == [], "version-qualified, quarantined"
    db.write("update novels set adapter_id = null where id = ?", (novel,))
    assert [r["id"] for r in jobs.poll_due(db)] == [novel], "no adapter_id: the guest matches by host"


def test_a_poll_queued_before_the_adapter_exists_is_skipped_not_probed(db, store, novel):
    """Every held state and every unusable adapter is finished, not probed, and said so — a poll
    queued before the state changed must not reach the guest or stamp `last_poll`."""
    worker = Worker(db=db, store=store, name="host:1:1:scrape:1", purpose="scrape")
    cases = [
        ("drafting", None, "skipped (drafting)"),
        ("failed", None, "skipped (failed)"),
        ("paused", None, "skipped (paused)"),
        ("blocked", None, "skipped (blocked)"),
        ("queued", "missing", "skipped (no adapter shape_a)"),
        ("queued", "quarantined", "skipped (adapter quarantined)"),
    ]
    for state, adapter, said in cases:
        db.write("delete from jobs")
        db.write("delete from events")
        db.write("delete from adapters where site_id = 'shape_a'")
        adapter_id = "shape_a" if adapter else None
        db.write(
            "update novels set state = ?, last_poll = null, adapter_id = ? where id = ?",
            (state, adapter_id, novel),
        )
        if adapter == "quarantined":
            repo.record_adapter(db, "shape_a", "1.0.0", state="quarantined")
        jobs.enqueue(db, "poll", novel_id=novel)
        out = worker.tick(max_jobs=1)
        assert out and said in out[0][1], (state, adapter, out)
        assert repo.get_novel(db, novel)["last_poll"] is None, (state, adapter)
        assert jobs.counts(db).get("done") == 1 and "ready" not in jobs.counts(db), (state, adapter)
        assert any("poll skipped" in str(e["message"]) for e in db.recent_events(20, novel_id=novel)), (state, adapter)


def test_a_poll_uses_the_payload_adapter_and_tolerates_version_suffixes(db, store, novel):
    """The adapter gate and the readiness gate read the same adapter: a payload adapter out of
    service finishes the poll instead of waiting, and a `site@version` novel adapter names the
    plain site's row."""
    worker = Worker(db=db, store=store, name="host:1:1:scrape:1", purpose="scrape")
    repo.record_adapter(db, "shape_a", "1.0.0")
    db.write(
        "update novels set state = 'queued', last_poll = null, adapter_id = 'shape_a@1.0.0' where id = ?",
        (novel,),
    )
    jobs.enqueue(db, "poll", novel_id=novel)
    out = worker.tick(max_jobs=1)
    assert out and "no scraper VM" in out[0][1], (out, "version-qualified adapter_id is in service")

    db.write("delete from jobs")
    repo.record_adapter(db, "shape_b", "1.0.0", state="quarantined")
    jobs.enqueue(db, "poll", novel_id=novel, payload={"adapter": "shape_b"})
    out = worker.tick(max_jobs=1)
    assert out and "skipped (adapter quarantined)" in out[0][1], (out, "payload adapter, not the novel's")
    assert jobs.counts(db).get("done") == 1 and "ready" not in jobs.counts(db)


def test_a_probing_novel_is_not_held_from_polling(db, store, novel):
    """`probing` is not a held state: the adapter gate alone decides. With no named adapter the
    poll waits for a VM; with a named adapter not yet in service it is finished as skipped."""
    worker = Worker(db=db, store=store, name="host:1:1:scrape:1", purpose="scrape")
    db.write("update novels set state = 'probing', last_poll = null, adapter_id = null where id = ?", (novel,))
    jobs.enqueue(db, "poll", novel_id=novel)
    out = worker.tick(max_jobs=1)
    assert out and "no scraper VM" in out[0][1], out
    assert jobs.counts(db).get("ready") == 1, "waiting for a VM, not finished"

    db.write("delete from jobs")
    db.write("update novels set adapter_id = 'shape_a' where id = ?", (novel,))
    jobs.enqueue(db, "poll", novel_id=novel)
    out = worker.tick(max_jobs=1)
    assert out and "skipped (no adapter shape_a)" in out[0][1], out
    assert jobs.counts(db).get("done") == 1, "adapter gate, not held state"


def test_a_scrape_loop_queues_the_polls_that_are_due_and_an_agent_loop_does_not(db, store, novel):
    """Nothing else creates a poll, and an agent loop has nowhere to run one."""
    _polled_ago(db, novel, jobs.POLL_INTERVAL_S + jobs.POLL_JITTER_S + 1)

    Worker(db=db, store=store, name="host:1:1:agent:1", purpose="agent").run(once=True)
    assert [r["type"] for r in db.conn.execute("select type from jobs")] == [], "an agent loop queued a poll"

    Worker(db=db, store=store, name="host:1:1:scrape:1", purpose="scrape").run(once=True)
    assert [r["type"] for r in db.conn.execute("select type from jobs")] == ["poll"]


# --- transient scrape failures: wait, bounded, then park (never terminal `failed`) ---


class _DispatchVM:
    """A guest that either raises on dispatch or answers `submitted: False`."""

    def __init__(self, *, status=None, out=None):
        self.status = status
        self.out = out

    def healthz(self):
        return {}

    def dispatch_scrape(self, **kwargs):
        if self.out is not None:
            return self.out
        from app.vm_client import VMError

        raise VMError("submit failed: ConnectTimeout: timed out", status=self.status)


def _scrape_job(novel_id, attempts=1):
    return jobs.Job(1, "scrape", novel_id, None, {"url": "https://shape-a.example/read/27965/", "mode": "chapters"}, attempts)


def test_a_502_dispatch_waits_instead_of_failing(db, store, novel):
    """The guest's post home failing (submit going down) is not the site refusing: re-claim it."""
    worker = Worker(db=db, store=store, vm=_DispatchVM(status=502), purpose="scrape")
    out = worker.dispatch(_scrape_job(novel))
    assert not out["ok"] and out.get("wait_s") == RETRY_S and not out.get("park"), out


def test_a_transport_dispatch_waits(db, store, novel):
    worker = Worker(db=db, store=store, vm=_DispatchVM(), purpose="scrape")
    out = worker.dispatch(_scrape_job(novel))
    assert not out["ok"] and out.get("wait_s") == RETRY_S and not out.get("park"), out


def test_a_422_dispatch_parks(db, store, novel):
    worker = Worker(db=db, store=store, vm=_DispatchVM(status=422), purpose="scrape")
    out = worker.dispatch(_scrape_job(novel))
    assert not out["ok"] and out.get("park") and not out.get("wait_s"), out


def test_a_transient_dispatch_parks_once_attempts_run_out(db, store, novel):
    worker = Worker(db=db, store=store, vm=_DispatchVM(status=502), purpose="scrape")
    out = worker.dispatch(_scrape_job(novel, attempts=jobs.SCRAPE_MAX_ATTEMPTS))
    assert not out["ok"] and out.get("park") and not out.get("wait_s"), out
    out = worker.dispatch(_scrape_job(novel, attempts=jobs.SCRAPE_MAX_ATTEMPTS - 1))
    assert not out["ok"] and out.get("wait_s") == RETRY_S and not out.get("park"), out


def test_a_submit_refused_without_a_status_parks(db, store, novel):
    """A `submitted: False` with no HTTP status is not a guest 5xx: do not re-claim it."""
    worker = Worker(db=db, store=store, vm=_DispatchVM(out={"submitted": False, "chapters": 0}), purpose="scrape")
    out = worker.dispatch(_scrape_job(novel))
    assert not out["ok"] and out.get("park") and not out.get("wait_s"), out


def test_a_submit_refused_waits_on_5xx_and_parks_on_422(db, store, novel):
    worker = Worker(db=db, store=store, vm=_DispatchVM(out={"submitted": False, "status": 500, "chapters": 0}), purpose="scrape")
    out = worker.dispatch(_scrape_job(novel))
    assert not out["ok"] and out.get("wait_s") == RETRY_S and not out.get("park"), out
    worker = Worker(db=db, store=store, vm=_DispatchVM(out={"submitted": False, "status": 422, "chapters": 0}), purpose="scrape")
    out = worker.dispatch(_scrape_job(novel))
    assert not out["ok"] and out.get("park") and not out.get("wait_s"), out


class _ProbeVM:
    def __init__(self, status):
        self.status = status

    def healthz(self):
        return {}

    def probe(self, url):
        from app.vm_client import VMError

        raise VMError("probe failed", status=self.status)


def test_a_transient_probe_waits_and_a_refusal_parks(db, store, novel):
    db.set_setting("site_request_gap_s", 0)
    worker = Worker(db=db, store=store, vm=_ProbeVM(502), purpose="scrape")
    out = worker.handle_poll(jobs.Job(1, "poll", novel, None, {}))
    assert not out["ok"] and out.get("wait_s") == RETRY_S and not out.get("park"), out
    worker = Worker(db=db, store=store, vm=_ProbeVM(422), purpose="scrape")
    out = worker.handle_poll(jobs.Job(1, "poll", novel, None, {}))
    assert not out["ok"] and out.get("park") and not out.get("wait_s"), out


def test_a_blocked_probe_blocks_the_novel_and_parks(db, store, novel):
    """409 from the guest is a site refusal now that plain fetch failures answer 502."""
    db.set_setting("site_request_gap_s", 0)
    worker = Worker(db=db, store=store, vm=_ProbeVM(409), purpose="scrape")
    out = worker.handle_poll(jobs.Job(1, "poll", novel, None, {}))
    assert not out["ok"] and out.get("park") and not out.get("wait_s"), out
    assert repo.get_novel(db, novel)["state"] == "blocked"


def _failed_job(db, type_, last_error, attempts=1, state="failed"):
    return db.insert(
        "insert into jobs(type, payload_json, state, attempts, last_error, created_at) values(?,?,?,?,?,?)",
        (type_, "{}", state, attempts, last_error, repo.now()),
    )


def test_requeue_failed_scrapes_only_requeues_dispatch_and_probe_failures(db):
    scrape = _failed_job(db, "scrape", "dispatch: VM /dispatch/scrape (502): submit failed")
    poll = _failed_job(db, "poll", "poll probe: VM unreachable")
    translate = _failed_job(db, "translate", "dispatch: router 503")
    tired = _failed_job(db, "scrape", "dispatch: VM 502", attempts=9)
    at_bound = _failed_job(db, "scrape", "dispatch: VM 502", attempts=jobs.SCRAPE_MAX_ATTEMPTS)
    below_bound = _failed_job(db, "poll", "poll probe: VM unreachable", attempts=jobs.SCRAPE_MAX_ATTEMPTS - 1)
    parked = _failed_job(db, "scrape", "dispatch: VM 409 blocked", state="parked")
    assert jobs.requeue_failed_scrapes(db) == 3
    states = {
        jid: db.conn.execute("select state from jobs where id = ?", (jid,)).fetchone()["state"]
        for jid in (scrape, poll, translate, tired, at_bound, below_bound, parked)
    }
    assert states == {
        scrape: "ready",
        poll: "ready",
        translate: "failed",
        tired: "failed",
        at_bound: "failed",
        below_bound: "ready",
        parked: "parked",
    }, states
    assert db.conn.execute("select last_error from jobs where id = ?", (scrape,)).fetchone()[0] is None


def test_a_scrape_loop_takes_back_failed_dispatches_on_startup(db, store, novel):
    jid = _failed_job(db, "scrape", "dispatch: VM /dispatch/scrape (502): submit failed")
    Worker(db=db, store=store, name="host:1:1:scrape:1", purpose="scrape").run(once=True)
    row = db.conn.execute("select state, not_before from jobs where id = ?", (jid,)).fetchone()
    assert row["state"] == "ready" and row["not_before"] is not None, "requeued, then waited: no VM in this test"

    jid = _failed_job(db, "scrape", "dispatch: VM /dispatch/scrape (502): submit failed")
    Worker(db=db, store=store, name="host:1:1:agent:1", purpose="agent").run(once=True)
    row = db.conn.execute("select state from jobs where id = ?", (jid,)).fetchone()
    assert row["state"] == "failed", "an agent loop does not touch the scrape queue"


# --- the model gate ---------------------------------------------------------


def _provider_on(db, router, monkeypatch, *, model: str = "radiance", base_url: str | None = None, roles: dict | None = None):
    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", "mock-llm-key")
    db.set_setting(
        "provider",
        {
            "base_url": router.base_url if base_url is None else base_url,
            "model": model,
            "retries": 0,
            "roles": roles or {},
        },
    )


def _job_row(db, jid: int) -> dict:
    return dict(db.conn.execute("select state, attempts, last_error from jobs where id = ?", (jid,)).fetchone())


def test_the_agent_loop_claims_nothing_while_the_router_serves_another_model(db, store, router, monkeypatch):
    """The operator changed what the router serves. Every dispatch would be a 404 with nothing wrong
    with any chapter, so the loop waits instead of spending an attempt on every queued one."""
    router.faults(models=["some-other-model"])
    _provider_on(db, router, monkeypatch)
    worker = Worker(db=db, store=store, name="host:1:1:agent:1", purpose="agent")
    jid = _job(db, state="ready")

    assert worker.tick() == []
    assert _job_row(db, jid) == {"state": "ready", "attempts": 0, "last_error": None}


def test_the_loop_claims_once_the_router_serves_the_model(db, store, router, monkeypatch):
    _provider_on(db, router, monkeypatch)
    worker = Worker(db=db, store=store, name="host:1:1:agent:1", purpose="agent")
    jid = _job(db, state="ready")

    assert worker.tick(), "the gate held a loop it had no reason to hold"
    assert _job_row(db, jid)["attempts"] == 1


def test_a_router_it_cannot_reach_holds_its_jobs_for_a_backoff(db, store, monkeypatch):
    """Dispatching into a router that will not answer only burns attempts and power on runs
    that will fail, so a failed probe holds its jobs for the failure TTL and re-probes after
    it, instead of cycling through the queue."""
    _provider_on(db, None, monkeypatch, base_url="http://127.0.0.1:1/v1")
    worker = Worker(db=db, store=store, name="host:1:1:agent:1", purpose="agent")
    jid = _job(db, state="ready")

    assert worker.served_for(worker.provider()) is None
    held = worker.model_hold_for("translator")
    assert held and "127.0.0.1:1" in held, held
    assert worker.tick() == []
    assert _job_row(db, jid) == {"state": "ready", "attempts": 0, "last_error": None}


def test_a_failed_probe_is_cached_for_the_failure_ttl(db, store, monkeypatch):
    """A failed probe is believed for SERVED_FAILURE_TTL_S: an idle loop must not re-probe
    every tick while the router is down."""
    from app.llm import LLModelError

    _provider_on(db, None, monkeypatch, base_url="http://127.0.0.1:1/v1")
    worker = Worker(db=db, store=store, name="host:1:1:agent:1", purpose="agent")
    probes = []

    def fail(self):
        probes.append(1)
        raise LLModelError("down", retryable=True)

    monkeypatch.setattr("app.worker.LLM.list_model_details", fail)
    assert worker.model_hold_for("translator")
    assert worker.model_hold_for("translator")
    assert len(probes) == 1, "the failed probe was re-asked inside its TTL"
    assert worker.served_for(worker.provider(), force=True) is None
    assert len(probes) == 2, "force re-asks"


def test_a_scrape_loop_is_never_held_by_the_model_gate(db, store, router, monkeypatch):
    """Fetching a site has nothing to do with which model is loaded."""
    router.faults(models=["some-other-model"])
    _provider_on(db, router, monkeypatch)
    worker = Worker(db=db, store=store, name="host:1:1:scrape:1", purpose="scrape")
    jid = _job(db, state="ready", type_="scrape")

    assert worker.tick()
    assert _job_row(db, jid)["attempts"] == 1


def test_the_gate_names_the_role_that_asked_for_a_model_that_is_not_there(db, store, router, monkeypatch):
    router.faults(models=["radiance"])
    _provider_on(db, router, monkeypatch, roles={"translator": "translator-model"})
    worker = Worker(db=db, store=store, name="host:1:1:agent:1", purpose="agent")

    held = worker.model_hold_for("translator")
    assert held and "translator=translator-model" in held, held
    assert "radiance" in held, held
    assert worker.model_hold_for("reviewer") is None, "reviewer uses the served default model"


def test_a_held_job_does_not_hold_the_jobs_behind_it(db, store, router, monkeypatch):
    """Holding is per job: a translate job whose model is missing is skipped, and the
    review job behind it (whose model is served) is claimed instead."""
    router.faults(models=["radiance"])
    _provider_on(db, router, monkeypatch, roles={"translator": "translator-model"})
    worker = Worker(db=db, store=store, name="host:1:1:agent:1", purpose="agent")
    translate = _job(db, state="ready", type_="translate")
    review = _job(db, state="ready", type_="review")

    assert worker.tick(max_jobs=1)
    assert _job_row(db, review)["attempts"] == 1
    assert _job_row(db, translate) == {"state": "ready", "attempts": 0, "last_error": None}


def test_a_role_with_its_own_base_url_is_asked_there(db, store, router, monkeypatch):
    """The gate probes the endpoint a role will actually call, not just the default router."""
    from test.mocks.llm_server import MockRouter

    with MockRouter() as other:
        _provider_on(
            db,
            router,
            monkeypatch,
            roles={"translator": {"model": "translator-model", "base_url": other.base_url}},
        )
        worker = Worker(db=db, store=store, name="host:1:1:agent:1", purpose="agent")
        other.faults(models=["translator-model"])
        assert worker.model_hold_for("translator") is None, "served at its own endpoint"
        assert worker.model_hold_for("reviewer") is None
        other.faults(models=["some-other-model"])
        assert worker.served_for(worker.provider().for_role("translator"), force=True) == ("some-other-model",)
        assert worker.model_hold_for("translator"), "missing at its own endpoint, though the default serves radiance"
        assert worker.model_hold_for("reviewer") is None


def test_an_unreachable_role_endpoint_holds_only_that_role(db, store, router, monkeypatch):
    _provider_on(
        db,
        router,
        monkeypatch,
        roles={"translator": {"model": "translator-model", "base_url": "http://127.0.0.1:1/v1"}},
    )
    worker = Worker(db=db, store=store, name="host:1:1:agent:1", purpose="agent")
    translate = _job(db, state="ready", type_="translate")
    review = _job(db, state="ready", type_="review")

    assert worker.tick(max_jobs=1)
    assert _job_row(db, review)["attempts"] == 1
    assert _job_row(db, translate)["attempts"] == 0


def test_the_gate_believes_a_verdict_for_the_ttl(db, store, router, monkeypatch):
    """An idle loop asks every tick. A `/models` read per tick is not what a cache is for."""
    _provider_on(db, router, monkeypatch)
    worker = Worker(db=db, store=store, name="host:1:1:agent:1", purpose="agent")
    assert worker.model_hold_for("translator") is None

    router.faults(models=["some-other-model"])
    assert worker.model_hold_for("translator") is None, "the verdict is believed for SERVED_TTL_S, not re-asked"

    assert worker.served_for(worker.provider(), force=True) == ("some-other-model",)
    assert "some-other-model" in (worker.model_hold_for("translator") or "")


def test_dispatch_provider_resolves_the_roles_own_provider(db, store, router, monkeypatch):
    """The guest must be pointed at the role's endpoint, not the default's."""
    from test.mocks.llm_server import MockRouter

    with MockRouter(model="fast-model") as other:
        monkeypatch.setenv("ARMARIUM_LLM_API_KEY", "mock-llm-key")
        db.set_setting(
            "provider",
            {
                "providers": {
                    "default": {"base_url": router.base_url, "model": "radiance", "retries": 0},
                    "fast": {"base_url": other.base_url, "model": "fast-model", "retries": 0},
                },
                "roles": {"fixer": {"provider": "fast", "max_output_tokens": 9000}},
                "agent_concurrency": 2,
                "agent_timeout_s": 3600,
                "agent_redispatch": 2,
            },
        )
        worker = Worker(db=db, store=store, name="host:1:1:agent:1", purpose="agent")
        out = worker.dispatch_provider("fixer")
        assert out == {
            "base_url": other.base_url,
            "model": "fast-model",
            "max_output_tokens": 9000,
            "agent_concurrency": 2,
            "agent_timeout_s": 3600,
            "agent_redispatch": 2,
        }, out
        assert worker.dispatch_provider("reviewer")["base_url"] == router.base_url


def test_dispatch_provider_refuses_a_dangling_assignment(db, store, router, monkeypatch):
    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", "mock-llm-key")
    db.set_setting(
        "provider",
        {
            "providers": {"default": {"base_url": router.base_url, "model": "radiance", "retries": 0}},
            "roles": {"fixer": {"provider": "gone"}},
        },
    )
    worker = Worker(db=db, store=store, name="host:1:1:agent:1", purpose="agent")
    try:
        worker.dispatch_provider("fixer")
    except ValueError:
        pass
    else:
        raise AssertionError("a dangling assignment must refuse dispatch, not fall back to default")


def test_a_run_window_holds_only_its_own_providers_roles(db, store, router, monkeypatch):
    """One router's hours hold its roles; the other router's roles still claim."""
    from test.mocks.llm_server import MockRouter

    with MockRouter(model="fast-model") as other:
        monkeypatch.setenv("ARMARIUM_LLM_API_KEY", "mock-llm-key")
        db.set_setting(
            "provider",
            {
                "providers": {
                    "default": {
                        "base_url": router.base_url,
                        "model": "radiance",
                        "retries": 0,
                        "run_window": _window_that_blocks_now(),
                    },
                    "fast": {"base_url": other.base_url, "model": "fast-model", "retries": 0},
                },
                "roles": {"fixer": {"provider": "fast"}},
            },
        )
        worker = Worker(db=db, store=store, name="host:1:1:agent:1", purpose="agent")
        assert worker.window_hold_for("translator"), "default's window is closed now"
        assert worker.window_hold_for("fixer") is None, "fast has no window"
        _job(db, state="ready", type_="translate")
        _job(db, state="ready", type_="fix")
        held, _reasons = worker.model_gates()
        assert "translate" in held and "fix" not in held, held
