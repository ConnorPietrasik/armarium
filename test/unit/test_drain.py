"""The update's drain: what it holds, what it waits for, and what it gives back when the guest is gone."""

from __future__ import annotations

import contextlib
import os
import sqlite3
import time

import pytest

from app import agent_dispatch, drain, jobs, repo, translate_contract
from app.db import DB
from app.vm_client import VMError
from app.worker import Worker


def _dispatched(
    db, *, novel: int, chapter_id: int, age_s: float, queue_job_id: int | None = None, role: str = "translator", state: str = "dispatched"
) -> str:
    job_id = f"run-{chapter_id}-{age_s}-{queue_job_id}-{state}"
    db.write(
        "insert or replace into agent_runs(job_id, role, novel_id, chapter_id, revision_id, library_digest,"
        " job_path, queue_job_id, state, dispatched_at) values(?,?,?,?,?,'dig','store/agent_jobs/x',?,?,?)",
        (job_id, role, novel, chapter_id, 1, queue_job_id, state, repo.now() - age_s),
    )
    return job_id


def _sent(db, job_id: int, *, state: str = "done", attempts: int = 1) -> None:
    """A queue row in the state a dispatched run leaves it in: closed when the run was *sent*."""
    db.write(
        "update jobs set state = ?, attempts = ?, finished_at = ? where id = ?",
        (state, attempts, repo.now(), job_id),
    )


def _job(db: DB, job_id: int):
    return jobs.Job.row(db.conn.execute("select * from jobs where id = ?", (job_id,)).fetchone())


def test_a_run_the_guest_never_answers_is_closed_and_its_chapter_queued_again(db, store, novel, chapter):
    """Without this the chapter is never asked about again, and nothing in the panel says so."""
    _n, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    _sent(db, jid)
    _dispatched(db, novel=novel, chapter_id=chapter_id, age_s=7200, queue_job_id=jid)

    assert drain.reap(db) == {"runs": 1, "redone": 1, "parked": 0}
    assert db.conn.execute("select state from agent_runs").fetchone()["state"] == "timeout"
    assert jobs.counts(db)["ready"] == 1, "the chapter is owed another run, not a done row"
    assert "never answered" in db.recent_events(1)[0]["message"]


def test_a_run_inside_its_bound_is_left_alone(db, novel, chapter):
    """The bound is the guest's own: a run younger than it is slow, not gone."""
    _n, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    _sent(db, jid)
    _dispatched(db, novel=novel, chapter_id=chapter_id, age_s=60, queue_job_id=jid)

    assert drain.reap(db) == {"runs": 0, "redone": 0, "parked": 0}
    assert db.conn.execute("select state from agent_runs").fetchone()["state"] == "dispatched"
    assert jobs.counts(db)["done"] == 1


def test_a_run_just_past_its_bound_is_given_the_grace(db, novel, chapter):
    """The guest kills its run at the bound and *then* posts what happened, so closing at the bound
    itself would close over an answer already on its way."""
    _n, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    _sent(db, jid)
    bound = drain.agent_bound(db)
    _dispatched(db, novel=novel, chapter_id=chapter_id, age_s=bound + drain.REAP_GRACE_S - 5, queue_job_id=jid)

    assert drain.reap(db)["runs"] == 0
    assert db.conn.execute("select state from agent_runs").fetchone()["state"] == "dispatched"


def test_a_chapter_the_guest_kept_silent_about_is_parked_once_the_attempts_run_out(db, novel, chapter):
    """`agent_redispatch` more tries and then a person: the bound the loop's own guard applies."""
    _n, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    _sent(db, jid, attempts=3)
    _dispatched(db, novel=novel, chapter_id=chapter_id, age_s=7200, queue_job_id=jid)

    out = drain.reap(db)

    assert (out["redone"], out["parked"]) == (0, 1)
    row = jobs.row(db, jid)
    assert row["state"] == "parked" and "answered nothing" in (row["last_error"] or "")


def test_reap_hands_back_a_redispatch_orphan_only_once(db, novel, chapter):
    """Two orphan runs for one queue row — a redispatch leaves the old one out — close both,
    but hand the chapter back once, not once per run."""
    _n, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    _sent(db, jid)
    _dispatched(db, novel=novel, chapter_id=chapter_id, age_s=7200, queue_job_id=jid)
    _dispatched(db, novel=novel, chapter_id=chapter_id, age_s=7100, queue_job_id=jid)

    assert drain.reap(db) == {"runs": 2, "redone": 1, "parked": 0}
    assert [r["state"] for r in db.conn.execute("select state from agent_runs order by dispatched_at")] == ["timeout", "timeout"]
    assert jobs.counts(db)["ready"] == 1


