"""Job worker. One process, nothing privileged; concurrency is a setting.

The provider is re-read from settings for every model call batch, so switching the
translation endpoint in the Settings view takes effect without a redeploy. Every chapter role is
a `pi` run inside the scraper VM, so the app never calls the model on a chapter job: it resolves
the router, learns each model's own window, and pushes both to the box, which is the only
component with a route to the router and to a novel site. `preflight()` remains the gate the
doctor and the Settings view use; `model_windows()` is the cheap half, safe to consult on a
dispatch.
"""

from __future__ import annotations

import contextlib
import os
import signal
import socket
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from app import (
    adapter_loop,
    adapters_runtime,
    agent_config,
    agent_dispatch,
    agent_loop,
    jobs,
    repo,
    scrape_contract,
    translate_contract,
)
from app.db import DB
from app.jobs import Job
from app.llm import LLM, LLModelError, Provider
from app.store import Store
from app.vm_client import VMClient, VMError

log_none: Callable[[str], None] = lambda _m: None  # noqa: E731

#: the fields of `/proc/<pid>/stat` after `) `, which is where the readable part of the line starts
_STAT_AFTER_COMM = 19  # index 19 here is field 22 of the line: `starttime`, clock ticks since boot


def identity() -> str:
    """A name that says *which* worker: host, pid, and the moment the process started.

    The start time is not decoration. Pids get reused, and `host:pid` alone would let a fresh process
    release jobs that a *different, still running* worker holds — which runs one chapter twice and
    bills it twice. `/proc` is Linux, which is where this runs; where it cannot be read the name is
    still unique enough to be worth reading in the queue.
    """
    started = ""
    with contextlib.suppress(OSError, IndexError):
        fields = Path("/proc/self/stat").read_text(encoding="utf-8").rsplit(") ", 1)[-1].split()
        started = fields[_STAT_AFTER_COMM]
    return f"{socket.gethostname()}:{os.getpid()}" + (f":{started}" if started else "")


