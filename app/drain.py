"""The update's drain: hold the queue, wait for the guest, give back what will not come.

`deploy/update.sh` calls this before it rebuilds, and `--release` once the final doctor passes.
Three things have to be true when the containers are replaced, and none of them is "wait for ever":

* nothing new is dispatched, so the restart does not orphan a run that was only just started;
* the runs already out are answered, or closed and handed back to the queue so the work runs again;
* the hold is released on every exit the update can make, and expires on its own if it cannot.

The hold is one setting (`jobs.DRAIN_KEY`) that `app.jobs.claim` and `app.agent_dispatch.dispatch`
refuse while it is in force. It carries its own expiry, because the exit that matters — a SIGKILL,
which no trap covers — is the one that cannot clear it.

`reap` is the update's, not a background one: it runs where an operator is watching, on runs whose
own bound has already passed. A run the update abandons *young* is left to the loop that picks the
chapter up again — `silent_run_guard` waits for it, re-dispatches it, and closes it only once the
chapter has had `agent_redispatch` more tries. Nothing here starts or stops work on a timer.

`kill` is the same settling for an operator who will not wait: the guest is asked to stop its runs,
and only once the box has said they are gone is the queue settled. See `kill` for why it is that way
round.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import signal
import sqlite3
import sys
import time

from app import jobs, repo, translate_contract
from app.db import DB
from app.vm_client import VMClient, VMError

# How long the hold outlives the wait. The build and the recreate run with the queue held and a
# cold build is minutes, so this is a backstop for the exit no trap can cover, not a plan.
HOLD_SLACK_S = 3600.0
# The floor under the wait when the operator sets nothing. Half an hour is a chapter's worth of
# guest time; a wait shorter than the run it waits for only guarantees the redo.
WAIT_FLOOR_S = 1800.0
POLL_S = 2.0
# How often the wait says what it is still waiting for. A drain can run half an hour, so the beat
# is spaced by the wait rather than by a poll count: never more often than `SAY_MIN_S`, and never
# often enough to bury the update's own output — a wall of identical lines is how an operator
# stops reading the one that matters.
SAY_MIN_S = 30.0
SAYS_MAX = 10
# Slack over the guest's own bound before a run is called an orphan. The guest kills its run at
# `timeout_s` and *then* posts what happened, so closing at the bound itself would close over an
# answer that is already on its way.
REAP_GRACE_S = 60.0
# How long a kill waits for the guest to say the run it was told to kill is gone, how long it gives
# a SIGTERM before escalating to SIGKILL, and how often it looks while it waits.
KILL_CONFIRM_S = 20.0
KILL_ESCALATE_S = 5.0
KILL_POLL_S = 0.5
KILLED_REASON = "the operator killed the run"


def in_flight(db: DB) -> tuple[int, int]:
    """(runs the guest has not answered for, queue jobs a loop is inside), in one snapshot.

    Only the first count is waited on: a claimed job is reclaimed by the new worker when its
    owner process goes away, so waiting for it buys nothing. The second count is reported only.
    """
    row = db.conn.execute(
        "select (select count(*) from agent_runs where state in ('dispatched', 'running')) runs, "
        "(select count(*) from jobs where state = 'claimed') jobs"
    ).fetchone()
    return int(row["runs"]), int(row["jobs"])


def agent_bound(db: DB) -> float:
    """How long one guest run may take before the app stops waiting for an answer."""
    provider = db.setting("provider")
    if not isinstance(provider, dict):
        return float(translate_contract.DEFAULT_TIMEOUT_S)
    try:
        bound = float(provider.get("agent_timeout_s") or 0)
    except TypeError, ValueError:
        bound = 0.0
    return bound or float(translate_contract.DEFAULT_TIMEOUT_S)


def default_wait(db: DB) -> float:
    """`ARMARIUM_DRAIN_TIMEOUT_S`, else one `agent_timeout_s` floored at half an hour."""
    raw = (os.environ.get("ARMARIUM_DRAIN_TIMEOUT_S") or "").strip()
    if not raw:
        return max(WAIT_FLOOR_S, agent_bound(db))
    if not raw.isdigit() or int(raw) == 0:
        raise ValueError("ARMARIUM_DRAIN_TIMEOUT_S must be a positive integer (try e.g. 1800)")
    try:
        return float(int(raw))
    except OverflowError:
        raise ValueError("ARMARIUM_DRAIN_TIMEOUT_S must be a positive integer (try e.g. 1800)") from None


def orphan_cutoff(db: DB, *, ts: float) -> float:
    """Dispatched before this instant is a run the guest can no longer answer for."""
    return ts - (agent_bound(db) + REAP_GRACE_S)


def _live_run(db: DB) -> bool:
    """True while any run out is still inside its bound plus grace — i.e. still answerable."""
    return (
        db.conn.execute(
            "select 1 from agent_runs where state in ('dispatched', 'running') and dispatched_at >= ? limit 1",
            (orphan_cutoff(db, ts=repo.now()),),
        ).fetchone()
        is not None
    )


def _plural(n: int, word: str) -> str:
    """`1 run`, `2 runs` — a count an operator reads at a glance, not a format string."""
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _dur(seconds: float) -> str:
    """A wait short enough to hold in the head: `45s`, `4m 10s`, `1h 05m`."""
    left = int(round(seconds))
    if left < 60:
        return f"{left}s"
    if left < 3600:
        minutes, rest = divmod(left, 60)
        return f"{minutes}m {rest:02d}s" if rest else f"{minutes}m"
    hours, rest = divmod(left, 3600)
    return f"{hours}h {rest // 60:02d}m"


def _run_scope(run: dict) -> tuple[str, int, str]:
    """The scope `silent_run_guard` judges a run by: chapter+role, or novel+role for adapters."""
    chapter_id = run.get("chapter_id")
    if chapter_id not in (None, 0):
        return ("chapter", int(chapter_id), str(run.get("role") or ""))
    return ("novel", int(run.get("novel_id") or 0), str(run.get("role") or ""))


def _latest_run_id(db: DB, run: dict) -> str | None:
    kind, key, role = _run_scope(run)
    column = "chapter_id" if kind == "chapter" else "novel_id"
    row = db.conn.execute(
        f"select job_id from agent_runs where {column} = ? and role = ? order by dispatched_at desc, job_id desc limit 1",
        (key, role),
    ).fetchone()
    return None if row is None else str(row["job_id"])


def reap(db: DB, *, ts: float | None = None, killed: bool = False) -> dict:
    """Close the runs the guest will not answer for, and hand their work back to the queue.

    The bound is the guest's own (`agent_timeout_s`, the `timeout_s` its run is killed at), so a run
    past it is not slow, it is gone. This is the same close the loop's `silent_run_guard` makes when
    it claims the same chapter again — except that guard only fires on a *new* claim, and the queue
    row of a dispatched run is closed when the run is sent, so a chapter whose run went silent with
    no update in flight would simply never be asked about again. Closing it here is what lets the
    update say the queue is clear instead of carrying a dead run past every later update.

    A chapter gets `agent_redispatch` more attempts and is then parked for a person, the same bound
    the guard applies. Work is handed back once per scope, from the newest run in it: an older
    orphan superseded by a run that answered, is still young, or was already handed back has its
    row closed, but hands nothing back a second time.

    `killed` is the same close for a run an operator cancelled rather than one that went silent:
    every run out is closed whatever its age, and the hand-back spends no attempts, because being
    killed is not the guest failing to answer.
    """
    now = repo.now() if ts is None else ts
    bound = agent_bound(db)
    again = translate_contract.redispatches(db.setting("provider"))
    said = KILLED_REASON if killed else f"the guest answered nothing for {bound:.0f}s"
    # A kill closes what is out *now*, so the cutoff is the instant itself, a second wide to catch a
    # run recorded in the same one. The hold is already in force, so nothing newer can appear.
    cutoff = now + 1.0 if killed else orphan_cutoff(db, ts=now)
    redone = parked = 0
    # Close and hand back under one BEGIN IMMEDIATE (close_dispatched_before nests as a savepoint),
    # so an answer or another actor deciding the row cannot land between the close and the hand-back
    # and be clobbered by it — and a failure in either half rolls both back, leaving the run
    # `dispatched` for a later reap instead of closed with nothing handed back.
    with db.write_transaction():
        closed = repo.close_dispatched_before(db, cutoff, reason=said, ts=now)
        if not closed:
            return {"runs": 0, "redone": 0, "parked": 0}
        groups: dict[tuple[str, int, str], list[dict]] = {}
        for run in closed:
            groups.setdefault(_run_scope(run), []).append(run)
        for group in groups.values():
            latest_id = _latest_run_id(db, group[0])
            latest = next((r for r in group if str(r.get("job_id")) == latest_id), None) if latest_id is not None else None
            if latest is None:
                continue
            queue_id = latest.get("queue_job_id")
            if queue_id is None:
                continue
            job = jobs.row(db, int(queue_id))
            # Only a row dispatch left behind: `done` once the dispatch returned, `claimed` if the
            # loop died before it could close the row. A row already `ready`, `failed` or `parked`
            # has already been decided by someone else.
            if job is None or job.get("state") not in ("done", "claimed"):
                continue
            if not killed and int(job.get("attempts") or 0) > again:
                jobs.park(db, int(queue_id), said)
                parked += 1
            elif jobs.redo(db, int(queue_id), reason=said) == 1:
                redone += 1
    give_back = []
    if redone:
        give_back.append(f"{_plural(redone, 'chapter')} queued again")
    if parked:
        give_back.append(f"{_plural(parked, 'chapter')} parked for a person")
    detail = f"; {', '.join(give_back)}" if give_back else "; nothing handed back"
    went = "were killed" if killed else "the guest never answered for were closed"
    db.event("agent", f"{_plural(len(closed), 'run')} {went}{detail}")
    return {"runs": len(closed), "redone": redone, "parked": parked}


def _ask_what_is_live(vm: VMClient) -> tuple[list[dict] | None, str]:
    """`(what the guest says it is running, why it could not say so)`.

    A guest that will not answer, and a guest that answers without a `live` list at all, are
    different failures with different fixes — one is a box that is down, the other an image older
    than the kill — and neither may be read as an empty box.
    """
    try:
        info = vm.healthz()
    except VMError as e:
        return None, f"the guest is not answering ({e.reason})"
    agents = info.get("agents") if isinstance(info, dict) else None
    live = agents.get("live") if isinstance(agents, dict) else None
    if not isinstance(live, list):
        return None, "the guest will not say what it is running (an image older than the kill)"
    return live, ""


def kill(
    db: DB,
    vm: VMClient | None,
    *,
    wait_s: float | None = None,
    sleep=time.sleep,
    say=print,
    poll: float = KILL_POLL_S,
) -> dict:
    """Cancel what the guest is running and hand the chapters back, instead of waiting their bound out.

    The guest is the only place a run can be stopped, so this asks it first and settles the queue
    only once the box has said the run is gone. Re-dispatching a chapter whose run is still out
    would send the same job id twice — a run's id is a digest of its inputs — and the answer that
    came back for the second dispatch would be the first run's draft, written by a run the operator
    had just killed. A box that will not answer, or a run that will not die, is therefore reported
    and left to its bound: that wait is what this skips when it can, not a reason to guess.

    The hold is left set, as `drain`'s is: the caller decides when the queue may go.
    """
    wait = KILL_CONFIRM_S if wait_s is None else wait_s
    hold(db, wait + HOLD_SLACK_S)
    out, in_hand = in_flight(db)
    say(f"  killing: {_plural(out, 'run')} out to the guest, {_plural(in_hand, 'job')} in hand")

    def refused(why: str) -> dict:
        say(f"  not killed: {why}")
        return {"runs": out, "cancelled": [], "confirmed": False, "why": why, "settled": {"runs": 0, "redone": 0, "parked": 0}}

    if out == 0:
        say("  nothing is out to the guest: there is nothing to kill")
        return {"runs": 0, "cancelled": [], "confirmed": True, "settled": {"runs": 0, "redone": 0, "parked": 0}}
    if vm is None:
        return refused("no scraper VM is configured, so there is nothing to ask; the runs are left to their bound")
    live, why = _ask_what_is_live(vm)
    if live is None:
        return refused(f"{why}; the runs are left to their bound")
    try:
        cancelled = [str(x) for x in (vm.cancel(all_live=True).get("cancelled") or [])]
    except VMError as e:
        return refused(f"the guest would not take the kill ({e.reason}); the runs are left to their bound")
    deadline = time.monotonic() + wait
    while live and time.monotonic() < deadline:
        sleep(poll)
        live, why = _ask_what_is_live(vm)
    if live:
        # One read before escalating: a box that took the signal has usually already said so.
        live, why = _ask_what_is_live(vm)
    if live:
        # A run that ignored the first signal gets the second, and its own window to die in: the
        # box has to kill the group and reap it before `healthz` can say it is gone.
        with contextlib.suppress(VMError):
            vm.cancel(all_live=True, force=True)
        deadline = time.monotonic() + KILL_ESCALATE_S
        while live and time.monotonic() < deadline:
            sleep(poll)
            live, why = _ask_what_is_live(vm)
    if live is None:
        return refused(f"{why}; nothing was closed")
    if live:
        names = ", ".join(str(r.get("job_id") or "?") for r in live[:5])
        return refused(f"the guest still reports {names} running; nothing was closed and the runs are left to their bound")
    if cancelled:
        say(f"  killed {_plural(len(cancelled), 'run')} the guest was running")
    settled = reap(db, killed=True)
    give_back = []
    if settled["redone"]:
        give_back.append(f"{_plural(settled['redone'], 'chapter')} back in the queue")
    if settled["parked"]:
        give_back.append(f"{_plural(settled['parked'], 'chapter')} parked for a person")
    say(f"  killed: {', '.join(give_back) or 'nothing had a chapter to hand back'}")
    return {"runs": out, "cancelled": cancelled, "confirmed": True, "settled": settled}


def hold(db: DB, seconds: float, *, by: str = "deploy/update.sh") -> None:
    """Set the flag: no loop claims while it is in force, and it lets go on its own after `seconds`."""
    db.set_setting(jobs.DRAIN_KEY, {"until": time.time() + seconds, "by": by})


def release(db: DB) -> int:
    """Let the queue go. Idempotent: every exit of the update says this, however it ended."""
    return db.changed("delete from settings where key = ?", (jobs.DRAIN_KEY,))


def drain(
    db: DB,
    *,
    wait_s: float | None = None,
    dry: bool = False,
    sleep=time.sleep,
    say=print,
    poll: float = POLL_S,
) -> dict:
    """Hold the queue, wait for the guest to post back, settle what is left — and never refuse.

    The hold is left set on the way out: the build and the recreate that follow must not let a loop
    start work the restart would orphan. `deploy/update.sh` releases it once the final doctor
    passes, and on its failure exits; a SIGKILL leaves it to expire on its own.
    """
    wait = default_wait(db) if wait_s is None else wait_s
    if dry:
        dispatched, claimed = in_flight(db)
        say(
            f"  would hold the queue for up to {_dur(wait)}, then close and re-queue whatever the guest does not answer for past its own bound"
        )
        say(f"    now: {_plural(dispatched, 'run')} out to the guest, {_plural(claimed, 'job')} in hand")
        return {"waited_s": 0.0, "runs": dispatched, "jobs": claimed, "settled": {"runs": 0, "redone": 0, "parked": 0}, "dry": True}
    settled = {"runs": 0, "redone": 0, "parked": 0}
    answered = False
    handed_over = False
    started: float | None = None
    try:
        # Hold first, then count: a run recorded before the hold is waited on, and dispatch itself
        # refuses while the hold is in force, so nothing recorded after it can be missed. Inside the
        # try, so a failure here releases the hold instead of leaving it for the slack.
        hold(db, wait + HOLD_SLACK_S)
        dispatched, claimed = in_flight(db)
        was_dispatched = dispatched > 0
        was_claimed = claimed > 0
        started = time.monotonic()
        deadline = started + wait
        # Spaced by the wait, not by a poll count: an update that will take half an hour should say
        # roughly where it is a handful of times, and one that takes ten seconds should not speak.
        beat = max(SAY_MIN_S, wait / SAYS_MAX)
        next_say = started + beat
        if dispatched:
            # Only runs out to the guest are waited on: a claimed job is reclaimed by the new
            # worker when its owner goes away, so waiting for it would only stall the update.
            # `wait` is never 0 in anger — the setting rejects it and the floor is half an hour — but
            # "waiting up to 0s" is what a test or a `--wait 0` would be told, and it reads as a bug.
            # A run already past its bound plus grace cannot answer, so there is nothing to
            # wait for either: say so, and let the loop below settle it at once.
            waiting = wait > 0 and _live_run(db)
            bound = f" — waiting up to {_dur(wait)} for the guest to post back" if waiting else " — not waiting: settling what is out"
            say(f"  draining: {_plural(dispatched, 'run')} out to the guest, {_plural(claimed, 'job')} in hand{bound}")
            say("    nothing new is dispatched while it drains; Ctrl-C lets the queue go straight away")
        while dispatched:
            # Once every run out is past its bound plus grace, waiting only burns the budget:
            # the guest has already killed them, so settle now and go on. A still-live run keeps
            # the wait going until it answers or the deadline, as before.
            if not _live_run(db):
                break
            if time.monotonic() >= deadline:
                break
            sleep(poll)
            dispatched, claimed = in_flight(db)
            if dispatched and time.monotonic() >= next_say:
                waited = time.monotonic() - started
                say(
                    f"  still draining, {_dur(waited)} of up to {_dur(wait)}: "
                    f"{_plural(dispatched, 'run')} out, {_plural(claimed, 'job')} in hand"
                )
                next_say += beat
        # Whether the guest answered is decided before the settle: what the reap gives back is not
        # an answer, and the counts read again afterwards are what is *still* out.
        answered = dispatched == 0
        settled = reap(db)
        dispatched, claimed = in_flight(db)
        handed_over = True
    finally:
        if not handed_over:
            # An exception on the way out must not leave the queue held for the slack's duration.
            # A drain that got this far hands over: the hold is the update's, not this call's.
            with contextlib.suppress(sqlite3.Error):
                release(db)
    waited_s = time.monotonic() - started if started is not None else 0.0
    if settled["runs"]:
        # Only say what came back if something did: a run with no queue row to hand over — no
        # `queue_job_id`, or a row that is gone — and "0 chapters back in the queue" reads as the
        # drain having failed.
        give_back = []
        if settled["redone"]:
            give_back.append(f"{_plural(settled['redone'], 'chapter')} back in the queue")
        if settled["parked"]:
            give_back.append(f"{_plural(settled['parked'], 'chapter')} parked for a person")
        tail = f": {', '.join(give_back)}" if give_back else ""
        say(f"  closed {_plural(settled['runs'], 'run')} the guest never answered for{tail}")
    if answered and was_dispatched:
        if claimed:
            say(f"  drained: the guest has posted back; {_plural(claimed, 'job')} still in hand will be reclaimed by the new worker")
        else:
            say("  drained: the guest has posted back and no queue job is in hand")
    elif answered and was_claimed:
        say(
            "  no run was out to the guest: holding the queue so the build and recreate cannot orphan a run; a job in hand is reclaimed by the new worker"
        )
    elif answered:
        # Nothing was ever out, so "drained" would be true and meaningless. Say what the hold is for.
        say("  nothing was in flight: holding the queue so the build and recreate cannot orphan a run")
    elif not (dispatched or claimed):
        say("  the queue is clear: everything that was in flight is answered or back in it")
    elif dispatched == 0:
        # The runs were settled, but a loop is still inside a job: say so, rather than "0 runs".
        say(f"  going on: no run is still out; {_plural(claimed, 'job')} still in hand will be reclaimed by the new worker")
    else:
        say(f"  going on with {_plural(dispatched, 'run')} still out and {_plural(claimed, 'job')} in hand")
        say(
            "    an answer that posts later is still applied; a job in hand is reclaimed by the new "
            "worker; a run the guest never answers for is waited on, re-dispatched and then parked "
            "by the loop that picks the chapter up again"
        )
    return {"waited_s": waited_s, "runs": dispatched, "jobs": claimed, "settled": settled, "answered": answered}


def _initialised(path: str) -> bool:
    """True only if `path` already holds an Armarium schema, so `DB.open` has nothing to create.

    A plain read touches nothing: an empty file stays empty and a foreign file raises, both
    without a write. Only the tables this module touches are required — any database the stack
    has ever opened has all three, and `DB.open`'s `init()` would otherwise turn a touched or
    foreign file into a root-owned database under `deploy/update.sh`.
    """
    try:
        conn = sqlite3.connect(path, timeout=5.0)
        try:
            names = {row[0] for row in conn.execute("select name from sqlite_master where type = 'table'")}
        finally:
            conn.close()
    except sqlite3.Error:
        return False
    return {"settings", "jobs", "agent_runs"} <= names


def main(argv: list[str] | None = None) -> int:
    # Like every other entrypoint: the operator runs this from the checkout, where .env names
    # the queue — without this, a bare `python -m app.drain --release` (the command the UI and
    # the doctor print) fails on an unset ARMARIUM_DB. setdefault keeps an exported value first.
    from app.env import apply_env_file

    apply_env_file(os.environ.get("ARMARIUM_ENV_FILE") or ".env")
    ap = argparse.ArgumentParser(prog="armarium-drain", description=__doc__.splitlines()[0])
    ap.add_argument(
        "--wait",
        type=float,
        default=None,
        help="seconds to wait for the guest (default: ARMARIUM_DRAIN_TIMEOUT_S, else one agent_timeout_s)",
    )
    ap.add_argument("--release", action="store_true", help="let the queue go and stop (every exit of deploy/update.sh says this)")
    ap.add_argument("--hold", action="store_true", help="set the hold and stop (a rollback re-holds after the new stack was released)")
    ap.add_argument(
        "--kill",
        action="store_true",
        help="ask the guest to stop its runs and hand the chapters back, instead of waiting their bound out",
    )
    ap.add_argument(
        "--keep-hold",
        action="store_true",
        help="leave the hold set after a --kill (an update builds under it); without it, a confirmed kill releases it",
    )
    ap.add_argument("--dry-run", action="store_true", help="report what a drain would do and touch nothing")
    ap.add_argument("--poll", type=float, default=None, help="seconds between reads (default: 0.5s for --kill, 2s for a drain)")
    args = ap.parse_args(argv)

    path = (os.environ.get("ARMARIUM_DB") or "").strip()
    if not path:
        print("ARMARIUM_DB is unset: this cannot tell which queue to drain", file=sys.stderr)
        return 2
    if path != ":memory:" and not os.path.isfile(path):
        # DB.open would create an empty database at a mistyped path and report success.
        print(f"{path} does not exist: refusing to invent a queue there", file=sys.stderr)
        return 2
    if path != ":memory:" and not _initialised(path):
        # An empty or foreign file that exists: DB.open's init() would initialise it here,
        # under whatever uid this runs as, instead of reporting that the stack never ran.
        print(f"{path} is not an initialised Armarium database: refusing to create one here", file=sys.stderr)
        return 2
    try:
        db = DB.open(path)
    except (sqlite3.Error, OSError) as e:
        print(f"cannot open {path}: {e}", file=sys.stderr)
        return 2

    if args.release:
        try:
            release(db)
        except sqlite3.Error as e:
            print(f"cannot release the queue in {path}: {e}", file=sys.stderr)
            return 2
        return 0
    if args.hold:
        try:
            seconds = default_wait(db) + HOLD_SLACK_S
        except ValueError as e:
            print(str(e), file=sys.stderr)
            return 2
        try:
            hold(db, seconds)
        except sqlite3.Error as e:
            print(f"cannot hold the queue in {path}: {e}", file=sys.stderr)
            return 2
        return 0

    if args.kill:
        from app.env import Config

        cfg = Config.from_env()
        vm = VMClient(cfg.vm_ip, cfg.vm_port, cfg.submit_token) if cfg.vm_ip else None
        if args.dry_run:
            runs, jobs_in_hand = in_flight(db)
            print(f"  would ask the guest to stop {_plural(runs, 'run')} and hand their chapters back")
            print(f"    now: {_plural(runs, 'run')} out to the guest, {_plural(jobs_in_hand, 'job')} in hand")
            if vm is None:
                print("    no scraper VM is configured: nothing could be killed")
            else:
                live, why = _ask_what_is_live(vm)
                print(f"    {why or str(len(live)) + ' run(s) out to the guest'}")
            return 0
        try:
            out = kill(
                db,
                vm,
                wait_s=args.wait if args.wait is not None else KILL_CONFIRM_S,
                poll=args.poll if args.poll is not None else KILL_POLL_S,
            )
        except (sqlite3.Error, OSError) as e:
            # Leave the hold set: it expires on its own, and releasing it over a kill that
            # did not settle would let loops dispatch into runs the guest may still hold.
            print(f"cannot kill what is out in {path}: {e}", file=sys.stderr)
            return 2
        if out["confirmed"] and not args.keep_hold:
            # A confirmed kill on its own is followed by no build, so this call lifts the hold.
            # An unconfirmed one keeps it, and --keep-hold keeps it for the build that follows.
            with contextlib.suppress(sqlite3.Error):
                release(db)
        return 0 if out["confirmed"] else 3

    def bye(signum: int, _frame) -> None:
        with contextlib.suppress(sqlite3.Error):
            release(db)
        print(f"  the drain let the queue go on signal {signum}", flush=True)
        raise SystemExit(128 + signum)

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, bye)

    try:
        wait = args.wait if args.wait is not None else default_wait(db)
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 2
    if wait < 0:
        print("--wait cannot be negative", file=sys.stderr)
        return 2
    try:
        drain(db, wait_s=wait, dry=args.dry_run, poll=args.poll if args.poll is not None else POLL_S)
    except (sqlite3.Error, OSError) as e:
        print(f"cannot drain {path}: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