def test_reap_closes_an_orphan_superseded_by_an_answered_run_without_requeueing(db, novel, chapter):
    """The newest run answered, so the chapter is done: closing the old orphan must not put
    a finished chapter back in the queue."""
    _n, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    _sent(db, jid)
    _dispatched(db, novel=novel, chapter_id=chapter_id, age_s=7200, queue_job_id=jid)
    newer = _dispatched(db, novel=novel, chapter_id=chapter_id, age_s=60, queue_job_id=jid)
    db.write("update agent_runs set state = 'done' where job_id = ?", (newer,))

    assert drain.reap(db) == {"runs": 1, "redone": 0, "parked": 0}
    assert jobs.counts(db)["done"] == 1


def test_reap_does_not_rehand_a_job_already_decided(db, novel, chapter):
    """A row already parked by someone else stays parked, and is not counted again."""
    _n, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    _sent(db, jid, state="parked", attempts=3)
    _dispatched(db, novel=novel, chapter_id=chapter_id, age_s=7200, queue_job_id=jid)

    assert drain.reap(db) == {"runs": 1, "redone": 0, "parked": 0}
    assert jobs.row(db, jid)["state"] == "parked"


def test_reap_does_not_rehand_a_job_already_ready(db, novel, chapter):
    """A row already handed back stays as it is: the run closes, but nothing is queued twice."""
    _n, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    _dispatched(db, novel=novel, chapter_id=chapter_id, age_s=7200, queue_job_id=jid)

    assert drain.reap(db) == {"runs": 1, "redone": 0, "parked": 0}
    assert jobs.row(db, jid)["state"] == "ready"


def test_a_run_that_answered_in_the_meantime_is_not_closed_over(db, novel, chapter):
    """The close is conditional on the run still being out, so a post that lands mid-reap wins."""
    _n, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    _sent(db, jid)
    job_id = _dispatched(db, novel=novel, chapter_id=chapter_id, age_s=7200, queue_job_id=jid)
    db.write("update agent_runs set state = 'done' where job_id = ?", (job_id,))

    assert repo.close_dispatched_before(db, repo.now(), reason="x", ts=repo.now()) == []
    assert db.conn.execute("select state from agent_runs").fetchone()["state"] == "done"


def test_the_hold_holds_claims_and_the_release_lets_them_go(db, novel, chapter):
    _n, chapter_id = chapter
    jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)

    drain.hold(db, 300)
    assert drain.in_flight(db) == (0, 0)
    assert jobs.claim(db, "w") is None, "held, not lost"

    assert drain.release(db) == 1
    assert jobs.claim(db, "w") is not None
    assert drain.release(db) == 0, "releasing twice is not an error: every exit of the update says it"


def test_an_update_goes_on_when_the_queue_will_not_empty(db, novel, chapter):
    """The whole point: a run the guest is still on, and a loop inside a job, are not a reason to
    stop. Neither is settled — one is the guest's to answer, the other the new worker's to reclaim."""
    _n, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    _dispatched(db, novel=novel, chapter_id=chapter_id, age_s=60, queue_job_id=jid)
    db.write("update jobs set state='claimed', claimed_by='host:1:agent:1', claimed_at=? where id=?", (repo.now(), jid))
    said: list[str] = []

    out = drain.drain(db, wait_s=0, sleep=lambda _s: None, say=said.append)

    assert out["settled"] == {"runs": 0, "redone": 0, "parked": 0}, "a run inside its bound is the guest's to answer"
    assert db.conn.execute("select state from agent_runs").fetchone()["state"] == "dispatched"
    assert any("going on with 1 run still out and 1 job in hand" in line for line in said), said
    assert jobs.draining(db), "the hold outlives the call: the build and the recreate run under it"


