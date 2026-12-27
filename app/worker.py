"""Job worker. Unprivileged; a process hosts several loops, one per purpose slot."""

from __future__ import annotations

import contextlib
import json
import os
import socket
import sqlite3
import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, ClassVar

from app import (
    adapter_loop,
    adapters_runtime,
    agent_config,
    agent_dispatch,
    agent_loop,
    drain,
    jobs,
    metadata,
    repo,
    translate_contract,
)
from app.db import DB
from app.jobs import Job
from app.llm import LLM, LLModelError, Provider, Providers
from app.quiet import QuietWindow
from app.store import Store
from app.vm_client import VMClient, VMError

log_none: Callable[[str], None] = lambda _m: None  # noqa: E731

# The queue is one table, but the two halves of the work block on different things: fetching
# waits on a novel site, and every agent role waits on a `pi` run in the guest. Running them
# as one loop means a scrape holds a translation for the length of the visit, so they are
# separate purposes that can be separate processes, or two loops in one.
SCRAPE_TYPES = ("scrape", "poll")
AGENT_TYPES = ("translate", "review", "fix", "library", "metadata", "adapter_draft", "adapter_review")
PURPOSES: dict[str, tuple[str, ...]] = {
    "scrape": SCRAPE_TYPES,
    "agent": AGENT_TYPES,
}

# `novels.poll_meta_recorded` as a bitmask: which source fields a poll probe has recorded.
# Per field, not one flag for all three, so a probe that misses a field leaves it for a later one.
POLL_META_BITS = {"title": 1, "author": 2, "synopsis": 4}

RETRY_S = 60.0
# Transient guest/submit failures wait and are re-claimed up to `jobs.SCRAPE_MAX_ATTEMPTS`
# claims in total, then park: a 502 from the guest is usually its post home failing (the submit
# container going down), not the site refusing, and the visit is idempotent to redo. Past the
# bound it is a person, not a loop. `claim` reports the incremented attempt count, so a job at
# the bound has already had its last try.

HEARTBEAT_PREFIX = "worker_heartbeat:"
# A beat older than this belongs to a loop that is gone (a live loop beats every HEARTBEAT_S),
# and the doctor reads anything past it as stopped.
HEARTBEAT_KEEP_S = 120.0
# Pruning waits this long *past* the stale bound, and must: pruning at the same age deletes a dead
# loop at the very moment it would have been reported, so the doctor's verdict clears itself and
# nothing is ever told. This is only what forgets a slot that stopped being run at all.
PRUNE_AFTER_S = 3600.0
# Beats are written every HEARTBEAT_S; sweeping the dead ones every beat is writes for nothing.
PRUNE_EVERY_BEATS = 8
# A sweep is two deletes, so it waits hours between passes. The first pass of a process still
# sweeps, so a restart tidies too.
PRUNE_EVERY_S = 6 * 3600.0
# Silent dispatched runs are reaped on the same cadence: a run past its bound with a `done`
# queue row is never claimed again, so without this only an update would ever hand it back.
REAP_EVERY_S = 3600.0
# What each worker *process* declared it would run, keyed by process identity. The doctor and the
# panel read the union of these instead of the environment's loop counts, so a box split into
# `--purpose scrape` and `--purpose agent` processes is not reported as missing the other half.
PLAN_PREFIX = "worker_plan:"


