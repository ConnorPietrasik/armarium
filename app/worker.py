"""Job worker. One process, nothing privileged; concurrency is a setting."""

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

# `/proc/<pid>/stat` field 22 (`starttime`, clock ticks since boot) is index 19 after the `) `
_STAT_AFTER_COMM = 19


def identity() -> str:
    """A name that says *which* worker: host, pid, and the moment the process started."""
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
    name: str = ""
    adapter_dir: str = ""
    types: tuple[str, ...] = (
        "scrape",
        "translate",
        "review",
        "fix",
        "library",
        "poll",
        "adapter_draft",
        "adapter_review",
    )
    log: Callable[[str], None] = log_none
    _preflight: dict | None = field(default=None, init=False)
    _windows: dict[str, int] | None = field(default=None, init=False)
    _windows_at: float = field(default=0.0, init=False)
    _stop: bool = field(default=False, init=False)

    WINDOW_TTL_S = 300.0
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
        """model id -> the window the router says that model has, from its own `/models` answer."""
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
        except LLModelError as e:
            self.log(f"model windows: {e.reason}")
        except OSError as e:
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
            except Exception as e:
                frames = "".join(traceback.format_exception(type(e), e, e.__traceback__))
                tail = frames[-1500:] if len(frames) > 1500 else frames
                self.db.event(
                    "worker",
                    f"job {job.id} {job.type} crashed: {type(e).__name__}: {e}\n{tail}",
                    job.novel_id,
                    job.chapter_id,
                )
                jobs.finish(self.db, job.id, ok=False, error=str(e)[:400], park=True)
                done.append((job.id, f"parked: {type(e).__name__}: {e}"))
                continue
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
            elif outcome.get("requeue"):
                self.db.write(
                    "update jobs set state = 'ready', claimed_by = null, not_before = null where id = ?",
                    (job.id,),
                )
            elif outcome.get("park"):
                jobs.park(self.db, job.id, str(outcome.get("reason") or ""))
            else:
                jobs.finish(self.db, job.id, ok=ok, error=outcome.get("reason"), park=park)
            done.append((job.id, outcome.get("status") or said))
        return done

    def ask_to_stop(self, *_args) -> None:
        self._stop = True

    def watch_signals(self) -> None:
        for sig in (signal.SIGTERM, signal.SIGINT):
            with contextlib.suppress(ValueError):
                signal.signal(sig, self.ask_to_stop)

    def heartbeat(self) -> None:
        """Say "the queue loop is alive, and this long ago" somewhere a page can read."""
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
                until = time.monotonic() + idle_s
                while not self._stop and time.monotonic() < until:
                    time.sleep(0.2)
        self.db.event("worker", f"{self.name}: stopped on request")

    # --- handlers ---------------------------------------------------------

    def handle(self, job: Job) -> dict:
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
            return self.handle_adapter(job)
        if job.chapter_id is None or job.novel_id is None:
            return {"ok": False, "reason": "job has no chapter"}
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
        """Resolve the router, or refuse the dispatch."""
        return socket.getaddrinfo(host, port)

    def dispatch_provider(self, role: str) -> dict:
        """The provider settings as the *guest* needs them: resolved per role, and carrying the model's own numbers."""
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
        """Dispatch one chapter-role to the agent runner in the guest."""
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
            return {"ok": False, "reason": str(e)[:400], "park": True}
        except OSError as e:
            return {"ok": False, "requeue": True, "reason": f"library: {e}"[:400]}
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
        """Wait, re-dispatch, or stop: what to do with a run the box has not answered."""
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
        """How many runs this box may be working on."""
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
        """Draft or review a site adapter in the guest. See `app/adapter_loop.py`."""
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
        """One ask per site per `site_request_gap_s`, answered from a ledger this app owns."""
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
            "wait_s": wait_s + 1.0,
        }

    def adapter_for(self, job: Job, novel) -> str | None:
        """The adapter this job must run, one expression for the whole worker."""
        site_id = job.payload.get("adapter") or job.payload.get("adapter_id")
        if not site_id and novel is not None:
            site_id = novel["adapter_id"]
        return str(site_id) if site_id else None

    def guest_is_ready_for(self, site_id: str | None, url: str = "") -> str | None:
        """Why this scrape cannot run on the box yet, or None if it can."""
        if self.vm is None:
            return None
        host = repo.site_host(url)
        enabled = [str(r["domain"]) for r in repo.allowlist_rows(self.db)]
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
        mode = str(job.payload.get("mode") or mode)
        repo.note_site_contact(self.db, str(url), job_id=job.id, gap_s=self.pace_gap())
        try:
            out = self.vm.dispatch_scrape(
                novel_id=int(job.novel_id),
                url=url,
                adapter=self.adapter_for(job, novel),
                mode=mode,
                chapters=chapters,
                limit=int(self.db.setting("scrape_batch") or 0) or None,
                budget_s=int(self.db.setting("scrape_visit_budget_s") or 0) or None,
                politeness=(novel["politeness_tier"] if novel else None),
                submit_to=self.submit_url,
                session_id=job.payload.get("session_id"),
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
                repo.set_novel_state(self.db, int(job.novel_id), "blocked", error=e.reason[:400])
            return {"ok": False, "reason": f"dispatch: {e.reason}", "park": e.status in (401, 409)}
        return {
            "ok": bool(out.get("submitted")),
            "status": f"{note or mode}: submitted {out.get('chapters')} chapter(s)",
            "reason": None if out.get("submitted") else "VM did not submit",
        }

    def sync_allowlist(self) -> dict | None:
        """Push the database's domain list to the guest when the guest disagrees about it."""
        if self.vm is None:
            return None
        rows = [str(r["domain"]) for r in repo.allowlist_rows(self.db)]
        want = scrape_contract.allowlist_sha256(rows)
        try:
            if str(self.vm.healthz().get("allowlist_sha256") or "") == want:
                return None
            out = self.vm.push_allowlist(rows, note="worker sync")
        except VMError as e:
            self.db.event("allowlist", f"sync skipped: {e.reason}", novel_id=None)
            return None
        self.db.event(
            "allowlist",
            f"pushed {len(rows)} domain(s), digest {str(out.get('sha256') or '')[:12]}",
            novel_id=None,
        )
        return out

    def sync_adapters(self) -> dict | None:
        """Push every active adapter the guest is missing or holding stale."""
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
        not_ready = self.guest_is_ready_for(
            self.adapter_for(job, repo.get_novel(self.db, int(job.novel_id))), self.scrape_url(job)
        )
        if not_ready:
            self.db.event("adapter", f"scrape waits: {not_ready}", job.novel_id)
            return {"ok": False, "requeue": True, "reason": not_ready}
        paced = self.pace(job, self.scrape_url(job))
        if paced:
            return paced
        repo.set_novel_state(self.db, int(job.novel_id), "scraping")
        return self.dispatch(job, chapters=job.payload.get("chapters"))


def _minutes(seconds: float) -> str:
    """`52m 6s`, because a wait nobody can read is a wait nobody trusts."""
    s = max(0, int(seconds))
    return f"{s // 60}m {s % 60}s" if s < 86400 else f"{s / 3600:.1f}h"


def role_for(job: Job) -> str:
    return translate_contract.JOB_ROLE.get(job.type, job.type)


def db_max_number(db: DB, novel_id: int) -> int:
    row = db.conn.execute(
        "select coalesce(max(number), 0) n from chapters where novel_id = ?", (novel_id,)
    ).fetchone()
    return int(row["n"]) if row else 0