class _Clock:
    """A clock the test drives: `sleep` moves time forward instead of waiting for it."""

    def __init__(self) -> None:
        self.t = 1_000.0

    def monotonic(self) -> float:
        return self.t

    def time(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


def test_the_wait_says_where_it_is_and_how_long_it_has_been(db, novel, chapter, monkeypatch):
    """A drain can run half an hour, and the operator is watching. A line that repeats without
    saying how far through it is, or how many are still out, is indistinguishable from a hang."""
    _n, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    _dispatched(db, novel=novel, chapter_id=chapter_id, age_s=60, queue_job_id=jid)
    clock = _Clock()
    monkeypatch.setattr(drain, "time", clock)
    said: list[str] = []

    drain.drain(db, wait_s=600, sleep=clock.sleep, say=said.append)

    opening = [line for line in said if "draining:" in line and "still" not in line]
    assert opening and "1 run out to the guest" in opening[0], said
    assert "up to 10m" in opening[0], "the wait has to say how long it may take: " + said[0]
    assert any("Ctrl-C" in line for line in said), "the wait is long; say it can be interrupted safely"

    progress = [line for line in said if "still draining" in line]
    assert len(progress) >= 2, "a ten minute wait reports where it is more than once"
    assert len(progress) <= drain.SAYS_MAX, "and not so often that it buries the update's own output"
    assert progress[0] == "  still draining, 1m of up to 10m: 1 run out, 0 jobs in hand", said
    assert "4m of up to 10m" in progress[3], progress


def test_a_short_wait_does_not_narrate_itself(db, novel, chapter, monkeypatch):
    """The common update has one run out for a few seconds. Beating on that is noise."""
    _n, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    _dispatched(db, novel=novel, chapter_id=chapter_id, age_s=5, queue_job_id=jid)
    clock = _Clock()
    monkeypatch.setattr(drain, "time", clock)
    said: list[str] = []

    drain.drain(db, wait_s=8, sleep=clock.sleep, say=said.append)

    assert not [line for line in said if "still draining" in line], said
    assert len(said) <= 4, "the whole exchange fits on a screen: " + " | ".join(said)


def test_counts_read_as_counts(db, novel, chapter):
    """`1 run`, not `1 run(s)`: an operator skims this, and a format string makes them re-read it."""
    assert (drain._plural(1, "run"), drain._plural(3, "run")) == ("1 run", "3 runs")
    assert (drain._plural(0, "job"), drain._plural(1, "job")) == ("0 jobs", "1 job")
    assert (drain._dur(45), drain._dur(250), drain._dur(3900)) == ("45s", "4m 10s", "1h 05m")


def test_an_orphan_is_settled_and_the_queue_left_clear(db, novel, chapter):
    """A run past the guest's bound is gone: closed, its chapter back in the queue, update on."""
    _n, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    _sent(db, jid)
    _dispatched(db, novel=novel, chapter_id=chapter_id, age_s=7200, queue_job_id=jid)
    said: list[str] = []

    out = drain.drain(db, wait_s=0, sleep=lambda _s: None, say=said.append)

    assert out["answered"] is False and out["settled"]["runs"] == 1
    assert jobs.counts(db)["ready"] == 1
    assert any("the queue is clear" in line for line in said), said
    assert jobs.draining(db)


def test_a_run_already_past_its_bound_is_settled_without_waiting(db, novel, chapter):
    """Every run out is already past its bound plus grace, so the wait is pointless: the guest
    has already killed them. Settle at once instead of burning the whole budget."""
    _n, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    _sent(db, jid)
    _dispatched(db, novel=novel, chapter_id=chapter_id, age_s=7200, queue_job_id=jid)
    sleeps: list[float] = []
    said: list[str] = []

    out = drain.drain(db, wait_s=600, sleep=lambda s: sleeps.append(s), say=said.append)

    assert sleeps == [], "no poll should run when nothing out can still answer"
    assert out["answered"] is False and out["settled"] == {"runs": 1, "redone": 1, "parked": 0}
    assert out["waited_s"] < 60
    assert jobs.counts(db)["ready"] == 1
    assert any("not waiting: settling what is out" in line for line in said), said
    assert any("closed 1 run" in line for line in said), said
    assert any("the queue is clear" in line for line in said), said
    assert jobs.draining(db)


def test_a_live_run_keeps_the_wait_going_beside_an_orphan(db, novel, chapter, monkeypatch):
    """One old orphan does not end the wait while a younger run is still answerable: the old
    run closes at the settle, but nothing is handed back while the newer run may still answer."""
    _n, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    _sent(db, jid)
    _dispatched(db, novel=novel, chapter_id=chapter_id, age_s=7200, queue_job_id=jid)
    young = _dispatched(db, novel=novel, chapter_id=chapter_id, age_s=60, queue_job_id=jid)
    clock = _Clock()
    monkeypatch.setattr(drain, "time", clock)
    sleeps: list[float] = []
    said: list[str] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock.sleep(seconds)

    out = drain.drain(db, wait_s=8, sleep=sleep, say=said.append)

    assert len(sleeps) >= 3, "the younger run kept the wait going past the orphan"
    assert out["settled"] == {"runs": 1, "redone": 0, "parked": 0}
    assert db.conn.execute("select state from agent_runs where job_id = ?", (young,)).fetchone()["state"] == "dispatched"
    assert jobs.row(db, jid)["state"] == "done", "the newer run still owns the queue row"
    assert any("waiting up to" in line for line in said), said


def test_a_clean_queue_is_drained_and_still_held_for_the_build(db, novel, chapter):
    """Nothing in flight: nothing to wait for, but the hold is what stops the old worker starting
    work the recreate would orphan. "Drained" would be true and meaningless here, so the line says
    what the hold is actually for."""
    jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter[1])
    said: list[str] = []

    out = drain.drain(db, wait_s=5, sleep=lambda _s: None, say=said.append)

    assert out["runs"] == 0 and out["settled"] == {"runs": 0, "redone": 0, "parked": 0}
    assert any("nothing was in flight" in line for line in said), said
    assert jobs.draining(db)


def test_a_drain_that_waits_out_the_guest_then_proceeds(db, novel, chapter):
    """The guest posts back on the second read: the wait ends and the update goes on."""
    _n, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    _sent(db, jid)
    job_id = _dispatched(db, novel=novel, chapter_id=chapter_id, age_s=30, queue_job_id=jid)
    said: list[str] = []
    reads = 0

    def sleep(_s):
        nonlocal reads
        reads += 1
        if reads == 1:
            db.write("update agent_runs set state = 'done' where job_id = ?", (job_id,))

    out = drain.drain(db, wait_s=30, sleep=sleep, say=said.append)

    assert out["runs"] == 0 and out["settled"]["runs"] == 0
    assert any("drained" in line for line in said), said
    assert 0 <= out["waited_s"] < 30, "waited_s is how long it actually waited, not the budget"