class Sites:
    """One fetch at a time per site, across every loop in this process.

    Two novels on one site are two novels the pacer has to share, and the guest's pacing is
    per-domain: letting both loops fetch at once doubles the rate on a site that was never asked
    for it. Different sites are unaffected, which is the whole point of running several loops.
    This set is per-process: in other processes the same guarantee comes from the app's site
    ledger (`site_request_gap_s`), which puts a job back when its site was asked recently.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._busy: set[str] = set()

    def take(self, host: str) -> bool:
        with self._lock:
            if not host or host in self._busy:
                return False
            self._busy.add(host)
            return True

    def release(self, host: str) -> None:
        with self._lock:
            self._busy.discard(host)


def _beat_rows(db: DB, prefix: str = HEARTBEAT_PREFIX) -> list[tuple[str, object]]:
    """(slot, decoded value) for every setting under `prefix`, well-formed or not."""
    with db.lock:
        rows = db.conn.execute("select key, value_json from settings where key like ?", (prefix + "%",)).fetchall()
    out: list[tuple[str, object]] = []
    for row in rows:
        name = str(row["key"]).removeprefix(prefix)
        try:
            out.append((name, json.loads(row["value_json"])))
        except TypeError, ValueError:
            out.append((name, None))
    return out


def heartbeats(db: DB) -> dict[str, dict]:
    """Every queue loop's last word, keyed by that loop's beat name (`<process>:<purpose>:<slot>`).

    Keyed by process as well as slot, so two worker processes running the same slot are two beats:
    a dead one stops beating under its own name instead of hiding behind a sibling's. A clean stop
    takes its beat with it; a crash leaves it to go stale and be reported.
    """
    return {name: beat for name, beat in _beat_rows(db) if isinstance(beat, dict) and isinstance(beat.get("at"), (int, float))}


def prune_heartbeats(db: DB, *, ts: float | None = None) -> int:
    """Drop the beats and plans of loops that have not beaten in HEARTBEAT_KEEP_S, garbled ones too.

    A slot that stopped being run (fewer loops, or a different `--purpose`) keeps a beat nobody
    will ever overwrite. A value that is not a beat at all is garbage, so it goes at once.
    """
    cutoff = (repo.now() if ts is None else ts) - PRUNE_AFTER_S
    gone = []
    for prefix in (HEARTBEAT_PREFIX, PLAN_PREFIX):
        for name, beat in _beat_rows(db, prefix):
            at = beat.get("at") if isinstance(beat, dict) else None
            if not isinstance(at, (int, float)) or float(at) < cutoff:
                gone.append(prefix + name)
    for key in gone:
        db.write("delete from settings where key = ?", (key,))
    return len(gone)


def record_plan(db: DB, owner: str, loops: dict[str, int]) -> None:
    """Say which loops this worker process is about to run, so the doctor expects exactly those."""
    db.set_setting(PLAN_PREFIX + owner, {"at": repo.now(), "loops": dict(loops)})


def drop_plan(db: DB, owner: str) -> None:
    db.changed("delete from settings where key = ?", (PLAN_PREFIX + owner,))


def worker_plans(db: DB) -> dict[str, dict[str, int]]:
    """Live registrations: process identity -> {purpose: loop count}."""
    out: dict[str, dict[str, int]] = {}
    for owner, plan in _beat_rows(db, PLAN_PREFIX):
        loops = plan.get("loops") if isinstance(plan, dict) else None
        if not isinstance(loops, dict):
            continue
        counts = {p: n for p, n in loops.items() if p in PURPOSES and isinstance(n, int)}
        if counts:
            out[owner] = counts
    return out


def expected_beats(db: DB, fallback: dict[str, int] | None = None) -> set[str]:
    """The beat names this box should have: one per registered loop.

    With nothing registered, the `fallback` counts stand in under nameless keys — a database no
    worker has run against yet, or one whose registrations have been pruned.
    """
    want = {
        f"{owner}:{purpose}:{slot}"
        for owner, counts in worker_plans(db).items()
        for purpose, n in counts.items()
        for slot in range(1, max(1, n) + 1)
    }
    if want:
        return want
    return {f"{purpose}:{slot}" for purpose, n in (fallback or {}).items() for slot in range(1, max(1, n) + 1)}


def expected_loops(db: DB, fallback: dict[str, int] | None = None) -> dict[str, int]:
    """How many loops this box runs, summed over what its worker processes declared.

    Every process runs its own loops, so the counts add: a box split into per-purpose processes is
    expected to have both halves, and two processes on one slot are expected to have two of it. A
    registration that stopped being renewed is pruned like a beat, and a crash leaves one behind on
    purpose — its loops are still expected until the prune, which is how a dead process stays
    reportable. With nothing registered, `fallback` (the environment's counts) stands in.
    """
    out: dict[str, int] = {}
    for counts in worker_plans(db).values():
        for purpose, n in counts.items():
            out[purpose] = out.get(purpose, 0) + n
    return out or dict(fallback or {})


# `/proc/<pid>/stat` field 22 (`starttime`, clock ticks since boot) is index 19 after the `) `
_STAT_AFTER_COMM = 19


def _started(pid: int) -> str:
    with contextlib.suppress(OSError, IndexError):
        fields = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(") ", 1)[-1].split()
        return fields[_STAT_AFTER_COMM]
    return ""


def identity() -> str:
    """A name that says *which* worker: host, pid, and the moment the process started."""
    started = _started(os.getpid())
    return f"{socket.gethostname()}:{os.getpid()}" + (f":{started}" if started else "")


def owner_alive(claimed_by: str) -> bool:
    """False only when the process behind a claim is provably gone.

    The claim name is `<identity>:<purpose>:<slot>` and the identity is `host:pid[:starttime]`, so
    the fields are read from the right: a colon in the hostname cannot shift them, and any name
    that does not have exactly that shape counts as alive. A pid recycled by another process is
    caught by the start time.
    """
    parts = str(claimed_by).split(":")
    head = parts[:-2]
    if len(parts) < 4 or parts[-2] not in PURPOSES or not parts[-1].isdigit():
        return True
    if len(head) == 2:
        pid_s, started = head[1], ""
    elif len(head) == 3 and head[2].isdigit():
        pid_s, started = head[1], head[2]
    else:
        return True
    if not pid_s.isdigit():
        return True
    pid = int(pid_s)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True  # running under another uid, or the check itself is not permitted
    if started:
        real = _started(pid)
        if real and real != started:
            return False
    return True


@dataclass
class Worker:
    db: DB
    store: Store
    vm: VMClient | None = None
    submit_url: str = ""
    name: str = ""
    owner: str = ""
    purpose: str = field(kw_only=True)
    slot: int = 1
    types: tuple[str, ...] = ()
    sites: Sites = field(default_factory=Sites)
    log: Callable[[str], None] = log_none
    _preflight: dict | None = field(default=None, init=False)
    _served: dict[str, tuple[str, ...] | None] = field(default_factory=dict, init=False)
    _served_at: dict[str, float] = field(default_factory=dict, init=False)
    _busy: dict | None = field(default=None, init=False)
    _windows: dict[tuple[str, str], int] | None = field(default=None, init=False)
    _windows_at: float = field(default=0.0, init=False)
    _beats: int = field(default=0, init=False)
    _stop: bool = field(default=False, init=False)

    WINDOW_TTL_S = 300.0
    #: How long a successful `/models` answer is believed, per endpoint. The operator can change
    #: what a router serves between two dispatches, and a list that never expires would either
    #: keep dispatching into a 404 or keep refusing a model that came back.
    SERVED_TTL_S = 300.0
    #: How long a failed `/models` probe is believed, per endpoint. A failed probe holds its
    #: jobs for this long instead of re-probing every tick or dispatching runs that will fail:
    #: the backoff is explicit, so it does not depend on how slow the router happens to be.
    SERVED_FAILURE_TTL_S = 60.0
    #: How long one `/models` probe may take. A probe is a question, not a generation: it must
    #: not inherit the provider's completion timeout and stall a loop for half an hour.
    PROBE_TIMEOUT_S = 10.0
    HEARTBEAT_S = 15.0
    #: Hold reasons this process has already said, per purpose, and the lock over saying them:
    #: a reason two loops of one purpose would both say is one fact, said once — and one
    #: purpose's empty pass must not undo what another purpose said.
    _said: ClassVar[dict[str, set[str]]] = {}
    _said_lock: ClassVar[threading.Lock] = threading.Lock()

    def __post_init__(self) -> None:
        if not self.name:
            self.name = identity()
        if not self.owner:
            self.owner = identity()
        if self.purpose not in PURPOSES:
            raise ValueError(f"no worker purpose {self.purpose!r}; the purposes are {'/'.join(sorted(PURPOSES))}")
        if not self.types:
            self.types = PURPOSES[self.purpose]

    @property
    def beat_key(self) -> str:
        return HEARTBEAT_PREFIX + f"{self.owner}:{self.purpose}:{self.slot}"

    @property
    def claim_pattern(self) -> str:
        """A LIKE pattern for the claims this slot may take over: this host, this purpose, this slot.

        The name a loop claims with carries its pid and start time, so a restarted loop cannot find
        its own old claims by name; the slot is the part that survives. The host and purpose keep
        other slots and other boxes out, and `owner_alive` keeps a sibling process working the
        same slot out of what gets taken back. The host is LIKE-escaped so a `_` or `%` in it
        cannot widen the match.
        """
        host = socket.gethostname()
        for ch in ("\\", "%", "_"):
            host = host.replace(ch, "\\" + ch)
        return f"{host}:%:{self.purpose}:{self.slot}"

    # --- provider ---------------------------------------------------------

    def providers(self) -> Providers:
        return Providers.from_settings(self.db.setting("provider") or {})

    def provider(self) -> Provider:
        return self.providers().base_provider()

    @property
    def quiet_window(self) -> QuietWindow:
        """The dark period in force, from the operator's setting."""
        return QuietWindow.from_settings(self.db.setting("quiet_window"))

    def quiet_wait(self, url: str, quiet: QuietWindow) -> dict | None:
        """Put a job back for the hours this site is dark, or None when it may be asked.

        Checked here and again inside `repo.claim_site`, because this is the last thing before the
        ask and the ledger has to hold the line on its own: `not_before` is a scheduling hint that
        `jobs.finish` and `requeue_failed` both clear.
        """
        host = repo.site_host(url)
        at = repo.now()
        dark = quiet.wait_s(host, at) if host else 0.0
        if dark <= 0:
            return None
        return {
            "ok": True,
            "waiting": f"quiet window: {host} is dark until {quiet.label(at + dark)} ({_minutes(dark)})",
            "wait_s": dark + 1.0,
        }

    def llm(self, role: str | None = None) -> LLM:
        if role is None:
            return LLM(self.provider())
        resolved = self.providers().resolve(role)
        if not resolved.base_url or not resolved.model:
            raise ValueError(f"{role} has no configured provider")
        return LLM(resolved)

    def preflight(self, *, force: bool = False) -> dict:
        if self._preflight is None or force:
            res = self.providers().preflight()
            self._preflight = res.as_dict()
            self.db.set_setting("preflight", self._preflight)
            self.db.event("preflight", f"{self._preflight['ok']}: {self._preflight['reason']}")
        return self._preflight or {}

    def served_for(self, prov: Provider, *, force: bool = False) -> tuple[str, ...] | None:
        """Every model `prov`'s endpoint lists, or None when the probe did not answer.

        Cached per endpoint: a successful answer for SERVED_TTL_S, a failed one for
        SERVED_FAILURE_TTL_S. `None` is a different answer from an empty list — it means the
        question could not be put — and it holds its endpoint's jobs for the failure TTL rather
        than re-probing every tick or dispatching runs that will fail. A probe never raises:
        any failure to get a usable list is a failed probe, not a dead loop.
        """
        key = prov.base_url
        now = time.time()
        if not force and key in self._served:
            ttl = self.SERVED_TTL_S if self._served[key] is not None else self.SERVED_FAILURE_TTL_S
            if now - self._served_at.get(key, 0.0) < ttl:
                return self._served[key]
        got: tuple[str, ...] | None
        client = LLM(replace(prov, timeout_s=self.PROBE_TIMEOUT_S))
        try:
            got = tuple(str(d.get("id") or "") for d in client.list_model_details() if d.get("id"))
        except Exception as e:  # a probe that cannot be put is a failed probe
            self.log(f"served models at {key or '(no base_url)'}: {type(e).__name__}: {e}")
            got = None
        finally:
            client.close()
        self._served[key] = got
        self._served_at[key] = now
        return got

    def model_hold_for(self, role: str) -> str | None:
        """Why a job for `role` may not be claimed, or None when its model is served.

        Per job, not per queue: one role's missing model holds only that role's jobs, and
        each role is checked against the endpoint it will actually call (`for_role`, so a
        role with its own `base_url` is asked there, not at the default router). An
        unconfigured role, or provider settings the handler cannot read either, hold
        nothing — the handler parks those with the reason named. A failed probe holds
        the role for the failure TTL: dispatching into a router that will not answer
        only burns attempts and power.
        """
        try:
            prov = self.providers().resolve(role)
        except (ValueError, TypeError, AttributeError, KeyError, sqlite3.Error) as e:
            # Unusable provider settings, as in `run_window`: the handler reads the same settings and
            # parks with the reason named, so a gate that raised here would turn that into a crash.
            self.log(f"model hold: provider config unusable: {e}")
            return None
        if not prov.model or not prov.base_url:
            return None
        got = self.served_for(prov)
        if got is None:
            return f"the model router at {prov.base_url} did not answer /models, so {role}={prov.model} is held"
        if prov.model in got:
            return None
        served = ", ".join(sorted(got)) or "none"
        return f"the model router at {prov.base_url} serves {served}, not {role}={prov.model}"

    def model_gates(self) -> tuple[frozenset[str], set[str]]:
        """Ready job types the model gate holds right now, and the reasons why.

        The gate is a claim veto, and a veto needs a `/models` read — a question a router can
        answer slowly. It is asked here, before `claim` opens its write transaction, so a
        router that hangs never holds the database's lock, or the loops beside it. Only types
        the queue actually holds are probed, so an empty queue or a scrape-only loop asks
        nothing, and `served_for`'s per-endpoint cache keeps a backlog of held jobs to one
        probe per endpoint per TTL.
        """
        types = tuple(self.types)
        if not types:
            return frozenset(), set()
        rows = self.db.conn.execute(
            "select distinct type from jobs where state = 'ready' and (not_before is null or not_before <= ?) "
            "and type in (" + ",".join("?" for _ in types) + ")",
            (repo.now(), *types),
        ).fetchall()
        held: set[str] = set()
        reasons: set[str] = set()
        holds: dict[str, str | None] = {}
        for row in rows:
            type_ = str(row["type"])
            role = self._role_for_type(type_)
            if role is None:
                continue
            if role not in holds:
                holds[role] = self.model_hold_for(role) or self.window_hold_for(role)
            if holds[role]:
                held.add(type_)
                reasons.add(holds[role])
        return frozenset(held), reasons

    def window_hold_for(self, role: str) -> str | None:
        """Why a job for `role` may not be claimed on its provider's run window, or None.

        Agent work only: the window says when *that router* serves. A malformed window
        holds only this role's types, as `jobs.window_blocks` blocks rather than raises.
        """
        if self.purpose != "agent":
            return None
        try:
            window = self.providers().resolve(role).run_window
        except (ValueError, TypeError, AttributeError, KeyError, sqlite3.Error) as e:
            self.log(f"window hold: provider config unusable: {e}")
            return None
        if window is None:
            return None
        if isinstance(window, dict) and not window.get("start") and not window.get("end"):
            return None
        if not jobs.window_blocks(window, repo.now()):
            return None
        return f"run window: {role} waits for its provider's window {window!r}"

    @staticmethod
    def _role_for_type(type_: str) -> str | None:
        """The model role a job type calls, or None for work that calls no model."""
        if type_ == "metadata":
            return "translator"
        return translate_contract.JOB_ROLE.get(type_) if type_ in AGENT_TYPES else None

    def model_windows(self, *, force: bool = False) -> dict[tuple[str, str], int]:
        """(endpoint, model id) -> the window that endpoint says the model has.

        Keyed by endpoint too: the same model id on two routers can advertise
        different windows, and a role must be told its own router's number.
        """
        now = time.time()
        if not force and self._windows is not None and now - self._windows_at < self.WINDOW_TTL_S:
            return self._windows
        got: dict[tuple[str, str], int] = {}
        for definition in self.providers().definitions().values():
            if not definition.base_url:
                continue
            client = LLM(replace(definition, timeout_s=self.PROBE_TIMEOUT_S))
            try:
                for d in client.list_model_details():
                    mid = str(d.get("id") or "")
                    win = d.get("max_model_len") or d.get("context_length") or d.get("max_context_length")
                    if mid and win:
                        with contextlib.suppress(TypeError, ValueError):
                            got[(definition.base_url, mid)] = int(win)
            except LLModelError as e:
                self.log(f"model windows: {e.reason}")
            except OSError as e:
                self.log(f"model windows: {e}")
            finally:
                client.close()
        self._windows, self._windows_at = got, now
        return got

    # --- loop -------------------------------------------------------------

    def tick(self, *, max_jobs: int = 8) -> list[tuple[int, str]]:
        done: list[tuple[int, str]] = []
        # The model gate is per job type, resolved before the claim: a type whose role's model
        # is not served (or whose endpoint will not answer) is left `ready`, and the claim takes
        # the next type in order. The probes happen here rather than inside `claim`'s write
        # transaction, so a router that answers slowly never holds the database's lock. Only
        # types the queue actually holds are probed, so an empty queue or a scrape-only loop
        # asks nothing. Held reasons are said once per change, because an idle loop asks every
        # tick.
        held_types, held_seen = self.model_gates()
        for _ in range(max_jobs):
            if self._stop:
                break
            job = jobs.claim(self.db, self.name, self.types, held_types=held_types)
            if job is None:
                break
            self._busy = {"job": job.id, "type": job.type, "started_at": repo.now()}
            try:
                outcome = self.handle(job)
            except Exception as e:
                frames = "".join(traceback.format_exception(type(e), e, e.__traceback__))
                tail = frames[-1500:] if len(frames) > 1500 else frames
                self.db.event(
                    "worker",
                    f"job {job.id} {job.type} crashed: {type(e).__name__}: {e}\n{tail}",
                    job.novel_id,
                    job.chapter_id,
                )
                jobs.finish(self.db, job.id, ok=False, error=str(e), park=True)
                done.append((job.id, f"parked: {type(e).__name__}: {e}"))
                continue
            finally:
                self._busy = None
            ok = outcome.get("ok", True)
            park = bool(outcome.get("park"))
            said = outcome.get("waiting") or outcome.get("reason") or ("done" if ok else "failed")
            if outcome.get("closed"):
                done.append((job.id, outcome.get("status") or said))
            elif outcome.get("wait_s"):
                jobs.wait(
                    self.db,
                    job.id,
                    until=repo.now() + float(outcome["wait_s"]),
                    reason=said,
                )
            elif outcome.get("park"):
                jobs.park(self.db, job.id, str(outcome.get("reason") or ""))
            else:
                jobs.finish(self.db, job.id, ok=ok, error=outcome.get("reason"), park=park)
            done.append((job.id, outcome.get("status") or said))
        with Worker._said_lock:
            mine = Worker._said.setdefault(self.purpose, set())
            for reason in sorted(held_seen - mine):
                self.log(reason)
                self.db.event("worker", reason)
            mine.clear()
            mine.update(held_seen)
        return done

    def ask_to_stop(self, *_args) -> None:
        self._stop = True

    def schedule_polls(self) -> int:
        """Queue the next poll for every novel that is due one. Nothing else ever creates a poll.

        Only the scrape half does this: an agent loop has nowhere to run one, and a poll it queued
        would sit in the queue until a scrape loop turned up. The re-check is per novel under a
        write lock, because `jobs.enqueue`'s own dedup only looks at `ready` rows: a sibling loop
        that already claimed the poll is invisible to it, and two scrape loops reaching for the
        same novel in the same second is common enough to matter.
        """
        due = jobs.poll_due(self.db)
        if not due:
            return 0
        queued = 0
        with self.db.write_transaction():
            for row in due:
                held = self.db.conn.execute(
                    "select 1 from jobs where novel_id = ? and type = 'poll' and state in ('ready', 'claimed') limit 1",
                    (int(row["id"]),),
                ).fetchone()
                if held:
                    continue
                jobs.enqueue(self.db, "poll", novel_id=int(row["id"]))
                queued += 1
        return queued

    def heartbeat(self) -> None:
        """Say "this loop is alive, and this long ago" somewhere a page can read.

        Keyed by this loop's slot, so a restart writes over the beat of the loop it replaces.
        While a job is in hand the beat says so, because the loop itself cannot beat during one —
        the keeper thread beats for it.
        """
        beat: dict = {"at": repo.now(), "worker": self.name, "purpose": self.purpose}
        busy = self._busy
        if busy:
            beat["job"] = busy["job"]
            beat["busy_s"] = repo.now() - float(busy["started_at"])
        self.db.set_setting(self.beat_key, beat)
        self._beats += 1
        if self._beats % PRUNE_EVERY_BEATS == 1:
            prune_heartbeats(self.db)

    def _renew_lease(self) -> None:
        """One renewal: the claims this loop holds, and its heartbeat while a job is in hand.

        The heartbeat is only the keeper's when a job is in hand: an idle loop beats for itself,
        and a beat from the keeper during idle would say nothing about the loop's own progress.
        """
        jobs.renew_claims(self.db, self.name)
        if self._busy is not None:
            self.heartbeat()

    def _keep_claims(self, stale_s: float, stop: threading.Event) -> None:
        """Renew this loop's claims and heartbeat while a job runs.

        `release_stale` cannot tell a dead worker from a slow one, and a visit or an agent run
        can outlast it. Renewing is what makes a second loop safe to run beside this one. A
        renewal that starts failing is said once, not swallowed: it is the one thing that lets a
        second loop hand a live job to someone else.
        """
        every = min(self.HEARTBEAT_S, max(1.0, stale_s / 4))
        failed = False
        while not stop.wait(every):
            try:
                self._renew_lease()
            except Exception as e:
                if not failed:
                    failed = True
                    with contextlib.suppress(Exception):
                        self.db.event("worker", f"{self.name}: lease renewal is failing: {e}")
            else:
                failed = False

    def run(self, *, once: bool = False, idle_s: float = 2.0, stale_s: float = 600.0) -> None:
        # stale_s is a floor under the renewal period, not a job-length estimate: while a job is
        # in hand the keeper renews its claim every HEARTBEAT_S, so a claim this old belongs to
        # a loop that is gone, and waiting hours to give the job back only stalls the queue.
        # A restarted loop reclaims its slot's old claims at once — but only those whose owner
        # process is gone, so a sibling worker process on the same slot keeps what it is working.
        mine = jobs.release_slot_claims(self.db, self.claim_pattern, alive=owner_alive)
        if mine:
            self.db.event("worker", f"{self.name}: took back {mine} job(s) whose owner process is gone")
        if self.purpose == "scrape":
            # Failed dispatches from before this restart (e.g. a shutdown that took the
            # submit listener with it) are the only scrape work `claim` can never see again.
            requeued = jobs.requeue_failed_scrapes(self.db)
            if requeued:
                self.db.event("worker", f"{self.name}: took back {requeued} failed scrape/poll job(s) from the queue")
        self.heartbeat()
        stop = threading.Event()
        keeper = threading.Thread(target=self._keep_claims, args=(stale_s, stop), name=f"armarium-{self.name}-lease", daemon=True)
        keeper.start()
        try:
            beat = time.monotonic()
            swept: float | None = None
            reaped: float | None = None
            while not self._stop:
                jobs.release_stale(self.db, stale_s)
                if self.purpose == "scrape":
                    self.schedule_polls()
                self.sync_adapters()
                got = self.tick()
                if swept is None or time.monotonic() - swept >= PRUNE_EVERY_S:
                    self.db.prune_history()
                    swept = time.monotonic()
                if reaped is None or time.monotonic() - reaped >= REAP_EVERY_S:
                    drain.reap(self.db)
                    reaped = time.monotonic()
                if time.monotonic() - beat >= self.HEARTBEAT_S:
                    self.heartbeat()
                    beat = time.monotonic()
                if once:
                    return
                if not got:
                    until = time.monotonic() + idle_s
                    while not self._stop and time.monotonic() < until:
                        time.sleep(0.2)
        finally:
            stop.set()
            keeper.join(timeout=5.0)
            # A loop that stops cleanly is not a dead loop: take its beat with it, so the doctor
            # and the panel do not spend two minutes reporting a process that left on purpose.
            self.db.write("delete from settings where key = ?", (self.beat_key,))
        self.db.event("worker", f"{self.name}: stopped on request")

    # --- handlers ---------------------------------------------------------

    def handle(self, job: Job) -> dict:
        novel = repo.get_novel(self.db, job.novel_id) if job.novel_id is not None else None
        if novel is not None and novel["archived"]:
            return {
                "ok": False,
                "park": True,
                "reason": f"{jobs.ARCHIVED_PREFIX} novel {job.novel_id} is archived: un-archive it to run this",
            }
        if job.type in ("poll", "scrape"):
            host = repo.site_host(self.scrape_url(job, novel))
            if host and not self.sites.take(host):
                return {
                    "ok": True,
                    "waiting": f"{host}: another loop is already fetching it, and one site gets one ask at a time",
                    "wait_s": RETRY_S,
                }
            try:
                handler = self.handle_poll if job.type == "poll" else self.handle_scrape
                return handler(job, novel)
            finally:
                if host:
                    self.sites.release(host)
        if job.type == "metadata":
            return self.handle_metadata(job)
        if job.type in ("adapter_draft", "adapter_review"):
            return self.handle_adapter(job)
        if job.chapter_id is None or job.novel_id is None:
            return {"ok": False, "reason": "job has no chapter"}
        role = role_for(job)
        if role not in translate_contract.ROLE_OUTPUTS:
            return {
                "ok": False,
                "reason": f"no agent role for job type {job.type!r}",
                "park": True,
            }
        return self.handle_agent(job)

    def router_resolver(self, host: str, port: int):
        """Resolve the router, or refuse the dispatch."""
        return socket.getaddrinfo(host, port)

    def dispatch_provider(self, role: str) -> dict:
        """The provider settings as the *guest* needs them: resolved per role, and carrying the model's own numbers.

        Only the resolved endpoint and the global agent bounds travel: the guest trusts
        this dict, so a role's provider must be fully resolved here, not re-derived there.
        """
        settings = dict(self.db.setting("provider") or {})
        resolved = self.providers().resolve(role)
        if not resolved.base_url or not resolved.model:
            raise ValueError(f"{role} has no configured provider")
        learned = self.model_windows().get((resolved.base_url, resolved.model)) or 0
        out: dict[str, Any] = {
            "base_url": resolved.base_url,
            "model": resolved.model,
        }
        if resolved.context_window or learned:
            out["context_window"] = int(resolved.context_window or learned)
        if resolved.max_output_tokens:
            out["max_output_tokens"] = int(resolved.max_output_tokens)
        for key in ("agent_concurrency", "agent_timeout_s", "agent_redispatch"):
            if settings.get(key) is not None:
                out[key] = settings[key]
        return out

    def handle_metadata(self, job: Job) -> dict:
        """Translate one novel's metadata with the translator model, in this process."""
        if job.novel_id is None:
            return {"ok": False, "reason": "metadata job has no novel"}
        novel = repo.get_novel(self.db, int(job.novel_id))
        if novel is not None and str(novel["state"]) in jobs.POLL_HELD_STATES:
            # Claimed before the hold landed: wait, do not spend a model call on a held book.
            self.db.event("metadata", f"metadata skipped ({novel['state']})", job.novel_id)
            return {"ok": False, "wait_s": RETRY_S, "reason": f"novel is {novel['state']}"}
        try:
            client = self.llm("translator")
        except sqlite3.Error as e:
            return {"ok": False, "wait_s": RETRY_S, "reason": f"metadata database: {e}"}
        except (ValueError, TypeError, AttributeError, KeyError) as e:
            # Unusable provider settings are the operator's to fix, not a
            # transient fault: park with the reason named, not a crash log.
            return {"ok": False, "park": True, "reason": f"metadata provider config: {e}"}
        try:
            try:
                return metadata.run(self.db, self.store, client, int(job.novel_id), force=bool(job.payload.get("force")))
            finally:
                client.close()
        except LLModelError as e:
            if e.retryable:
                return {"ok": False, "wait_s": RETRY_S, "reason": f"metadata: {e.reason}"}
            return {"ok": False, "park": True, "reason": f"metadata: {e.reason}"}
        except metadata.MetadataError as e:
            return {"ok": False, "park": True, "reason": f"metadata: {e}"}
        except sqlite3.Error as e:
            return {"ok": False, "wait_s": RETRY_S, "reason": f"metadata database: {e}"}
        except OSError as e:
            return {"ok": False, "wait_s": RETRY_S, "reason": f"metadata library: {e}"}

    def handle_agent(self, job: Job) -> dict:
        """Dispatch one chapter-role to the agent runner in the guest."""
        if job.novel_id is not None:
            novel = repo.get_novel(self.db, int(job.novel_id))
            if novel is not None and str(novel["state"]) in jobs.POLL_HELD_STATES:
                # Claimed before the hold landed: wait, do not dispatch a new run on a held book.
                self.db.event("agent", f"agent skipped ({novel['state']})", job.novel_id, job.chapter_id)
                return {"ok": False, "wait_s": RETRY_S, "reason": f"novel is {novel['state']}"}
        if self.vm is None:
            return {"ok": False, "wait_s": RETRY_S, "reason": "no scraper VM configured"}
        if not self.submit_url:
            return {"ok": False, "reason": "no submit url: the guest has nowhere to return the result"}
        role = role_for(job)
        try:
            provider = self.dispatch_provider(role)
        except (ValueError, TypeError, AttributeError, KeyError) as e:
            return {"ok": False, "park": True, "reason": f"{role} provider config: {e}"}
        try:
            tools = agent_config.tools(role)
            job_spec = agent_loop.build_job(
                self.db,
                self.store,
                role=role,
                novel_id=int(job.novel_id),
                chapter_id=int(job.chapter_id),
                provider=provider,
            )
        except (agent_config.RoleConfig, translate_contract.Contract) as e:
            return {"ok": False, "reason": str(e), "park": True}
        except OSError as e:
            return {"ok": False, "wait_s": RETRY_S, "reason": f"library: {e}"}
        in_flight = repo.latest_agent_run(self.db, int(job.chapter_id), role)
        verdict = self.silent_run_guard(job, role, in_flight, subject=f"chapter {job.chapter_id}")
        if verdict is not None:
            return verdict
        return agent_dispatch.dispatch(
            self.db,
            self.store,
            self.vm,
            job=job_spec,
            provider=provider,
            submit_url=self.submit_url,
            tools=tools,
            queue_job_id=job.id,
            resolver=self.router_resolver,
        )

    def silent_run_guard(self, job: Job, role: str, in_flight: dict | None, *, subject: str) -> dict | None:
        """Wait, re-dispatch, close, or stop: what the newest run of this chapter+role owes the queue."""
        if in_flight is not None and str(in_flight["state"]) == "done" and int(in_flight.get("queue_job_id") or 0) == int(job.id):
            # This very row dispatched the run that answered it, and the loop that sent it died before
            # it could close the row — an update, an OOM. The answer was applied when the guest
            # posted, so the chapter is done and dispatching again would only translate it twice.
            return {"ok": True, "status": f"{role}: run {str(in_flight['job_id'])[:12]} already answered this job"}
        if in_flight is None or in_flight["state"] != "dispatched":
            return None
        settings = dict(self.db.setting("provider") or {})
        try:
            limit = float(settings.get("agent_timeout_s") or 0) or float(translate_contract.DEFAULT_TIMEOUT_S)
        except TypeError, ValueError:
            limit = float(translate_contract.DEFAULT_TIMEOUT_S)
        age = time.time() - float(in_flight["dispatched_at"] or 0)
        if age < limit:
            return {
                "ok": True,
                "wait_s": RETRY_S,
                "waiting": (f"{role} run {str(in_flight['job_id'])[:12]} is still in the box ({age:.0f}s of {limit:.0f}s) for {subject}"),
            }
        again = translate_contract.redispatches(settings)
        # `claim` reports the incremented count, so the runs already spent are one fewer.
        previous = max(0, job.attempts - 1)
        if previous > again:
            said = (
                f"{role} run {str(in_flight['job_id'])[:12]} answered nothing for {age:.0f}s, "
                f"and {again} re-dispatch{'es' if again != 1 else ''} before this one"
            )
            repo.finish_agent_run(self.db, str(in_flight["job_id"]), state="timeout", reason=said)
            self.db.event("agent", f"{said}: parked", job.novel_id, job.chapter_id)
            return {"ok": False, "park": True, "reason": said}
        self.db.event(
            "agent",
            f"{role} run {str(in_flight['job_id'])[:12]} silent for {age:.0f}s; dispatching again ({previous} of {again})",
            job.novel_id,
            job.chapter_id,
        )
        return None

    def handle_adapter(self, job: Job) -> dict:
        """Draft or review a site adapter in the guest. See `app/adapter_loop.py`."""
        if self.vm is None:
            return {"ok": False, "wait_s": RETRY_S, "reason": "no scraper VM configured"}
        if not self.submit_url:
            return {"ok": False, "reason": "no submit url: the guest has nowhere to return the result"}
        payload = dict(job.payload or {})
        url = str(payload.get("url") or "")
        site_id = str(payload.get("site_id") or "")
        novel_id = int(job.novel_id or 0)
        if not url or not site_id or not novel_id:
            return {"ok": False, "park": True, "reason": "adapter job is missing url, site_id or novel"}
        # An evidence walk renders the site's pages, so it is an ask to that site like any other
        # and the dark period covers it. It claims no pace slot: the walk has its own budget, and
        # taking the ledger's slot would serialise it against the scrape loop for the same host.
        dark = self.quiet_wait(url, self.quiet_window)
        if dark:
            return dark
        role = role_for(job)
        try:
            provider = self.dispatch_provider(role)
        except (ValueError, TypeError, AttributeError, KeyError) as e:
            return {"ok": False, "park": True, "reason": f"{role} provider config: {e}"}
        in_flight = repo.latest_agent_run_for_novel(self.db, novel_id, role)
        verdict = self.silent_run_guard(job, role, in_flight, subject=f"adapter {site_id}")
        if verdict is not None:
            return verdict
        try:
            spec = adapter_loop.build_adapter_job(
                self.db,
                self.store,
                self.vm,
                role=role,
                queue_job_id=int(job.id or 0),
                novel_id=novel_id,
                url=url,
                site_id=site_id,
                payload=payload,
            )
        except adapter_loop.Pipeline as e:
            adapter_loop.park(
                self.db,
                novel_id,
                rounds=int(payload.get("round") or 1),
                findings=[],
                site_id=site_id,
                reason=str(e),
            )
            return {"ok": False, "park": True, "reason": str(e)}
        except OSError as e:
            return {"ok": False, "wait_s": RETRY_S, "reason": f"adapter job files: {e}"}
        return agent_dispatch.dispatch(
            self.db,
            self.store,
            self.vm,
            job=spec,
            provider=provider,
            submit_url=self.submit_url,
            tools=agent_config.tools(role),
            queue_job_id=job.id,
            resolver=self.router_resolver,
        )

    def handle_poll(self, job: Job, novel: dict | None = None) -> dict:
        if job.novel_id is None:
            return {"ok": False, "reason": "poll job has no novel"}
        novel = repo.get_novel(self.db, int(job.novel_id)) if novel is None else novel
        if novel is None:
            return {"ok": False, "reason": "no such novel"}
        if novel["complete"]:
            self.db.event("poll", f"{novel['title']}: 已完结, not re-polled", job.novel_id)
            return {"ok": True, "status": "skipped (completed)"}
        if str(novel["state"]) in jobs.POLL_HELD_STATES:
            # Queued before the state changed: `poll_due` would not queue it now, so finish it
            # rather than probe a novel that is being drafted, held, or waiting on a person.
            self.db.event("poll", f"{novel['title']}: poll skipped ({novel['state']})", job.novel_id)
            return {"ok": True, "status": f"skipped ({novel['state']})"}
        # One adapter for both gates: the job's named adapter when it carries one, else the
        # novel's. Checking the novel here and the job below would let a payload adapter that
        # is out of service wait forever instead of finishing.
        site_id = self.adapter_for(job, novel)
        if site_id:
            row = repo.adapter_row(self.db, site_id)
            if row is None:
                self.db.event("poll", f"{novel['title']}: poll skipped (no adapter {site_id})", job.novel_id)
                return {"ok": True, "status": f"skipped (no adapter {site_id})"}
            if str(row["state"]) != "active":
                self.db.event("poll", f"{novel['title']}: poll skipped (adapter {row['state']})", job.novel_id)
                return {"ok": True, "status": f"skipped (adapter {row['state']})"}
        if self.vm is None:
            return {"ok": False, "wait_s": RETRY_S, "reason": "no scraper VM configured"}
        url = self.scrape_url(job, novel)
        not_ready = self.guest_is_ready_for(site_id, url)
        if not_ready:
            self.db.event("poll", f"poll waits: {not_ready}", job.novel_id)
            return {"ok": False, "wait_s": RETRY_S, "reason": not_ready}
        paced = self.pace(job, url)
        if paced:
            return paced
        try:
            probe = self.vm.probe(url)
        except VMError as e:
            self.db.event("poll", f"probe failed: {e.reason}", job.novel_id)
            if e.status == 409:
                repo.set_novel_state(self.db, int(job.novel_id), "blocked", error=e.reason)
                return {"ok": False, "park": True, "reason": f"poll probe: {e.reason}"}
            if _vm_transient(e.status):
                return _scrape_retry(job, f"poll probe: {e.reason}")
            return {"ok": False, "park": True, "reason": f"poll probe: {e.reason}"}
        # Stamped only once the site was actually asked: a probe that never landed must not spend
        # this novel's whole poll window. Which source fields a poll probe has recorded is
        # `poll_meta_recorded` (a bitmask over POLL_META_BITS), not `last_poll`: ingest stamps
        # `last_poll` too, so a novel scraped before its first poll would never have its fields
        # recorded. Each field is recorded once, when a probe first yields it — a status-only
        # probe records nothing, and a probe that misses a field leaves it for a later one.
        recorded = int(novel["poll_meta_recorded"] or 0)
        self.db.write("update novels set last_poll = ? where id = ?", (repo.now(), job.novel_id))
        # Blank is not a yield: `coalesce` only protects against None, so an
        # empty status or field would overwrite what is stored and spend its bit.
        raw_status = probe.get("status")
        status = raw_status.strip() if isinstance(raw_status, str) and raw_status.strip() else None
        now_complete = repo.is_completed(status, probe.get("complete"))
        # A poll's job is new chapters, and metadata is not one of them: stored
        # translations are done, and new chapter titles arrive via the ingest the
        # dispatch causes. A changed synopsis waits for the operator's redo. The
        # source fields are recorded per field, first yield wins — a later probe
        # that fails to extract one must not wipe what an earlier one found, and
        # one that finds a field earlier probes missed still records it. Completion
        # is the exception: a book that finishes between polls still has to be
        # marked, or it would be polled for ever.
        fresh = {
            field: probe.get(field).strip()
            for field in POLL_META_BITS
            if isinstance(probe.get(field), str) and probe.get(field).strip() and not recorded & POLL_META_BITS[field]
        }
        if fresh:
            repo.set_novel_meta(self.db, int(job.novel_id), status=status, **fresh)
            self.db.write(
                "update novels set poll_meta_recorded = ? where id = ?",
                (recorded | sum(POLL_META_BITS[field] for field in fresh), job.novel_id),
            )
        if now_complete:
            repo.set_novel_meta(
                self.db,
                int(job.novel_id),
                status=status,
                complete=True,
            )
        # Missing means no stored text, not merely past the highest number: a visit
        # that stopped short left middle chapters un-fetched, and a poll that only
        # looks past the max would never pick them up.
        stored = stored_numbers(self.db, int(job.novel_id))
        latest = max(stored, default=0)
        new = [
            int(c["number"])
            for c in probe.get("chapters") or []
            if isinstance(c.get("number"), int) and int(c["number"]) not in stored and c.get("kind") == "chapter"
        ]
        if not new:
            self.db.event("poll", f"no new chapters (latest {latest})", job.novel_id)
            if now_complete:
                repo.set_novel_state(self.db, int(job.novel_id), "up-to-date", progress="完结, nothing new")
            return {"ok": True, "status": f"no new chapters (latest {latest})"}
        self.db.event("poll", f"{len(new)} new chapter(s): {new[:10]}", job.novel_id)
        repo.set_novel_state(self.db, int(job.novel_id), "scraping", progress=f"poll: {len(new)} new")
        return self.dispatch(job, novel, mode="chapter", note="poll", chapters=new)

    def pace_gap(self) -> int:
        """The bound in force right now, in seconds. 0 means the operator turned pacing off."""
        return int(self.db.setting("site_request_gap_s") or 0)

    def pace(self, job: Job, url: str) -> dict | None:
        """Take this site's slot for `site_request_gap_s`, in one transaction, so two workers
        cannot both see it free and both ask. The claim is the ledger's stamp: this job is what
        the site was asked for, whether or not the ask that follows ever leaves."""
        gap_s = self.pace_gap()
        quiet = self.quiet_window
        host = repo.site_host(url)
        if not host:
            return None
        # Before the claim, so a site in its window is refused without being told it is owed
        # something: the ask never left, and the slot it would have spent is still there for the
        # first loop after the window opens.
        dark = self.quiet_wait(url, quiet)
        if dark:
            return dark
        if gap_s <= 0:
            return None
        wait_s = repo.claim_site(self.db, host, gap_s, job_id=job.id, quiet=quiet)
        if wait_s <= 0:
            return None
        return {
            "ok": True,
            "waiting": f"site pace: {host} may be asked again in {_minutes(wait_s)}",
            "wait_s": wait_s + 1.0,
        }

    def adapter_for(self, job: Job, novel) -> str | None:
        """The adapter this job must run, one expression for the whole worker."""
        site_id = job.payload.get("adapter") or job.payload.get("adapter_id")
        if not site_id and novel is not None:
            site_id = novel["adapter_id"]
        return repo.site_id_of(site_id)

    def guest_is_ready_for(self, site_id: str | None, url: str = "") -> str | None:
        """Why this scrape cannot run on the box yet, or None if it can."""
        site_id = repo.site_id_of(site_id)
        if site_id:
            row = repo.adapter_row(self.db, site_id)
            if row is not None and str(row["state"]) != "active":
                # The guest keeps whatever it was last pushed, so the table is what stops the work.
                return f"{site_id}'s adapter {row['adapter_version']} is {row['state']}: nothing is scraped"
        if self.vm is None:
            return None
        try:
            health = self.vm.healthz()
        except VMError as e:
            return f"the scraper VM did not answer: {e.reason}"
        loaded = dict(health.get("adapter_digests") or {})
        if site_id and self.store is not None and site_id not in loaded:
            pushed = (self.sync_adapters() or {}).get("pushed") or []
            if site_id not in pushed:
                return f"{site_id} is not loaded in the scraper VM and pushing it did not take"
        return None

    def scrape_url(self, job: Job, novel: dict | None = None) -> str:
        """The URL this scrape job will ask for — the same expression `dispatch()` sends."""
        if novel is None and job.novel_id:
            novel = repo.get_novel(self.db, int(job.novel_id))
        return str(job.payload.get("url") or (novel["url"] if novel else "") or "")

    def dispatch(
        self, job: Job, novel: dict | None = None, *, mode: str = "bulk", note: str = "", chapters: list[int] | None = None
    ) -> dict:
        if novel is None and job.novel_id:
            novel = repo.get_novel(self.db, int(job.novel_id))
        url = job.payload.get("url") or (novel["url"] if novel else "")
        if not url:
            return {"ok": False, "reason": "job has no url"}
        mode = str(job.payload.get("mode") or mode)
        try:
            out = self.vm.dispatch_scrape(
                novel_id=int(job.novel_id),
                url=url,
                adapter=self.adapter_for(job, novel),
                mode=mode,
                chapters=chapters,
                limit=int(self.db.setting("scrape_batch") or 0) or None,
                budget_s=int(self.db.setting("scrape_visit_budget_s") or 0) or None,
                submit_to=self.submit_url,
            )
        except VMError as e:
            self.db.event("scrape", f"{note or mode} dispatch failed: {e.reason}", job.novel_id)
            if e.status in (400, 401, 422) and repo.release_site_wait(self.db, str(url)):
                self.db.event(
                    "scrape",
                    f"{repo.site_host(str(url))} was not asked: the box refused before it left, "
                    "so its place in the pace queue is given back",
                    job.novel_id,
                )
            if e.status == 409:
                repo.set_novel_state(self.db, int(job.novel_id), "blocked", error=e.reason)
            if _vm_transient(e.status):
                return _scrape_retry(job, f"dispatch: {e.reason}")
            return {"ok": False, "reason": f"dispatch: {e.reason}", "park": True}
        if out.get("submitted"):
            return {
                "ok": True,
                "status": f"{note or mode}: submitted {out.get('chapters')} chapter(s)",
                "reason": None,
            }
        status = out.get("status")
        # Only a real HTTP status from the guest's post home can be transient; a reply without
        # one (or with a non-int) is not a guest/submit 5xx and must not be re-claimed.
        if type(status) is int and _vm_transient(status):
            return _scrape_retry(job, f"VM did not submit (status {status})")
        return {"ok": False, "park": True, "reason": f"VM did not submit (status {status})"}

    def sync_adapters(self) -> dict | None:
        """Push every active adapter the guest is missing or holding stale."""
        if self.vm is None or self.store is None:
            return None
        try:
            return adapters_runtime.sync_to_vm(self.vm, self.db, self.store)
        except VMError as e:
            self.db.event("adapter", f"sync skipped: {e.reason}", novel_id=None)
            return None

    def handle_scrape(self, job: Job, novel: dict | None = None) -> dict:
        if self.vm is None:
            return {"ok": False, "wait_s": RETRY_S, "reason": "no scraper VM configured"}
        if job.novel_id is None:
            return {"ok": False, "reason": "scrape job has no novel"}
        # Re-read, never trust the snapshot `handle` fetched: a pause landing between
        # the claim and this check must hold the scrape, like `handle_agent` and
        # `handle_metadata` re-read theirs.
        novel = repo.get_novel(self.db, int(job.novel_id))
        if novel is not None and str(novel["state"]) in jobs.SCRAPE_HELD_STATES:
            # Claimed before the hold landed: wait, and do not reset the state to `scraping`.
            # `blocked` is not held here: the retried scrape is how the block clears.
            self.db.event("scrape", f"scrape skipped ({novel['state']})", job.novel_id)
            return {"ok": False, "wait_s": RETRY_S, "reason": f"novel is {novel['state']}"}
        url = self.scrape_url(job, novel)
        not_ready = self.guest_is_ready_for(self.adapter_for(job, novel), url)
        if not_ready:
            self.db.event("adapter", f"scrape waits: {not_ready}", job.novel_id)
            return {"ok": False, "wait_s": RETRY_S, "reason": not_ready}
        paced = self.pace(job, url)
        if paced:
            return paced
        # Re-check what is already stored at dispatch time: a follow-up's chapter
        # list was computed when the previous visit submitted, and an intervening
        # visit may have fetched some of it since. Dispatching the stale list
        # re-reads chapters that already have their text.
        novel_id = int(job.novel_id)
        rows = [
            int(r["number"])
            for r in self.db.conn.execute(
                "select number from chapters where novel_id = ? and number is not null order by number", (novel_id,)
            )
        ]
        stored = stored_numbers(self.db, novel_id)
        wanted = job.payload.get("chapters")
        if isinstance(wanted, list):
            wanted = [n for n in dict.fromkeys(wanted) if isinstance(n, int) and not isinstance(n, bool) and n not in stored]
            if not wanted:
                return self._already_stored(job, url)
        elif str(job.payload.get("mode") or "bulk") in ("chapters", "chapter"):
            if rows:
                wanted = [n for n in rows if n not in stored]
                if not wanted:
                    return self._already_stored(job, url)
        elif rows and all(n in stored for n in rows):
            return self._already_stored(job, url)
        repo.set_novel_state(self.db, novel_id, "scraping")
        return self.dispatch(job, novel, chapters=wanted)

    def _already_stored(self, job: Job, url: str) -> dict:
        """Nothing to fetch: the site was paced but not asked, so give the slot back."""
        repo.release_site_wait(self.db, url)
        self.db.event("scrape", "all chapters already have their text; nothing dispatched", job.novel_id)
        return {"ok": True, "status": "already stored: nothing to fetch"}


def _vm_transient(status: int | None) -> bool:
    """A guest/submit failure worth re-claiming: no answer at all, or a 5xx/429."""
    return status is None or status == 429 or status >= 500


def _scrape_retry(job: Job, reason: str) -> dict:
    """Wait out a transient scrape failure, bounded by attempts, then park it."""
    if job.attempts < jobs.SCRAPE_MAX_ATTEMPTS:
        return {"ok": False, "wait_s": RETRY_S, "reason": reason}
    return {"ok": False, "park": True, "reason": f"{reason} (after {job.attempts} attempts)"}


def _minutes(seconds: float) -> str:
    """`52m 6s`, because a wait nobody can read is a wait nobody trusts."""
    s = max(0, int(seconds))
    return f"{s // 60}m {s % 60}s" if s < 86400 else f"{s / 3600:.1f}h"


def role_for(job: Job) -> str:
    return translate_contract.JOB_ROLE.get(job.type, job.type)


def stored_numbers(db: DB, novel_id: int) -> set[int]:
    """Chapter numbers that already have stored text (a revision), not just a row."""
    return {
        int(r["number"])
        for r in db.conn.execute(
            "select number from chapters where novel_id = ? and number is not null and current_revision is not null",
            (novel_id,),
        )
    }