@dataclass
class Worker:
    db: DB
    store: Store
    vm: VMClient | None = None
    submit_url: str = ""
    #: who holds a claim. Empty means "this process": host, pid and start time, so a claim says which
    #: worker wrote it and a restarted worker can find and release its own rows (see
    #: `jobs.release_claims_by`). A constant `"worker"` cannot do either, and two workers on one host
    #: with the same name make a released job indistinguishable from a stolen one.
    name: str = ""
    #: where installed adapters live; empty means var/adapters (app.adapters_runtime)
    adapter_dir: str = ""
    # A job type missing here is a job that is never run, and `fix` used to be missing: a reviewer's
    # blocking finding queued a fixer that nothing claimed, on the agent path and in the chat path's
    # re-queue after a glossary rename alike. The queue looked busy, the chapter waited for a worker
    # that would never ask for the row, and nothing failed loudly enough to notice.
    # A job type missing here is a job nothing ever runs, which is how a queued `fix` sat claimed by
    # nobody for a release. `library` is the librarian pass a final chapter queues for itself.
    types: tuple[str, ...] = (
        "scrape",
        "translate",
        "review",
        "fix",
        "library",
        "poll",
        # The adapter pipeline. A job type in `jobs.TYPES` that no worker claims is a queue row that
        # sits there looking queued forever, which is the bug this list has caused twice.
        "adapter_draft",
        "adapter_review",
    )
    log: Callable[[str], None] = log_none
    _preflight: dict | None = field(default=None, init=False)
    _windows: dict[str, int] | None = field(default=None, init=False)
    _windows_at: float = field(default=0.0, init=False)
    _stop: bool = field(default=False, init=False)

    #: how often the router is asked for its models' own windows (a GET /models, no completion)
    WINDOW_TTL_S = 300.0
    #: how often the loop says "still here" in a place the UI can read (see `heartbeat`)
    HEARTBEAT_S = 15.0

    def __post_init__(self) -> None:
        if not self.name:
            self.name = identity()

    # --- provider ---------------------------------------------------------

    def provider(self) -> Provider:
        return Provider.from_settings(self.db.setting("provider") or {})

    def llm(self) -> LLM:
        return LLM(self.provider())

    def preflight(self, *, force: bool = False) -> dict:
        if self._preflight is None or force:
            res = self.llm().preflight()
            self._preflight = res.as_dict()
            self.db.set_setting("preflight", self._preflight)
            self.db.event("preflight", f"{self._preflight['ok']}: {self._preflight['reason']}")
        return self._preflight or {}

    def model_windows(self, *, force: bool = False) -> dict[str, int]:
        """model id -> the window the router says that model has, from its own `/models` answer.

        This is not `preflight()`. Preflight answers "may a model job run here" and it costs a
        completion, so it stays the operator's gate and the doctor's; this answers "what number should
        the guest be told to ask for", and it has to be cheap enough to consult on a dispatch.
        Every `pi` run needs it: pi defaults a model to a 128 000 window and 16 384 output tokens
        *shared with reasoning*, and a run cut off inside its own thinking returns no files at all.
        Nothing here caps anything — it is the router's own number sent instead of pi's guess.

        An empty answer is not a failure: the guest falls back to `ARMARIUM_PI_CONTEXT` and the doctor
        reports the router as unreachable. A worker that could not ask is not a reason to stall a queue.
        """
        now = time.time()
        if not force and self._windows is not None and now - self._windows_at < self.WINDOW_TTL_S:
            return self._windows
        got: dict[str, int] = {}
        try:
            for d in self.llm().list_model_details():
                mid = str(d.get("id") or "")
                win = d.get("max_model_len") or d.get("context_length") or d.get("max_context_length")
                if mid and win:
                    with contextlib.suppress(TypeError, ValueError):
                        got[mid] = int(win)
        except LLModelError as e:  # a router that will not answer is the doctor's news, not this call's
            self.log(f"model windows: {e.reason}")
        except OSError as e:  # dns/unreachable
            self.log(f"model windows: {e}")
        self._windows, self._windows_at = got, now
        return got

    # --- loop -------------------------------------------------------------

    def tick(self, *, max_jobs: int = 8) -> list[tuple[int, str]]:
        done: list[tuple[int, str]] = []
        provider = self.provider()
        for _ in range(max_jobs):
            job = jobs.claim(self.db, self.name, self.types, window=provider.run_window)
            if job is None:
                break
            try:
                outcome = self.handle(job)
            except Exception as e:  # a job that raises must not take the worker down
                # The frames, not just the sentence. A parked job is read by a person, usually over a
                # phone, and `KeyError: 'files'` tells them nothing about which line of which module
                # asked for it; the last few frames fit in an event and answer the question in one look.
                frames = "".join(traceback.format_exception(type(e), e, e.__traceback__))
                tail = frames[-1500:] if len(frames) > 1500 else frames
                self.db.event(
                    "worker",
                    f"job {job.id} {job.type} crashed: {type(e).__name__}: {e}\n{tail}",
                    job.novel_id,
                    job.chapter_id,
                )
                jobs.finish(self.db, job.id, ok=False, error=str(e)[:400], park=True)
                # `park=True` is deliberate and it is the *only* place a crash parks: a job that
                # raises is retried by hand once the operator has read the reason, and re-queueing it
                # in a loop against the same bug is how a laptop becomes a space heater.
                # The type, because a job that crashes with `KeyError: 'draft'` and one that crashes
                # with `OperationalError: cannot commit` need different answers from the operator,
                # and the traceback is not in the database.
                done.append((job.id, f"parked: {type(e).__name__}: {e}"))
                continue
            ok = outcome.get("ok", True)
            park = bool(outcome.get("park"))
            # What the tick reports is what the operations view shows for this pass. `ok` alone would
            # call a wait, a refusal and a requeue all "done", so every non-terminal outcome supplies a
            # sentence and a refusal always answers with its reason.
            said = outcome.get("waiting") or outcome.get("reason") or ("done" if ok else "failed")
            if outcome.get("closed"):
                # The queue row is already closed, by the submit listener, before this handler got its
                # acknowledgement: an agent answer arrives on its own port and decides the row there.
                # Touching it here is how a refused draft goes back to `ready` and gets paid for a
                # second time on the next pass, which is the one failure an operator notices as a bill.
                done.append((job.id, outcome.get("status") or said))
            elif outcome.get("wait_s"):
                # Ready, but not due: a site that was asked less than `site_request_gap_s` ago, a box
                # that is busy. The row goes back with a moment on it, so the next pass does not claim
                # it and report the same sentence for the fortieth time.
                jobs.wait(
                    self.db,
                    job.id,
                    until=repo.now() + float(outcome["wait_s"]),
                    reason=said,
                )
            elif outcome.get("requeue"):
                # Back to ready *and* reported as what it was: "waiting for the box", "no submit url",
                # "the library could not be read". `done` next to a job that ran nothing is the lie this
                # prevents, and the operations view has nothing else to show.
                self.db.write(
                    "update jobs set state = 'ready', claimed_by = null, not_before = null where id = ?",
                    (job.id,),
                )
            elif outcome.get("park"):
                # The handler's own decision, after it already closed the row: an agent dispatch that
                # the box refused for want of `pi` answers in the box and parks the queue row itself,
                # and finishing it again here would rewrite `parked` as `failed` — the one word that
                # tells the operator "retrying is a waste of an evening".
                jobs.park(self.db, job.id, str(outcome.get("reason") or ""))
            else:
                jobs.finish(self.db, job.id, ok=ok, error=outcome.get("reason"), park=park)
            done.append((job.id, outcome.get("status") or said))
        return done

    def ask_to_stop(self, *_args) -> None:
        """Finish the job in hand, then leave. Dying mid-job is survivable (the claim is
        released by release_stale and blobs are content-addressed) but it is not tidy."""
        self._stop = True

    def watch_signals(self) -> None:
        for sig in (signal.SIGTERM, signal.SIGINT):
            with contextlib.suppress(ValueError):  # not the main thread: the caller owns signals
                signal.signal(sig, self.ask_to_stop)

    def heartbeat(self) -> None:
        """Say "the queue loop is alive, and this long ago" somewhere a page can read.

        A worker that died of an uncaught error in `sync_adapters` leaves a perfectly healthy HTTP
        server behind: `/healthz` keeps answering, the queue keeps showing its rows, and nothing moves.
        The age is what makes that visible — the UI and the doctor ask "when did the worker last pass?"
        and a big number is the answer. It is a setting, not a table, because it is one number about one
        process and nothing else reads it.
        """
        self.db.set_setting("worker_heartbeat", {"at": repo.now(), "worker": self.name})

    def run(self, *, once: bool = False, idle_s: float = 2.0, stale_s: float = 3600.0) -> None:
        self.watch_signals()
        mine = jobs.release_claims_by(self.db, self.name)
        if mine:
            self.db.event("worker", f"{self.name}: released {mine} job(s) it was holding when it died")
        self.heartbeat()
        beat = time.monotonic()
        while not self._stop:
            jobs.release_stale(self.db, stale_s)
            self.sync_allowlist()
            self.sync_adapters()
            got = self.tick()
            if time.monotonic() - beat >= self.HEARTBEAT_S:
                self.heartbeat()
                beat = time.monotonic()
            if once:
                return
            if not got:
                # sleep in short slices so a stop request is answered promptly
                until = time.monotonic() + idle_s
                while not self._stop and time.monotonic() < until:
                    time.sleep(0.2)
        self.db.event("worker", f"{self.name}: stopped on request")

    # --- handlers ---------------------------------------------------------

    def handle(self, job: Job) -> dict:
        # An archived novel gets no new work. The archive route parks the rows that are already waiting,
        # but a job can be queued after that by anything — a poll that was already claimed, a retry from
        # the UI, a librarian a final chapter queues — and "off the shelf" has to mean the box stops
        # spending model hours on it, not merely that it is hidden from the library page. Parked rather
        # than failed, and named as an archive, so un-archiving can wake the right rows (`jobs
        # .requeue_archived`) and a person reading the queue knows why the row is sitting there.
        if job.novel_id is not None:
            novel = repo.get_novel(self.db, job.novel_id)
            if novel is not None and novel["archived"]:
                return {
                    "ok": False,
                    "park": True,
                    "reason": f"{jobs.ARCHIVED_PREFIX} novel {job.novel_id} is archived: un-archive it to run this",
                }
        if job.type == "poll":
            return self.handle_poll(job)
        if job.type == "scrape":
            return self.handle_scrape(job)
        if job.type in ("adapter_draft", "adapter_review"):
            # Both are agent runs about a *host*, not a chapter, so they are routed before the gate
            # below that requires a chapter: an adapter belongs to a site, and the novel row is only
            # the excuse for reaching it.
            return self.handle_adapter(job)
        if job.chapter_id is None or job.novel_id is None:
            return {"ok": False, "reason": "job has no chapter"}
        # Every chapter role is a `pi` run in the scraper VM, and it is the *guest* that has to reach
        # the router: asking the app to preflight the model here would test the wrong machine's
        # network and then refuse work the VM could have done. There is no second way to run a role;
        # the chat pipeline that used to sit behind this branch is gone, so a role with no brief and
        # no contract is a bug in the role table rather than a fallback.
        provider = self.provider()
        role = role_for(job)
        if role not in translate_contract.ROLE_OUTPUTS:
            return {
                "ok": False,
                "reason": f"no agent role for job type {job.type!r}",
                "park": True,
            }
        return self.handle_agent(job, provider)

    def router_resolver(self, host: str, port: int):
        """Resolve the router, or refuse the dispatch.

        `getaddrinfo` and nothing cleverer: an unreachable network is not a thing to retry in a loop
        of model jobs, and the answer this returns is the number the guest's firewall will be made
        of, so it has to be the same one the doctor will check later. Injectable because a test
        suite that resolves real hostnames is a suite that fails in an airplane.
        """
        return socket.getaddrinfo(host, port)

    def dispatch_provider(self, role: str) -> dict:
        """The provider settings as the *guest* needs them: resolved per role, and carrying the model's
        own numbers.

        `context_window` is the router's `max_model_len`, learned at preflight, and the box has no way to
        ask — it holds one firewall exception and no business querying a `/models`. What it renders into
        `models.json` decides whether a reasoning model is allowed to finish: pi's own defaults are a
        128 000 window and 16 384 output tokens *shared with reasoning*, and two live drafting runs ended
        inside their own thinking at that number. This is not a cap being added; it is the model's window
        being sent instead of pi's guess, which for the models on this router is 250 000 to 500 000.
        """
        settings = dict(self.db.setting("provider") or {})
        resolved = self.provider().for_role(role)
        learned = self.model_windows().get(resolved.model or "") or 0
        for key, value in (
            ("context_window", resolved.context_window or self.provider().context_window or learned),
            ("max_output_tokens", resolved.max_output_tokens),
        ):
            if value:
                settings[key] = int(value)
        return settings

    def handle_agent(self, job: Job, provider: Provider) -> dict:
        """Dispatch one chapter-role to the agent runner in the guest.

        `synopsis` is deliberately not dispatchable: it has no role brief, and `roles.json` has no
        such role, so the request would arrive at a guest with nothing to say to `pi`. The gate
        compares the contract's roles with the config's and fails the build if that ever changes.
        """
        if self.vm is None:
            return {"ok": False, "requeue": True, "reason": "no scraper VM configured"}
        if not self.submit_url:
            return {"ok": False, "reason": "no submit url: the guest has nowhere to return the result"}
        role = role_for(job)
        try:
            tools = agent_config.tools(role)
            job_spec = agent_loop.build_job(
                self.db,
                self.store,
                role=role,
                novel_id=int(job.novel_id),
                chapter_id=int(job.chapter_id),
                provider=self.dispatch_provider(role),
            )
        except (agent_config.RoleConfig, translate_contract.Contract) as e:
            # The job cannot be assembled at all — no revision, no such role. Retrying will not help.
            return {"ok": False, "reason": str(e)[:400], "park": True}
        except OSError as e:
            # A library file that cannot be read is the operator's to fix, not a reason to park a
            # chapter: the job goes back to ready with the cause.
            return {"ok": False, "requeue": True, "reason": f"library: {e}"[:400]}
        # One run per job id. The job id is a hash of what the agent is shown, so a run that is still
        # in the box is the *same* job, and dispatching it again spends the same money on the same
        # answer — the case is a guest that accepted the job and died before posting anything home.
        # The wait has a bound: after `agent_timeout_s` the run is presumed dead and the chapter is
        # translated again, because a stalled chapter is the failure the operator notices first — and
        # that second chance is itself bounded (`agent_redispatch`), because a guest that keeps dying
        # is a thing to fix and every pass over it is a model call.
        settings = dict(self.db.setting("provider") or {})
        in_flight = repo.latest_agent_run(self.db, int(job.chapter_id), role)
        verdict = self.silent_run_guard(job, role, in_flight, subject=f"chapter {job.chapter_id}")
        if verdict is None:
            verdict = self.busy_guard(settings)
        if verdict is not None:
            return verdict
        return agent_dispatch.dispatch(
            self.db,
            self.store,
            self.vm,
            job=job_spec,
            provider=self.dispatch_provider(role),
            submit_url=self.submit_url,
            tools=tools,
            queue_job_id=job.id,
            resolver=self.router_resolver,
        )

    def silent_run_guard(self, job: Job, role: str, in_flight: dict | None, *, subject: str) -> dict | None:
        """Wait, re-dispatch, or stop: what to do with a run the box has not answered.

        Shared by the chapter roles and the adapter roles on purpose. The bounds are the same numbers
        for the same reason — a guest that dies mid-run does not care which job it was holding — and
        two copies of this is how one path grows a bound while the other keeps spending.

        Read straight from settings, not from `Provider`: the dataclass carries the *chat* timeout, and
        this is how long a run may be silent in the box before the work is tried again — and that
        second chance is itself bounded (`agent_redispatch`), because a guest that keeps dying is a
        thing to fix and every pass over it is a model call.
        """
        if in_flight is None or in_flight["state"] != "dispatched":
            return None
        settings = dict(self.db.setting("provider") or {})
        limit = float(settings.get("agent_timeout_s") or 0) or float(translate_contract.DEFAULT_TIMEOUT_S)
        age = time.time() - float(in_flight["dispatched_at"] or 0)
        if age < limit:
            return {
                "ok": True,
                "requeue": True,
                "waiting": (
                    f"{role} run {str(in_flight['job_id'])[:12]} is still in the box "
                    f"({age:.0f}s of {limit:.0f}s) for {subject}"
                ),
            }
        again = int(settings.get("agent_redispatch") or translate_contract.DEFAULT_REDISPATCH)
        if job.attempts > again:
            # Stop paying. The row says `timeout` rather than staying `dispatched`, because "the box
            # never answered, twice" is the sentence the operator needs, and a row left `dispatched`
            # would make the next operator's requeue look like a third attempt at a live run.
            said = (
                f"{role} run {str(in_flight['job_id'])[:12]} answered nothing for {age:.0f}s, "
                f"and {again} re-dispatch{'es' if again != 1 else ''} before this one"
            )
            repo.finish_agent_run(self.db, str(in_flight["job_id"]), state="timeout", reason=said)
            self.db.event("agent", f"{said}: parked", job.novel_id, job.chapter_id)
            return {"ok": False, "park": True, "reason": said}
        self.db.event(
            "agent",
            f"{role} run {str(in_flight['job_id'])[:12]} silent for {age:.0f}s; "
            f"dispatching again ({job.attempts} of {again})",
            job.novel_id,
            job.chapter_id,
        )
        return None

    def busy_guard(self, settings: dict | None = None) -> dict | None:
        """How many runs this box may be working on.

        The worker sends one job and waits for it today, so the gate is what makes the setting mean
        something the day it does not — and it is why the setting exists at 1: two roles on two models
        cannot share one loaded GPU slot.
        """
        settings = dict(settings or self.db.setting("provider") or {})
        limit = float(settings.get("agent_timeout_s") or 0) or float(translate_contract.DEFAULT_TIMEOUT_S)
        room = int(settings.get("agent_concurrency") or translate_contract.DEFAULT_CONCURRENCY)
        busy = repo.runs_in_flight(self.db, limit)
        if len(busy) >= max(1, room):
            return {
                "ok": True,
                "requeue": True,
                "waiting": f"the box is running {len(busy)} agent run(s) of {room} allowed",
            }
        return None

    def handle_adapter(self, job: Job) -> dict:
        """Draft or review a site adapter in the guest. See `app/adapter_loop.py`.

        The evidence is gathered *here*, by the worker, and not by the HTTP request that added the
        novel: a paced pass over eight pages of a site the guest has already met is a ten-minute walk,
        and a browser waiting on it is a UI that stopped answering. The bytes are stored before the
        model is asked anything, because the pages a draft was written against are the thing a later
        reader needs — and because round two must be shown the pages round one failed on.
        """
        if self.vm is None:
            return {"ok": False, "requeue": True, "reason": "no scraper VM configured"}
        if not self.submit_url:
            return {"ok": False, "reason": "no submit url: the guest has nowhere to return the result"}
        payload = dict(job.payload or {})
        url = str(payload.get("url") or "")
        site_id = str(payload.get("site_id") or "")
        novel_id = int(job.novel_id or 0)
        if not url or not site_id or not novel_id:
            return {"ok": False, "park": True, "reason": "adapter job is missing url, site_id or novel"}
        role = role_for(job)
        settings = dict(self.db.setting("provider") or {})
        in_flight = repo.latest_agent_run_for_novel(self.db, novel_id, role)
        verdict = self.silent_run_guard(job, role, in_flight, subject=f"adapter {site_id}")
        if verdict is None:
            verdict = self.busy_guard(settings)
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
            # A site that will not yield evidence, or a stored draft that cannot be read: a fact about
            # the world that retrying cannot change, so the novel says so out loud instead of sitting
            # in the queue being re-attempted every few seconds.
            adapter_loop.park(
                self.db,
                novel_id,
                rounds=int(payload.get("round") or 1),
                findings=[],
                site_id=site_id,
                reason=str(e),
            )
            return {"ok": False, "park": True, "reason": str(e)[:400]}
        except OSError as e:
            return {"ok": False, "requeue": True, "reason": f"adapter job files: {e}"[:400]}
        return agent_dispatch.dispatch(
            self.db,
            self.store,
            self.vm,
            job=spec,
            provider=settings,
            submit_url=self.submit_url,
            tools=agent_config.tools(role),
            queue_job_id=job.id,
            resolver=self.router_resolver,
        )

    def handle_poll(self, job: Job) -> dict:
        """Daily check for a new chapter. Completed novels are not polled at all: the bulk
        download already has everything, and asking again is how you get blocked."""
        if job.novel_id is None:
            return {"ok": False, "reason": "poll job has no novel"}
        novel = repo.get_novel(self.db, int(job.novel_id))
        if novel is None:
            return {"ok": False, "reason": "no such novel"}
        if novel["complete"]:
            self.db.event("poll", f"{novel['title']}: 已完结, not re-polled", job.novel_id)
            return {"ok": True, "status": "skipped (completed)"}
        if self.vm is None:
            return {"ok": False, "requeue": True, "reason": "no scraper VM configured"}
        paced = self.pace(job, str(novel["url"]))
        if paced:
            # No `last_poll` stamp: a probe that never happened is not a poll, and the column is how
            # the operator decides whether the daily check is working at all.
            return paced
        self.db.write("update novels set last_poll = ? where id = ?", (repo.now(), job.novel_id))
        repo.note_site_contact(self.db, str(novel["url"]), job_id=job.id, gap_s=self.pace_gap())
        try:
            probe = self.vm.probe(novel["url"])
        except VMError as e:
            self.db.event("poll", f"probe failed: {e.reason}", job.novel_id)
            return {"ok": False, "reason": f"poll probe: {e.reason}"}
        now_complete = repo.is_completed(probe.get("status"), probe.get("complete"))
        if now_complete:
            repo.set_novel_meta(self.db, int(job.novel_id), status=probe.get("status"), complete=True)
        have = db_max_number(self.db, int(job.novel_id))
        new = [
            int(c["number"])
            for c in probe.get("chapters") or []
            if c.get("number") and int(c["number"]) > have and c.get("kind") == "chapter"
        ]
        if not new:
            self.db.event("poll", f"no new chapters (latest {have})", job.novel_id)
            if now_complete:
                repo.set_novel_state(self.db, int(job.novel_id), "up-to-date", progress="完结, nothing new")
            return {"ok": True, "status": f"no new chapters (latest {have})"}
        self.db.event("poll", f"{len(new)} new chapter(s): {new[:10]}", job.novel_id)
        repo.set_novel_state(self.db, int(job.novel_id), "scraping", progress=f"poll: {len(new)} new")
        return self.dispatch(job, mode="chapter", note="poll", chapters=new)

    def pace_gap(self) -> int:
        """The bound in force right now, in seconds. 0 means the operator turned pacing off."""
        return int(self.db.setting("site_request_gap_s") or 0)

    def pace(self, job: Job, url: str) -> dict | None:
        """One ask per site per `site_request_gap_s`, answered from a ledger this app owns.

        The ledger is here and not in the box because the box is disposable by design — its only
        writable path is tmpfs and it can be rebuilt between two chapters — and a rate limit that is
        forgotten on a rebuild is not a limit. The app is also the only thing that knows every novel
        on the same host: two novels of one site are one site being asked twice, which is the shape
        that gets an IP blocked.

        What is counted is *asking a site something*, not pages: a bulk download is one ask for the
        whole novel, and a re-poll is one ask. So an hour is a workable bound rather than a sentence,
        and the bound is a setting (`site_request_gap_s`) because the polite number for a site is a
        fact about the site, not about this program.
        """
        gap_s = self.pace_gap()
        host = repo.site_host(url)
        if gap_s <= 0 or not host:
            return None
        wait_s = repo.site_wait_s(self.db, host, gap_s)
        if wait_s <= 0:
            return None
        return {
            "ok": True,
            "waiting": f"site pace: {host} may be asked again in {_minutes(wait_s)}",
            "wait_s": wait_s + 1.0,  # the clock is coarse; give it the second it rounded away
        }

    def adapter_for(self, job: Job, novel) -> str | None:
        """The adapter this job must run, one expression for the whole worker.

        Either payload key, because the pipeline wrote `adapter_id` and the worker read `adapter` for a
        whole release: the dispatch went out with no adapter named and the guest guessed by host, which is
        the one thing the adapter rule says it must never have to do. The novel row is the last resort, and
        the reason it exists at all.
        """
        site_id = job.payload.get("adapter") or job.payload.get("adapter_id")
        if not site_id and novel is not None:
            site_id = novel["adapter_id"]
        return str(site_id) if site_id else None

    def guest_is_ready_for(self, site_id: str | None, url: str = "") -> str | None:
        """Why this scrape cannot run on the box yet, or None if it can.

        Adapters are not shipped in the image and the guest's only writable path is tmpfs, so a rebuilt or
        rebooted box comes back with no site knowledge at all: no allowlist, no adapters. The worker's own
        pass pushes both, but a job can be claimed by anything that calls `tick()` — the run-once path, a
        driver, a test — and a real rebuilt box answered the first scrape with 422 *"no adapter matches"*,
        and the second with a 403 from its own proxy, **after** the app had written the site's contact. The
        operator saw a pace table full of waits for requests that never left the building.

        So the dispatch path checks the two facts it is about to depend on, pushes the ones the app owns,
        and believes the box's own reply rather than a re-read of health (the first version of this checked
        health again immediately after a successful push, and the first scrape after every rebuild was wasted
        on a race the push had already won). One thing it will not do is invent an egress rule: a host that
        is not in the database's allowlist is the operator's decision, and the reason says so.
        """
        if self.vm is None:
            return None
        host = repo.site_host(url)
        enabled = [str(r["domain"]) for r in repo.allowlist_rows(self.db)]
        # An empty list is "no egress policy has been written yet", which is a fresh install and not this
        # job's problem — the box will refuse and say so, and the API already tells the operator to add the
        # domain when it drafts an adapter for an unknown host. A *populated* list that does not contain the
        # host is different: the operator decided, the answer was no, and that is worth saying before the
        # site is asked and the proxy answers 403 three layers from the cause.
        if enabled and host and host not in enabled:
            return f"{host} is not on the site allowlist: add it in Operations before anything scrapes it"
        try:
            health = self.vm.healthz()
        except VMError as e:
            return f"the scraper VM did not answer: {e.reason[:160]}"
        loaded = dict(health.get("adapter_digests") or {})
        if site_id and self.store is not None and site_id not in loaded:
            pushed = (self.sync_adapters() or {}).get("pushed") or []
            if site_id not in pushed:
                return f"{site_id} is not loaded in the scraper VM and pushing it did not take"
        want = scrape_contract.allowlist_sha256(enabled)
        if str(health.get("allowlist_sha256") or "") != want and self.sync_allowlist() is None:
            return "the scraper VM does not have this site allowlist and pushing it did not take"
        return None

    def scrape_url(self, job: Job) -> str:
        """The URL this scrape job will ask for — the same expression `dispatch()` sends."""
        novel = repo.get_novel(self.db, int(job.novel_id)) if job.novel_id else None
        return str(job.payload.get("url") or (novel["url"] if novel else "") or "")

    def dispatch(
        self, job: Job, *, mode: str = "bulk", note: str = "", chapters: list[int] | None = None
    ) -> dict:
        novel = repo.get_novel(self.db, int(job.novel_id)) if job.novel_id else None
        url = job.payload.get("url") or (novel["url"] if novel else "")
        if not url:
            return {"ok": False, "reason": "job has no url"}
        # Decided once, and used for the sentence as well as the request: a queue that reported
        # "bulk: submitted 3" for a chapters dispatch was describing a mode the guest never ran, and
        # the whole point of that line is that it is what the operator believes about the last hour.
        mode = str(job.payload.get("mode") or mode)
        # Written before the request: a scrape that dies halfway still woke the site, and a ledger that
        # counts only successes lets a broken integration retry at the rate of its failures.
        repo.note_site_contact(self.db, str(url), job_id=job.id, gap_s=self.pace_gap())
        try:
            out = self.vm.dispatch_scrape(
                novel_id=int(job.novel_id),
                url=url,
                # the adapter the novel was recorded with, carried on every dispatch. The
                # guest refuses to guess which adapter owns a URL, so a scrape that omitted
                # it would work only while exactly one adapter matches the host — and two
                # adapters for one site (www and the mobile mirror) is the normal case.
                adapter=self.adapter_for(job, novel),
                mode=mode,
                chapters=chapters,
                # Pages per visit; 0 in the setting means "fetch everything the site lists".
                limit=int(self.db.setting("scrape_batch") or 0) or None,
                budget_s=int(self.db.setting("scrape_visit_budget_s") or 0) or None,
                # The novel's own politeness tier, named on the wire. Without it the box scrapes at
                # whatever pace its pacer last learned (tmpfs state outlives databases), so the tier in
                # the UI and the interval in the request are unrelated numbers.
                politeness=(novel["politeness_tier"] if novel else None),
                submit_to=self.submit_url,
                session_id=job.payload.get("session_id"),
            )
        except VMError as e:
            self.db.event("scrape", f"{note or mode} dispatch failed: {e.reason}", job.novel_id)
            # 400/401/422 is the box refusing the job before it left: no adapter, bad payload, wrong token.
            # The site was never asked, so the site does not pay for it. 403/409 is the site's own answer and
            # stays in the ledger, because that request happened.
            if e.status in (400, 401, 422) and repo.release_site_wait(self.db, str(url)):
                self.db.event(
                    "scrape",
                    f"{repo.site_host(str(url))} was not asked: the box refused before it left, "
                    "so its place in the pace queue is given back",
                    job.novel_id,
                )
            if e.status == 409:
                repo.set_novel_state(self.db, int(job.novel_id), "blocked", error=e.reason[:400])
            return {"ok": False, "reason": f"dispatch: {e.reason}", "park": e.status in (401, 409)}
        return {
            "ok": bool(out.get("submitted")),
            "status": f"{note or mode}: submitted {out.get('chapters')} chapter(s)",
            "reason": None if out.get("submitted") else "VM did not submit",
        }

    def sync_allowlist(self) -> dict | None:
        """Push the database's domain list to the guest when the guest disagrees about it.

        The guest will not fetch a site that is not on the list it was given, so a novel
        added without this becomes a scrape job that fails with "not on the site allowlist"
        and no visible cause. One healthz per pass, and the push only when the digests
        differ — the digests come from `app.scrape_contract`, the single place that defines
        them, so the doctor and this cannot disagree.
        """
        if self.vm is None:
            return None
        rows = [str(r["domain"]) for r in repo.allowlist_rows(self.db)]
        want = scrape_contract.allowlist_sha256(rows)
        try:
            if str(self.vm.healthz().get("allowlist_sha256") or "") == want:
                return None
            out = self.vm.push_allowlist(rows, note="worker sync")
        except VMError as e:
            # The guest being unreachable is the doctor's business, not a reason to stop
            # translating what is already stored.
            self.db.event("allowlist", f"sync skipped: {e.reason}", novel_id=None)
            return None
        self.db.event(
            "allowlist",
            f"pushed {len(rows)} domain(s), digest {str(out.get('sha256') or '')[:12]}",
            novel_id=None,
        )
        return out

    def sync_adapters(self) -> dict | None:
        """Push every active adapter the guest is missing or holding stale.

        Adapters are not shipped and the guest's writable path is tmpfs, so a reboot leaves the guest
        with no site knowledge at all. This is what puts it back, and it is compared by digest rather
        than assumed, because the failure this replaces was the allowlist: a guest reporting a list
        nothing enforced, every scrape failing three layers from the cause, every offline test green.
        """
        if self.vm is None or self.store is None:
            return None
        try:
            return adapters_runtime.sync_to_vm(self.vm, self.db, self.store, self.adapter_dir)
        except VMError as e:
            self.db.event("adapter", f"sync skipped: {e.reason}", novel_id=None)
            return None

    def handle_scrape(self, job: Job) -> dict:
        if self.vm is None:
            return {"ok": False, "requeue": True, "reason": "no scraper VM configured"}
        if job.novel_id is None:
            return {"ok": False, "reason": "scrape job has no novel"}
        # Asked before the pace gate, so a box that cannot run this site has not cost the site anything.
        not_ready = self.guest_is_ready_for(
            self.adapter_for(job, repo.get_novel(self.db, int(job.novel_id))), self.scrape_url(job)
        )
        if not_ready:
            self.db.event("adapter", f"scrape waits: {not_ready}", job.novel_id)
            return {"ok": False, "requeue": True, "reason": not_ready}
        paced = self.pace(job, self.scrape_url(job))
        if paced:
            # Checked before the novel is called `scraping`: a novel sitting in that state while the
            # worker does nothing is the reason a state column has to mean *now*.
            return paced
        repo.set_novel_state(self.db, int(job.novel_id), "scraping")
        # The list travels, or the crawl has no position. A follow-up row names the pages the last
        # visit did not reach, and dropping it here sent the guest back to the top of the book: every
        # visit re-fetched the first pages it already had, the bounded visit spent its whole budget on
        # them, and a 292-page novel crawled in place forever. Nothing offline could see it, because
        # every offline dispatch up to now went through `VMClient` with an explicit list rather than
        # through this handler - which is what the live site test is for.
        return self.dispatch(job, chapters=job.payload.get("chapters"))


def _minutes(seconds: float) -> str:
    """`52m 6s`, because a wait nobody can read is a wait nobody trusts."""
    s = max(0, int(seconds))
    return f"{s // 60}m {s % 60}s" if s < 86400 else f"{s / 3600:.1f}h"


def role_for(job: Job) -> str:
    """The agent role a job type means. `translate` → `translator`, and everything else is its own
    name; the mapping is one line because the two vocabularies only touch at that one point."""
    return translate_contract.JOB_ROLE.get(job.type, job.type)


def db_max_number(db: DB, novel_id: int) -> int:
    row = db.conn.execute(
        "select coalesce(max(number), 0) n from chapters where novel_id = ?", (novel_id,)
    ).fetchone()
    return int(row["n"]) if row else 0