def test_a_drain_that_raises_lets_the_queue_go(db, novel, chapter, monkeypatch):
    """A traceback must not leave the queue held for the slack's duration."""

    def boom(_db):
        raise RuntimeError("no")

    monkeypatch.setattr(drain, "reap", boom)
    with contextlib.suppress(RuntimeError):
        drain.drain(db, wait_s=0, sleep=lambda _s: None, say=lambda _m: None)
    assert jobs.draining(db) is False


def test_a_drain_that_fails_counting_after_the_hold_lets_the_queue_go(db, novel, chapter, monkeypatch):
    """The first count runs after the hold is set, so a failure there must release it too."""

    def boom(_db):
        raise RuntimeError("no")

    monkeypatch.setattr(drain, "in_flight", boom)
    with contextlib.suppress(RuntimeError):
        drain.drain(db, wait_s=0, sleep=lambda _s: None, say=lambda _m: None)
    assert jobs.draining(db) is False


def test_a_claimed_job_alone_does_not_stall_the_drain(db, novel, chapter):
    """A loop inside a job is reclaimed by the new worker; only runs out to the guest are
    waited on, so a claimed job with no run out must not burn the whole wait."""
    _n, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    db.write("update jobs set state='claimed', claimed_by='host:1:agent:1', claimed_at=? where id=?", (repo.now(), jid))
    sleeps: list[float] = []
    said: list[str] = []

    out = drain.drain(db, wait_s=600, sleep=lambda s: sleeps.append(s), say=said.append)

    assert sleeps == []
    assert out["answered"] is True and out["runs"] == 0 and out["jobs"] == 1
    assert any("no run was out" in line for line in said), said
    assert jobs.draining(db), "the hold is still left for the build"


def test_dry_run_reports_the_same_shape_without_touching(db, novel, chapter):
    jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter[1])

    out = drain.drain(db, wait_s=600, dry=True, say=lambda _m: None)

    assert out == {"waited_s": 0.0, "runs": 0, "jobs": 0, "settled": {"runs": 0, "redone": 0, "parked": 0}, "dry": True}
    assert not jobs.draining(db)


def test_a_huge_drain_timeout_is_a_value_error_not_an_overflow(db, monkeypatch):
    monkeypatch.setenv("ARMARIUM_DRAIN_TIMEOUT_S", "9" * 400)
    try:
        drain.default_wait(db)
        raise AssertionError("an absurd wait must be refused, not overflow")
    except ValueError as e:
        assert "positive integer" in str(e)


def test_a_non_dict_provider_falls_back_to_the_default_bound(db):
    db.set_setting("provider", "bogus")
    assert drain.agent_bound(db) == float(translate_contract.DEFAULT_TIMEOUT_S)


def test_release_refuses_a_missing_database_without_creating_it(tmp_path, monkeypatch):
    missing = tmp_path / "nope.sqlite3"
    monkeypatch.setenv("ARMARIUM_DB", str(missing))
    assert drain.main(["--release"]) == 2
    assert not missing.exists()


def test_release_refuses_an_empty_database_file_without_initialising_it(tmp_path, monkeypatch):
    """A touched file exists but holds no queue: DB.open's init() would otherwise turn it into
    a root-owned database under deploy/update.sh instead of reporting that the stack never ran."""
    empty = tmp_path / "empty.sqlite3"
    empty.write_bytes(b"")
    monkeypatch.setenv("ARMARIUM_DB", str(empty))
    assert drain.main(["--release"]) == 2
    assert empty.read_bytes() == b"", "the probe must not write, and init() must not run"


def test_drain_refuses_a_sqlite_file_without_the_queue_schema(tmp_path, monkeypatch):
    """A valid SQLite file that is not an Armarium database must not be initialised either."""
    other = tmp_path / "other.sqlite3"
    conn = sqlite3.connect(other)
    conn.execute("create table something (x integer)")
    conn.commit()
    conn.close()
    monkeypatch.setenv("ARMARIUM_DB", str(other))
    assert drain.main([]) == 2
    names = {r[0] for r in sqlite3.connect(other).execute("select name from sqlite_master where type = 'table'")}
    assert names == {"something"}


def test_drain_refuses_a_file_that_is_not_a_database(tmp_path, monkeypatch):
    junk = tmp_path / "junk.sqlite3"
    junk.write_bytes(b"not a database at all")
    monkeypatch.setenv("ARMARIUM_DB", str(junk))
    assert drain.main([]) == 2
    assert junk.read_bytes() == b"not a database at all"


def test_release_clears_a_hold_via_the_cli(db, monkeypatch):
    drain.hold(db, 300)
    monkeypatch.setenv("ARMARIUM_DB", db.path)
    assert drain.main(["--release"]) == 0
    assert not jobs.draining(db)


def test_hold_sets_a_hold_via_the_cli(db, monkeypatch):
    """A rollback re-holds after the success path released it, so the queue stays closed for its `up`."""
    monkeypatch.setenv("ARMARIUM_DB", db.path)
    monkeypatch.delenv("ARMARIUM_DRAIN_TIMEOUT_S", raising=False)
    assert drain.main(["--hold"]) == 0
    assert jobs.draining(db)
    assert drain.main(["--release"]) == 0
    assert not jobs.draining(db)


def test_hold_with_a_bad_drain_timeout_is_exit_2_and_sets_no_hold(db, monkeypatch):
    """A bad ARMARIUM_DRAIN_TIMEOUT_S is a refusal, not a silent fallback to the slack alone."""
    monkeypatch.setenv("ARMARIUM_DB", db.path)
    monkeypatch.setenv("ARMARIUM_DRAIN_TIMEOUT_S", "bogus")
    assert drain.main(["--hold"]) == 2
    assert not jobs.draining(db)


def test_release_finds_the_queue_in_a_dot_env_file(db, tmp_path, monkeypatch):
    """The command the UI and doctor print runs from the checkout, where .env names the queue:
    with no ARMARIUM_DB exported, main() must load .env (or $ARMARIUM_ENV_FILE) itself."""
    drain.hold(db, 300)
    monkeypatch.delenv("ARMARIUM_DB", raising=False)
    monkeypatch.delenv("ARMARIUM_ENV_FILE", raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(f"ARMARIUM_DB={db.path}\n", encoding="utf-8")
    try:
        assert drain.main(["--release"]) == 0
    finally:
        os.environ.pop("ARMARIUM_DB", None)
    assert not jobs.draining(db)

    # The same through an explicit env file, when the checkout's own .env is gone.
    drain.hold(db, 300)
    alt = tmp_path / "alt.env"
    alt.write_text(f"ARMARIUM_DB={db.path}\n", encoding="utf-8")
    (tmp_path / ".env").unlink()
    monkeypatch.setenv("ARMARIUM_ENV_FILE", str(alt))
    try:
        assert drain.main(["--release"]) == 0
    finally:
        os.environ.pop("ARMARIUM_DB", None)
    assert not jobs.draining(db)


def test_the_wait_reads_the_provider_bound_and_the_environment(db, monkeypatch):
    def bound(seconds: int) -> None:
        db.set_setting("provider", {**(db.setting("provider") or {}), "agent_timeout_s": seconds})

    bound(600)
    monkeypatch.delenv("ARMARIUM_DRAIN_TIMEOUT_S", raising=False)
    assert drain.default_wait(db) == 1800.0, "the floor, because the bound is under it"

    bound(5400)
    assert drain.default_wait(db) == 5400.0

    monkeypatch.setenv("ARMARIUM_DRAIN_TIMEOUT_S", "45")
    assert drain.default_wait(db) == 45.0
    monkeypatch.setenv("ARMARIUM_DRAIN_TIMEOUT_S", "0")
    try:
        drain.default_wait(db)
        raise AssertionError("a zero wait is a refusal by another name")
    except ValueError as e:
        assert "positive integer" in str(e)


def test_a_loop_leaves_a_run_past_its_bound_to_the_update(db, store, novel, chapter):
    """Nothing in the loop closes a run on a timer. The queue row is `done` — dispatch closed it
    when the run was sent — so the loop has nothing to claim and the orphan is left for the
    update's reap, which is where an operator is watching."""
    _n, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    _sent(db, jid)
    _dispatched(db, novel=novel, chapter_id=chapter_id, age_s=7200, queue_job_id=jid)

    Worker(db=db, store=store, name="host:1:1:agent:1", purpose="agent").run(once=True)

    assert db.conn.execute("select state from agent_runs").fetchone()["state"] == "dispatched"
    assert jobs.counts(db)["done"] == 1, "the loop closed a run no update asked about"

    assert drain.reap(db) == {"runs": 1, "redone": 1, "parked": 0}
    assert jobs.counts(db)["ready"] == 1


def test_a_job_whose_run_already_answered_is_closed_and_not_translated_twice(db, store, novel, chapter):
    """The loop that dispatched a run can die before it closes the row; the answer was applied when
    the guest posted. Dispatching again would translate the chapter a second time."""
    _n, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    job_id = _dispatched(db, novel=novel, chapter_id=chapter_id, age_s=30, queue_job_id=jid)
    db.write("update agent_runs set state = 'done' where job_id = ?", (job_id,))
    worker = Worker(db=db, store=store, name="host:1:1:agent:1", purpose="agent")

    verdict = worker.silent_run_guard(_job(db, jid), "translator", repo.latest_agent_run(db, chapter_id, "translator"), subject="test")

    assert verdict is not None and verdict.get("ok") is True and "already answered" in verdict["status"]


def test_a_run_of_another_dispatch_is_still_a_reason_to_dispatch(db, store, novel, chapter):
    """Only the run this very row sent is its answer: an older one is a retry to make."""
    _n, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    other = _dispatched(db, novel=novel, chapter_id=chapter_id, age_s=30, queue_job_id=jid + 999)
    db.write("update agent_runs set state = 'done' where job_id = ?", (other,))
    worker = Worker(db=db, store=store, name="host:1:1:agent:1", purpose="agent")

    assert worker.silent_run_guard(_job(db, jid), "translator", repo.latest_agent_run(db, chapter_id, "translator"), subject="t") is None


def test_dispatch_records_no_run_while_the_queue_is_held(db, store, novel, chapter):
    """A loop that claimed just before the hold must not record a run the restart would orphan:
    the gate is inside dispatch's own transaction, not only in `claim`."""
    _n, chapter_id = chapter
    spec = translate_contract.Job(
        role="translator", novel_id=novel, chapter_id=chapter_id, revision_id=1, files={"chapter.md": "hi"}, source="hi"
    )
    drain.hold(db, 300)
    verdict = agent_dispatch.dispatch(
        db,
        store,
        object(),
        job=spec,
        provider={"agent_timeout_s": 3600, "agent_concurrency": 2},
        submit_url="http://guest.invalid",
        tools=["read"],
        queue_job_id=1,
    )
    assert verdict["ok"] is True and verdict["wait_s"], verdict
    assert "held" in verdict["waiting"], verdict
    assert db.conn.execute("select count(*) n from agent_runs").fetchone()["n"] == 0


def test_the_hold_is_in_force_before_the_drain_counts_what_is_out(db, novel, chapter, monkeypatch):
    """A run recorded before the hold is waited on; counting first would miss one recorded in
    between, and dispatch refuses after it, so the count must come after the hold."""
    _n, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    _dispatched(db, novel=novel, chapter_id=chapter_id, age_s=60, queue_job_id=jid)
    seen: list[bool] = []
    orig = drain.in_flight

    def spy(db_):
        seen.append(jobs.draining(db_))
        return orig(db_)

    monkeypatch.setattr(drain, "in_flight", spy)
    drain.drain(db, wait_s=0, sleep=lambda _s: None, say=lambda _m: None)
    assert seen and seen[0] is True, seen


def test_a_running_run_past_its_bound_is_closed_and_its_chapter_queued_again(db, novel, chapter):
    """`in_flight` counts `running` runs as out, so `reap` must settle them too, not only
    `dispatched` ones."""
    _n, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    _sent(db, jid)
    _dispatched(db, novel=novel, chapter_id=chapter_id, age_s=7200, queue_job_id=jid, state="running")

    assert drain.reap(db) == {"runs": 1, "redone": 1, "parked": 0}
    assert db.conn.execute("select state from agent_runs").fetchone()["state"] == "timeout"
    assert jobs.counts(db)["ready"] == 1


def test_a_failed_handback_rolls_back_the_close(db, novel, chapter):
    """Close and hand-back are one transaction: if deciding the queue row fails, the run stays
    `dispatched` for a later reap instead of closed with nothing handed back."""
    _n, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    _sent(db, jid)
    _dispatched(db, novel=novel, chapter_id=chapter_id, age_s=7200, queue_job_id=jid)
    db.write("update jobs set payload_json = 'not json' where id = ?", (jid,))

    with pytest.raises(ValueError):
        drain.reap(db)
    assert db.conn.execute("select state from agent_runs").fetchone()["state"] == "dispatched"
    assert db.conn.execute("select state from jobs where id = ?", (jid,)).fetchone()["state"] == "done"

    db.write("update jobs set payload_json = '{}' where id = ?", (jid,))
    assert drain.reap(db) == {"runs": 1, "redone": 1, "parked": 0}


def test_a_drain_whose_runs_are_settled_says_so_when_a_job_is_still_in_hand(db, novel, chapter):
    """Runs reaped and a loop still inside a job is not "0 runs still out": say the runs are
    settled and the job will be reclaimed."""
    _n, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    _sent(db, jid)
    _dispatched(db, novel=novel, chapter_id=chapter_id, age_s=7200, queue_job_id=jid)
    other = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    db.write("update jobs set state = 'claimed', claimed_by = 'host:1:agent:1', claimed_at = ? where id = ?", (repo.now(), other))
    said: list[str] = []

    drain.drain(db, wait_s=0, sleep=lambda _s: None, say=said.append)

    assert any("no run is still out" in line and "1 job still in hand" in line for line in said), said
    assert not any("0 run still out" in line for line in said), said


# --- the kill: cancel what is out instead of waiting its bound out -----------


class _Box:
    """The guest's half of a kill: what it says it is running, and whether it takes the ask.

    `clears` says when the ask lands — on the first signal, only on the escalated one, on a later
    healthz read (a run that takes a moment to die), or never.
    """

    def __init__(self, *, live=("a" * 12,), clears="term", reachable=True, reports_live=True):
        self.live = [{"job_id": j, "role": "translator", "seconds": 1.0, "bound_s": 3600.0} for j in live]
        self.clears = clears
        self.reachable = reachable
        self.reports_live = reports_live
        self.reads = 0
        self.calls: list[dict] = []
        self.on_cancel = None

    def healthz(self):
        if not self.reachable:
            raise VMError("the scraper VM is not reachable at 10.0.0.5:8790")
        self.reads += 1
        if self.clears == "poll" and self.reads > 2:
            self.live = []
        return {"agents": {"live": list(self.live)} if self.reports_live else {"runs": 0}}

    def cancel(self, job_id="", *, all_live=False, force=False):
        self.calls.append({"all": all_live, "force": force})
        if self.on_cancel:
            self.on_cancel()
        asked = [r["job_id"] for r in self.live]
        # `poll` is a box that takes the signal but whose run takes a moment to die: only the
        # healthz reads above settle it, never the cancel itself.
        if self.clears in ("term", "force") and (force or self.clears == "term"):
            self.live = []
        return {"cancelled": asked, "already_gone": [], "force": force, "live": [r["job_id"] for r in self.live]}


def _out_to_the_box(db, novel, chapter_id, *, queue_job_id: int, age_s: float = 60) -> str:
    """One run out to a box that is well inside its bound: the case a plain reap leaves alone."""
    _sent(db, queue_job_id)
    return _dispatched(db, novel=novel, chapter_id=chapter_id, age_s=age_s, queue_job_id=queue_job_id)


def test_a_kill_closes_what_is_out_and_hands_the_chapter_back(db, novel, chapter):
    """The run is young, so a drain would wait its whole bound out. A kill does not."""
    _n, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    _out_to_the_box(db, novel, chapter_id, queue_job_id=jid)
    box = _Box()
    said: list[str] = []

    out = drain.kill(db, box, wait_s=0, sleep=lambda _s: None, say=said.append)

    assert out["confirmed"] is True and out["settled"] == {"runs": 1, "redone": 1, "parked": 0}, out
    assert db.conn.execute("select state from agent_runs").fetchone()["state"] == "timeout"
    assert jobs.counts(db)["ready"] == 1, "the chapter is owed another run"
    assert box.calls == [{"all": True, "force": False}], "the ask goes to the box, not to the database"
    assert box.reads == 2, "the box was read once before the ask and once after it"
    assert any("1 chapter back in the queue" in line for line in said), said
    assert jobs.draining(db), "the hold outlives the kill: the caller decides when the queue goes"


def test_a_kill_is_not_a_silent_guest_and_spends_no_attempts(db, novel, chapter):
    """Being killed is not the box failing to answer: the chapter comes back without burning the
    `agent_redispatch` bound that would otherwise park it for a person."""
    _n, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    _sent(db, jid, attempts=99)
    _out_to_the_box(db, novel, chapter_id, queue_job_id=jid)

    out = drain.kill(db, _Box(), wait_s=0, sleep=lambda _s: None, say=lambda _s: None)

    assert out["settled"] == {"runs": 1, "redone": 1, "parked": 0}, out
    assert jobs.counts(db).get("parked", 0) == 0
    assert drain.reap(db)["runs"] == 0, "the killed run is closed, not left for a later reap"


def test_a_kill_holds_the_queue_before_it_asks(db, novel, chapter):
    """A chapter handed back mid-kill must not be claimable while the kill is still working."""
    _n, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    _out_to_the_box(db, novel, chapter_id, queue_job_id=jid)
    held: list[bool] = []
    box = _Box()
    box.on_cancel = lambda: held.append(jobs.draining(db))

    drain.kill(db, box, wait_s=0, sleep=lambda _s: None, say=lambda _s: None)

    assert held == [True], "the box was asked while the queue was still claimable"
    assert len(held) == len(box.calls), "a second ask means the first was not believed"


def test_a_kill_waits_for_the_run_to_die_before_it_settles(db, novel, chapter):
    _n, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    _out_to_the_box(db, novel, chapter_id, queue_job_id=jid)
    box = _Box(clears="poll")

    out = drain.kill(db, box, wait_s=30, sleep=time.sleep, poll=0.01, say=lambda _s: None)

    assert out["confirmed"] is True and out["settled"]["runs"] == 1, out
    assert box.reads > 2, "the box was never asked again after the signal"


def test_a_kill_escalates_to_sigkill_before_it_gives_up(db, novel, chapter):
    """A run that ignored the first signal gets the second, and only then is the queue settled."""
    _n, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    _out_to_the_box(db, novel, chapter_id, queue_job_id=jid)
    box = _Box(clears="force")

    out = drain.kill(db, box, wait_s=0, sleep=lambda _s: None, say=lambda _s: None)

    assert out["confirmed"] is True, out
    assert box.calls == [{"all": True, "force": False}, {"all": True, "force": True}], box.calls


@pytest.mark.parametrize(
    "box,why",
    [
        (_Box(reachable=False), "not answering"),
        (_Box(reports_live=False), "older than the kill"),
        (_Box(clears="never"), "still reports"),
    ],
)
def test_a_kill_that_cannot_confirm_settles_nothing(db, novel, chapter, box, why, monkeypatch):
    """Closing a run the box may still be inside would dispatch the same job id twice, and the
    answer for the second dispatch would be the first run's draft."""
    monkeypatch.setattr(drain, "KILL_ESCALATE_S", 0.05)
    _n, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    _out_to_the_box(db, novel, chapter_id, queue_job_id=jid)
    said: list[str] = []

    out = drain.kill(db, box, wait_s=0, sleep=lambda _s: None, say=said.append)

    assert out["confirmed"] is False and why in out["why"], out
    assert out["settled"] == {"runs": 0, "redone": 0, "parked": 0}
    assert db.conn.execute("select state from agent_runs").fetchone()["state"] == "dispatched"
    assert jobs.counts(db)["done"] == 1, "the chapter was handed back to a box that may still be running it"
    assert any("not killed" in line for line in said), said


def test_a_kill_with_nothing_out_asks_nothing(db, novel, chapter):
    _n, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    _sent(db, jid)
    box = _Box(live=())
    said: list[str] = []

    out = drain.kill(db, box, wait_s=0, sleep=lambda _s: None, say=said.append)

    assert out == {"runs": 0, "cancelled": [], "confirmed": True, "settled": {"runs": 0, "redone": 0, "parked": 0}}, out
    assert box.calls == [] and box.reads == 0
    assert any("nothing to kill" in line for line in said), said


def test_a_kill_with_no_box_says_what_it_could_not_do(db, novel, chapter):
    _n, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    _out_to_the_box(db, novel, chapter_id, queue_job_id=jid)

    out = drain.kill(db, None, wait_s=0, say=lambda _s: None)

    assert out["confirmed"] is False and "no scraper VM" in out["why"], out
    assert db.conn.execute("select state from agent_runs").fetchone()["state"] == "dispatched"


# --- the kill through the CLI: who lifts the hold, and at what interval -------


class _CliConfig:
    @classmethod
    def from_env(cls, env=None):
        from types import SimpleNamespace

        return SimpleNamespace(vm_ip="10.0.0.5", vm_port=8790, submit_token="tok")


def _run_kill_cli(db, box, monkeypatch, *extra):
    """`drain.main --kill` against a real queue file, with the guest replaced by `box`."""
    monkeypatch.setenv("ARMARIUM_DB", db.path)
    monkeypatch.setattr("app.env.Config", _CliConfig)
    monkeypatch.setattr(drain, "VMClient", lambda *args, **kwargs: box)
    return drain.main(["--kill", "--wait", "0", *extra])


def test_cli_kill_releases_the_hold_only_when_confirmed(db, novel, chapter, monkeypatch):
    _n, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    _out_to_the_box(db, novel, chapter_id, queue_job_id=jid)

    assert _run_kill_cli(db, _Box(), monkeypatch) == 0
    assert not jobs.draining(db), "a confirmed standalone kill has no build behind it: the queue goes"
    assert db.conn.execute("select state from agent_runs").fetchone()["state"] == "timeout"
    assert jobs.counts(db)["ready"] == 1


def test_cli_kill_keeps_the_hold_when_it_cannot_confirm(db, novel, chapter, monkeypatch):
    _n, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    _out_to_the_box(db, novel, chapter_id, queue_job_id=jid)

    assert _run_kill_cli(db, _Box(reachable=False), monkeypatch) == 3
    assert jobs.draining(db), "the guest may still be inside the run: releasing would dispatch it twice"
    assert db.conn.execute("select state from agent_runs").fetchone()["state"] == "dispatched"
    assert jobs.counts(db)["done"] == 1


def test_cli_kill_keep_hold_leaves_the_hold_even_when_confirmed(db, novel, chapter, monkeypatch):
    """An update builds under the hold, so --keep-hold must outlive a confirmed kill."""
    _n, chapter_id = chapter
    jid = jobs.enqueue(db, "translate", novel_id=novel, chapter_id=chapter_id)
    _out_to_the_box(db, novel, chapter_id, queue_job_id=jid)

    assert _run_kill_cli(db, _Box(), monkeypatch, "--keep-hold") == 0
    assert jobs.draining(db)
    assert jobs.counts(db)["ready"] == 1


def test_cli_kill_polls_at_the_kill_interval_by_default(db, monkeypatch):
    seen: dict = {}

    def fake_kill(db_, vm, *, wait_s=None, poll=None, **_kw):
        seen.update(wait_s=wait_s, poll=poll)
        return {"confirmed": True}

    monkeypatch.setattr(drain, "kill", fake_kill)
    monkeypatch.setenv("ARMARIUM_DB", db.path)
    monkeypatch.setattr("app.env.Config", _CliConfig)
    monkeypatch.setattr(drain, "VMClient", lambda *args, **kwargs: object())

    assert drain.main(["--kill"]) == 0
    assert seen == {"wait_s": drain.KILL_CONFIRM_S, "poll": drain.KILL_POLL_S}, seen
    assert drain.main(["--kill", "--poll", "7"]) == 0
    assert seen["poll"] == 7.0, "an explicit --poll still wins"
