"""The scraper VM's agent — the guest half of the dispatch/submit contract."""

from __future__ import annotations

import argparse
import contextlib
import ipaddress
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx

from adapters.base import Blocked, FetchError
from adapters.registry import AdapterRejected, Registry, check_source
from adapters.registry import sha256 as adapter_sha256
from app import env, guest_evidence, scrape_contract, translate_contract
from app.env import DEFAULT_GUEST_PORT, GUEST_AGENT_CONFIG
from app.fetch import HttpFetcher
from app.guest.browser import BrowserBusy, Chromium, NoBrowser
from app.pacing import Pacer

AGENT_VERSION = "1.14.0"
# This module is the guest's, and the guest is the only place adapters run: the one registry that
# executes belongs here.
REGISTRY = Registry(executes=True)
FIREWALL_UNIT = "armarium-nft.service"
KEY_PLACEHOLDER = "$ARMARIUM_LLM_API_KEY"
KEY_ENV = "ARMARIUM_LLM_API_KEY"
PI_ENV_NAMES = ("PATH", "LANG", "LC_ALL", "TZ", "USER", "LOGNAME", "SHELL", "TERM")
KEEP_FAILED_RUNS = 3
# A submit is the guest handing over work that already cost money, so the app being slow must not
# throw it away: the connect is short and the read rides the net, the same rule as the app's client.
SUBMIT_CONNECT_S = 10.0
SUBMIT_READ_S = 6 * 3600.0
AT = chr(64)
MODEL_PLACEHOLDER = f"{AT}ARMARIUM_PI_MODEL{AT}"
BASE_PLACEHOLDER = f"{AT}ARMARIUM_ROUTER_BASE_URL{AT}"
CONTEXT_PLACEHOLDER = f"{AT}ARMARIUM_PI_CONTEXT{AT}"
MAX_TOKENS_PLACEHOLDER = f"{AT}ARMARIUM_PI_MAX_TOKENS{AT}"
PLACEHOLDERS = (BASE_PLACEHOLDER, MODEL_PLACEHOLDER, CONTEXT_PLACEHOLDER, MAX_TOKENS_PLACEHOLDER)
MAX_TOKENS_ENV = f"{AT}ARMARIUM_PI_MAX_TOKENS{AT}".strip(AT)
CONTEXT_ENV = f"{AT}ARMARIUM_PI_CONTEXT{AT}".strip(AT)
PI_DEFAULT_CONTEXT = 131072
PI_OUTPUT_MARGIN = 8192
# How long a run past its bound is given to die of the SIGKILL before the exception goes anyway.
BOUND_KILL_S = 10.0
DEFAULT_PI_FLAGS = (
    "--no-session",
    "--no-extensions",
    "--no-skills",
    "--no-context-files",
    "--mode",
    "json",
)


def _atomic_write(path: Path, payload: str, mode: int = 0o600) -> None:
    """Write a config file so any other process reading it sees a whole file or nothing."""
    tmp = path.with_name(path.name + ".tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


class GuestError(RuntimeError):
    def __init__(self, reason: str, *, status: int = 500) -> None:
        super().__init__(reason)
        self.reason, self.status = reason, status


@dataclass
class Guest:
    """The guest's whole world: a token, a pacer, and the agents it runs."""

    token: str
    submit_url: str = ""
    proxy: str | None = None
    state_dir: Path = field(default_factory=lambda: Path("/var/lib/armarium"))
    port: int = 0
    firewall_state_path: Path = Path("/run/armarium/firewall-state.json")
    router_conf: Path | None = None
    sleep: object = time.sleep
    #: --- translation agents -------------------------------------------------
    pi_bin: str = "pi"
    config_root: Path = Path(GUEST_AGENT_CONFIG)
    jobs_dir: Path | None = None
    agent_root: Path | None = None
    api_key: str = ""
    pi_env_extra: Mapping[str, str] = field(default_factory=dict)
    browser: Chromium | None = None

    def __post_init__(self) -> None:
        # The probe-cache writers take this too, so a save never scans a dict being written.
        self._lock = threading.Lock()
        self.state_dir = Path(self.state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.pacing_path = self.state_dir / "pacing.json"
        self.pacer = Pacer.load(self.pacing_path)
        self._load_probe_cache()
        self.started = time.time()
        # This process's identity, stable for its lifetime and different after a restart or a rebuild.
        # The app keys its "the guest refused these bytes" memory on it, so a box that came back fresh
        # is asked again rather than remembered as having said no.
        self.boot = f"{os.getpid()}@{self.started:.0f}"
        self.journal: list[dict] = []
        self.dispatches: list[dict] = []
        self.probes: list[str] = []
        self.agent_runs: list[dict] = []
        # Admission is counted, not semaphore-sized: the cap travels with each dispatch
        # (`provider.agent_concurrency`), so it can move without a guest rebuild.
        self._agent_cond = threading.Condition()
        self._agent_active = 0
        # The runs this box is inside or about to run, by job id: what `/guest/cancel` kills and
        # what `healthz` reports, so the app can ask for a kill and be told whether it landed.
        self._live: dict[str, dict] = {}
        self._queued: dict[str, str] = {}
        self._live_lock = threading.Lock()
        self._cancelled: set[str] = set()
        self.jobs_dir = Path(self.jobs_dir or self.state_dir / "jobs")
        self.refused_adapters: dict[str, list[str]] = REGISTRY.load_dir(self.state_dir / "adapters")["refused"]
        for site_id, problems in self.refused_adapters.items():
            self._log("adapters", f"{site_id} refused at boot: {'; '.join(problems)}")
        self.agent_root = Path(self.agent_root or self.state_dir / "agents")
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.agent_root.mkdir(parents=True, exist_ok=True)
        self.browser = self.browser or Chromium(proxy=self.proxy or "", profiles=self.state_dir / "browsers")
        self.router_conf = Path(self.router_conf or self.state_dir / "router-exception.json")
        self.router: dict = {"exceptions": []}
        if self.router_conf.exists():
            try:
                back = json.loads(self.router_conf.read_text(encoding="utf-8"))
                self.router = {"exceptions": scrape_contract.router_exceptions(back)}
            except ValueError, OSError:
                self.router = {"exceptions": []}

    def _load_probe_cache(self) -> None:
        self.probe_cache_path = self.state_dir / "probe_cache.json"
        self.probe_cache: dict = {}
        try:
            raw = json.loads(self.probe_cache_path.read_text(encoding="utf-8"))
        except OSError, ValueError:
            return
        self.probe_cache = scrape_contract.prune_probe_cache(raw)

    def _save_probe_cache(self) -> None:
        # The cache is an optimisation: a failed write must not fail the probe or the submit,
        # and the writers take the same lock, so the prune scan and the write see a settled cache.
        with self._lock, contextlib.suppress(OSError, TypeError, ValueError):
            for key in [k for k, v in self.probe_cache.items() if scrape_contract.probe_from_dict(v) is None]:
                del self.probe_cache[key]
            _atomic_write(self.probe_cache_path, json.dumps(dict(self.probe_cache)))

    # --- router exception ----------------------------------------------

    def _request_firewall_reload(self, digest: str) -> None:
        """Leave a one-shot request file for the root-run unit that installs the rules."""
        req = self.state_dir / f"router-exception.{digest[:12]}.req"
        try:
            fd = os.open(req, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "requested_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                            "sha256": digest,
                        },
                        indent=1,
                    )
                )
                fh.flush()
                os.fsync(fh.fileno())
        except OSError as e:
            self.reload_requests_stuck = str(e)

    def _exceptions(self) -> list[dict]:
        return list((self.router or {}).get("exceptions") or [])

    def apply_router(self, host: str, addrs: list[str], port: int = 443, note: str = "") -> dict:
        """Open a model router to the agent's own uid, by literal address. Merges by (host, port)."""
        host = host.strip()
        if not host or len(host) > 253 or any(c.isspace() for c in host):
            raise GuestError(f"router host is not a host: {host!r}", status=422)
        try:
            port = int(port)
        except (TypeError, ValueError) as e:
            raise GuestError(f"router port is not a number: {port!r}", status=422) from e
        if not 0 < port < 65536:
            raise GuestError(f"router port out of range: {port}", status=422)
        if not addrs:
            raise GuestError("no addresses: the app resolves the router and pushes numbers", status=422)
        try:
            literals = [str(ipaddress.ip_address(str(a).strip())) for a in addrs]
        except ValueError as e:
            raise GuestError(f"router addresses must be literal addresses, not names: {e}", status=422) from e
        entry = {
            "host": host,
            "addrs": literals,
            "port": port,
            "note": note,
            "pushed_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        with self._lock:
            exceptions = [
                e for e in self._exceptions() if (str(e.get("host") or "").lower(), int(e.get("port") or 0)) != (host.lower(), port)
            ]
            exceptions.append(entry)
            payload = json.dumps({"exceptions": exceptions}, indent=1)
            digest = scrape_contract.router_sha256_set(exceptions)
            before = scrape_contract.router_sha256_set(self._exceptions()) if self._exceptions() else ""
            try:
                self.router_conf.parent.mkdir(parents=True, exist_ok=True)
                _atomic_write(self.router_conf, payload)
                back = json.loads(self.router_conf.read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:
                raise GuestError(f"cannot write the router exception at {self.router_conf}: {e}") from e
            if scrape_contract.router_sha256_set(scrape_contract.router_exceptions(back)) != digest:
                raise GuestError(f"router exception read back as {back}, expected {payload}")
            self.router = {"exceptions": exceptions}
            self._request_firewall_reload(digest)
        self._log(
            "armarium-nft",
            f"router exception pushed: {host} ({','.join(literals)}) port {port}; armarium-nft.path reinstalls the rules",
        )
        return {
            "applied": {"host": host, "addrs": literals, "port": port},
            "sha256": digest,
            "changed": digest != before,
            "in_effect": self.firewall_state().get("egress", {}).get("router_exception", "unknown"),
            "restart": False,
        }

    def remove_router(self, host: str, port: int = 443) -> dict:
        """Take one router exception out of the set, by (host, port). Idempotent."""
        host = str(host or "").strip()
        if not host or len(host) > 253 or any(c.isspace() for c in host):
            raise GuestError(f"router host is not a host: {host!r}", status=422)
        try:
            port = int(port)
        except (TypeError, ValueError) as e:
            raise GuestError(f"router port is not a number: {port!r}", status=422) from e
        if not 0 < port < 65536:
            raise GuestError(f"router port out of range: {port}", status=422)
        with self._lock:
            remaining = [
                e for e in self._exceptions() if (str(e.get("host") or "").lower(), int(e.get("port") or 0)) != (host.lower(), port)
            ]
            if len(remaining) == len(self._exceptions()):
                return {
                    "removed": False,
                    "host": host,
                    "port": port,
                    "sha256": scrape_contract.router_sha256_set(self._exceptions()) if self._exceptions() else "",
                    "changed": False,
                    "restart": False,
                }
            if remaining:
                payload = json.dumps({"exceptions": remaining}, indent=1)
                digest = scrape_contract.router_sha256_set(remaining)
                try:
                    self.router_conf.parent.mkdir(parents=True, exist_ok=True)
                    _atomic_write(self.router_conf, payload)
                    back = json.loads(self.router_conf.read_text(encoding="utf-8"))
                except (OSError, ValueError) as e:
                    raise GuestError(f"cannot write the router exception at {self.router_conf}: {e}") from e
                if scrape_contract.router_sha256_set(scrape_contract.router_exceptions(back)) != digest:
                    raise GuestError(f"router exception read back as {back}, expected {payload}")
                self.router = {"exceptions": remaining}
                self._request_firewall_reload(digest)
            else:
                try:
                    self.router_conf.unlink(missing_ok=True)
                except OSError as e:
                    raise GuestError(f"cannot remove the router exception at {self.router_conf}: {e}") from e
                self.router = {"exceptions": []}
                # "none" names the request file; the script's empty-set path
                # cleans every request file once it has installed no exception.
                self._request_firewall_reload("none")
                digest = ""
        self._log("armarium-nft", f"router exception removed: {host} port {port}; armarium-nft.path reinstalls the rules")
        return {"removed": True, "host": host, "port": port, "sha256": digest, "changed": True, "restart": False}

    def model_probe(self, models_url: str = "") -> dict:
        """Call the model router with the one key this box was built with, and report what came back."""
        url = str(models_url or "").strip()
        if not self._exceptions():
            out = scrape_contract.model_probe(
                url,
                self.api_key,
                blocked=(
                    "this box has no router exception yet: the app pushes it on the worker's own pass and "
                    f"nothing has done so since this boot, so nothing inside the guest can reach {url}. "
                    "Normal on a box that has not been given work yet; if the worker is up, `make sync` "
                    "and re-ask"
                ),
            )
            out["router_pushed"] = False
            return out
        out = scrape_contract.model_probe(url, self.api_key)
        out["router_pushed"] = True
        return out

    def router_state(self) -> dict:
        """What this box was told it may reach, as the pushed file says — not as the app hoped."""
        exceptions = self._exceptions()
        if not exceptions:
            return {"pushed": False, "exceptions": []}
        return {
            "pushed": True,
            "exceptions": [
                {
                    "host": str(e.get("host") or ""),
                    "addrs": [str(a) for a in e.get("addrs") or []],
                    "port": int(e.get("port") or 0),
                    "pushed_utc": str(e.get("pushed_utc") or ""),
                    "sha256": scrape_contract.router_sha256(str(e.get("host") or ""), e.get("addrs") or [], int(e.get("port") or 0)),
                }
                for e in exceptions
            ],
        }

    # --- adapters ---------------------------------------------------------

    def apply_adapter(self, site_id: str, source: str, digest: str = "", *, note: str = "") -> dict:
        """Take one adapter's source, check it *here*, load it, then report what is in memory."""
        problems = check_source(source)
        mine = adapter_sha256(source)
        if not problems and digest and digest != mine:
            problems = [f"digest mismatch: sent {digest[:12]}, these bytes hash to {mine[:12]}"]
        if problems:
            raise GuestError(f"adapter {site_id} refused: " + "; ".join(problems), status=scrape_contract.GUEST_REFUSED_S)
        try:
            adapter = REGISTRY.load_text(site_id, source)
        except AdapterRejected as e:
            raise GuestError("; ".join(e.problems), status=scrape_contract.GUEST_REFUSED_S) from e
        self.refused_adapters.pop(site_id, None)
        target = self.state_dir / "adapters"
        target.mkdir(parents=True, exist_ok=True)
        try:
            (target / f"{site_id}.py").write_text(source, encoding="utf-8")
        except OSError as e:
            self._log("adapters", f"{site_id} loaded but not written: {e}")
        self._log(
            "adapters",
            f"{site_id}@{adapter.adapter_version} loaded ({mine[:12]})" + (f" ({note})" if note else ""),
        )
        return {
            "site_id": site_id,
            "adapter_version": adapter.adapter_version,
            "digest": REGISTRY.digests().get(site_id, ""),
            "hosts": list(adapter.hosts),
            "from_file": str(target / f"{site_id}.py"),
        }

    # --- the adapter pipeline ---------------------------------------------

    def evidence(self, payload: dict) -> dict:
        """Fetch the pages an adapter has to be written from, with no adapter in sight."""
        url = str(payload.get("url") or (payload.get("urls") or [""])[0] or "").strip()
        extra = [str(u).strip() for u in (payload.get("extra") or ()) if str(u).strip()]
        if not url:
            raise GuestError("evidence request names no url", status=422)
        try:
            # no adapter yet, so the profile is named after the site the pages come from: the same
            # site id the drafted adapter will carry, so the evidence renders warm the profile the
            # scrape will reuse
            with self.fetcher(site=scrape_contract.site_id_for(url)) as fetch:
                out = guest_evidence.gather(
                    fetch,
                    url,
                    limit=int(payload.get("limit") or 0),
                    budget_s=float(payload.get("budget_s") or 0) or None,
                    render=bool(payload.get("render")),
                    pacer=self.pacer,
                    sleep=self.sleep,
                    extra=extra,
                )
        except guest_evidence.Refused as e:
            raise GuestError(str(e), status=409) from e
        except ValueError as e:
            raise GuestError(str(e), status=422) from e
        self._log(
            "evidence",
            f"{url}: {len(out.get('pages') or [])} page(s) for a draft" + (f" ({len(extra)} asked for by a draft)" if extra else ""),
        )
        return out

    def check_adapter(self, payload: dict, *, timeout_s: float | None = None) -> dict:
        """Run a drafted adapter over the pages it was drafted from, and report what came out.

        This is the only place a draft is executed anywhere: the app sends the draft home to be graded
        precisely so that it does not have to. `executes=True` is that sentence in code.
        """
        try:
            return guest_evidence.run_check(
                str(payload.get("source") or ""),
                list(payload.get("pages") or []),
                url=str(payload.get("url") or ""),
                site_id=str(payload.get("site_id") or ""),
                timeout_s=float(timeout_s or payload.get("timeout_s") or 0) or guest_evidence.DEFAULT_CHECK_TIMEOUT_S,
                rendering=self.browser.installed,
                executes=True,
            )
        except ValueError as e:
            raise GuestError(str(e), status=422) from e

    def _log(self, unit: str, message: str) -> None:
        """journald gets the line; the ring is the last 200 of them."""
        self.journal.append({"ts": time.time(), "unit": unit, "message": message})
        self.journal = self.journal[-200:]
        print(f"{unit}: {message}", file=sys.stderr, flush=True)

    # --- fetching ---------------------------------------------------------

    def fetcher(self, adapter=None, *, site: str = "") -> HttpFetcher:
        return HttpFetcher(
            proxy=self.proxy,
            browser=self.browser,
            needs_browser=bool(getattr(adapter, "needs_browser", False)),
            site=site or str(getattr(adapter, "site_id", "") or ""),
        )

    # --- the four endpoints ------------------------------------------------

    def healthz(self) -> dict:
        directory = self.state_dir / "adapters"
        return {
            "ok": True,
            "agent_version": AGENT_VERSION,
            "boot": self.boot,
            "adapters": {sid: a.adapter_version for sid, a in REGISTRY.items()},
            "adapter_digests": REGISTRY.digests(),
            "refused_adapters": {s: p for s, p in self.refused_adapters.items() if (directory / f"{s}.py").exists()},
            "router": self.router_state(),
            "pacer": self.pacer.to_dict(),
            "firewall": self.firewall_state(),
            "agents": {
                "pi": shutil.which(self.pi_bin) or "not installed",
                "browser": (shutil.which(self.browser.bin) if self.browser else "") or "not installed",
                "screen": ("yes" if self.browser and self.browser.screen.available else "no Xvfb"),
                "blocklist": (os.environ.get(env.BLOCKLIST_ENV) or env.GUEST_BLOCKLIST),
                "key": bool(self.api_key),
                "key_sha256": scrape_contract.key_sha256(self.api_key),
                "config": str(self.config_root),
                "briefs": sorted(p.stem for p in (self.config_root / "roles").glob("*.md"))
                if (self.config_root / "roles").is_dir()
                else [],
                "router": self.router_state(),
                "router_sha256": scrape_contract.router_sha256_set(self._exceptions()) if self._exceptions() else "",
                "runs": len(self.agent_runs),
                "last": self.agent_runs[-1] if self.agent_runs else None,
                "live": self.live_runs(),
            },
            "uptime_s": round(time.time() - self.started, 1),
        }

    def firewall_state(self) -> dict:
        try:
            raw = json.loads(Path(self.firewall_state_path).read_text(encoding="utf-8"))
        except OSError, ValueError:
            return {
                "active": False,
                "reason": f"nothing recorded at {self.firewall_state_path}: {FIREWALL_UNIT} has not reported this boot",
            }
        return raw if isinstance(raw, dict) else {"active": False, "reason": "unreadable state file"}

    # --- translation agents ------------------------------------------------

    def _agent_cap(self, payload: dict) -> int:
        """How many `pi` runs may be inside at once, as this dispatch's provider says."""
        provider = payload.get("provider") if isinstance(payload.get("provider"), dict) else {}
        try:
            cap = int(provider.get("agent_concurrency") or 0)
        except TypeError, ValueError:
            cap = 0
        return cap if cap > 0 else translate_contract.DEFAULT_CONCURRENCY

    def _take_agent_slot(self, cap: int) -> None:
        with self._agent_cond:
            while self._agent_active >= cap:
                self._agent_cond.wait()
            self._agent_active += 1

    def _give_agent_slot(self) -> None:
        with self._agent_cond:
            self._agent_active -= 1
            self._agent_cond.notify_all()

    def live_runs(self) -> list[dict]:
        """What this box is running or about to run, oldest first: the app's proof a cancel landed.

        A dispatch still waiting for a slot is in here too. It has no process to kill yet, but the
        app reading an empty box as "nothing is out" and handing the chapter back is how a run the
        operator killed gets started anyway the moment a slot frees.
        """
        with self._live_lock:
            waiting = [
                {"job_id": job_id[:12], "role": role, "seconds": 0.0, "bound_s": 0.0, "queued": True}
                for job_id, role in self._queued.items()
            ]
            running = [
                {
                    "job_id": job_id[:12],
                    "role": str(run["role"]),
                    "seconds": round(time.time() - float(run["started"]), 1),
                    "bound_s": run["bound"],
                    "queued": False,
                }
                for job_id, run in sorted(self._live.items(), key=lambda kv: float(kv[1]["started"]))
            ]
        return waiting + running

    def cancel(self, job_id: str = "", *, all_live: bool = False, force: bool = False) -> dict:
        """Kill the run(s) this box is inside, so the app need not wait their bound out.

        A killed run posts nothing home: the app has already decided what its chapter owes, and a
        draft cut short is not that answer. Idempotent, and honest about what it found —
        `cancelled` is what died, `live` what is still out — so a caller that must know can ask
        again, `force` escalating to SIGKILL for a run that ignored the first.
        """
        with self._live_lock:
            found = dict(self._live) if all_live else ({job_id: self._live[job_id]} if job_id in self._live else {})
            waiting = dict(self._queued) if all_live else ({job_id: self._queued[job_id]} if job_id in self._queued else {})
            doomed = {}
            for id_, run in found.items():
                # A run that already ended is not this box's to kill, and marking it cancelled would
                # poison the next dispatch of the same job id.
                if run["proc"].poll() is None:
                    doomed[id_] = run
            for id_ in [*doomed, *waiting]:
                self._cancelled.add(id_)
        killed = [id_[:12] for id_, run in doomed.items() if _signal_group(run["proc"], force=force)]
        killed += [id_[:12] for id_ in waiting if id_ not in doomed]
        gone = [id_[:12] for id_ in found if id_ not in doomed]
        return {"cancelled": killed, "already_gone": gone, "force": bool(force), "live": [r["job_id"] for r in self.live_runs()]}

    def _queue(self, job_id: str, role: str) -> None:
        """Say a dispatch is on its way, before it waits for a slot: it is out as far as the app cares."""
        with self._live_lock:
            # A mark left by a cancel of an earlier run of this same id must not condemn this one.
            self._cancelled.discard(job_id)
            self._queued[job_id] = role

    def _dequeued(self, job_id: str) -> None:
        with self._live_lock:
            self._queued.pop(job_id, None)

    def _spawn(self, cmd: list[str], work: Path, pi_env: dict[str, str], events, job_id: str, role: str, bound: float) -> subprocess.Popen:
        """Start `pi` in a process group of its own, and record it as live until it answers."""
        proc = subprocess.Popen(
            cmd,
            cwd=str(work),
            env=pi_env,
            stdout=events,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        with self._live_lock:
            self._live[job_id] = {"proc": proc, "role": role, "started": time.time(), "bound": bound}
        return proc

    def _forget(self, job_id: str) -> None:
        with self._live_lock:
            self._live.pop(job_id, None)

    def _take_cancelled(self, job_id: str) -> bool:
        with self._live_lock:
            marked = job_id in self._cancelled
            self._cancelled.discard(job_id)
            return marked

    def run_agent(self, payload: dict) -> dict:
        """Answer one dispatched translation job with a real `pi` run, and post the result home."""
        job_id = str(payload.get("job_id") or "")
        role = str(payload.get("role") or "")
        self._queue(job_id, role)
        self._take_agent_slot(self._agent_cap(payload))
        started = time.time()
        try:
            self._dequeued(job_id)
            if self._take_cancelled(job_id):
                # Killed while it waited for a slot, so `pi` never started and there is nothing to reap.
                self._log("armarium-agent", f"{role} run {job_id[:12]}: killed before it started")
                run = {"state": "cancelled", "reason": "the app killed this run before it started", "ok": False, "files": []}
            else:
                try:
                    bound = float(payload.get("timeout_s") or translate_contract.DEFAULT_TIMEOUT_S) or 0.0
                except TypeError, ValueError:
                    bound = 0.0
                self._prune_kept_runs(max(bound, 0.0) * 2)
                run = self._agent_run(job_id, payload)
        finally:
            self._give_agent_slot()
        run["seconds"] = round(time.time() - started, 1)
        run["job_id"] = job_id[:12]
        run["role"] = role
        self.agent_runs.append(run)
        self._log(
            "armarium-agent",
            f"{role} run {job_id[:12]}: {run.get('state')} in {run['seconds']}s"
            + (f" -> submit {run.get('status')}" if run.get("status") else ""),
        )
        return {
            "accepted": True,
            "job_id": job_id,
            "submitted": bool(run.get("ok")),
            "state": run.get("state"),
            "status": run.get("status"),
            "response": run.get("response") or {},
            "files": run.get("files") or [],
            "reason": run.get("reason") or "",
        }

    def pi_env(self, work: Path) -> dict[str, str]:
        spawn = {k: v for k, v in os.environ.items() if k in PI_ENV_NAMES}
        for name, value in (self.pi_env_extra or {}).items():
            spawn[str(name)] = str(value)
        spawn.update({KEY_ENV: self.api_key, "HOME": str(work), "PYTHONPATH": env.GUEST_REPO})
        return spawn

    def _prune_kept_runs(self, protect_s: float) -> int:
        """Sweep the evidence of old failed runs; see `KEEP_FAILED_RUNS`. Returns what it deleted."""
        buckets = [self.jobs_dir, self.agent_root, self.state_dir]
        pruned = 0
        cutoff = time.time() - max(protect_s, 0.0)

        def mtime(p: Path) -> float:
            try:
                return p.stat().st_mtime
            except OSError:
                return 0.0

        for d in buckets:
            try:
                entries = [p for p in d.iterdir() if p.is_dir() and (d != self.state_dir or p.name.startswith("events."))]
            except OSError:
                continue
            entries.sort(key=mtime, reverse=True)
            for old in entries[KEEP_FAILED_RUNS:]:
                if mtime(old) > cutoff:
                    continue
                shutil.rmtree(old, ignore_errors=True)
                if not old.exists():
                    pruned += 1
        if pruned:
            self._log("armarium-agent", f"swept {pruned} kept run directory(ies) out of tmpfs")
        return pruned

    def _agent_run(self, job_id: str, payload: dict) -> dict:
        """The run itself, one slot held. Refusals leave a dict; nothing here retries."""
        role = str(payload.get("role") or "")
        if role not in translate_contract.ROLE_OUTPUTS:
            raise GuestError(f"this box runs no {role!r} role", status=422)
        tools = [str(t) for t in payload.get("tools") or []]
        if not tools:
            raise GuestError(f"job for {role} names no tools", status=422)
        forbidden = sorted(set(tools) - translate_contract.PI_TOOLS)
        if forbidden:
            raise GuestError(f"role asks for {', '.join(forbidden)}", status=422)
        files = {str(k): str(v) for k, v in (payload.get("files") or {}).items()}
        if not translate_contract.has_required_input(role, files):
            raise GuestError(
                f"job for {role} has no {translate_contract.required_input(role)}: refusing to run",
                status=422,
            )
        if not shutil.which(self.pi_bin):
            raise GuestError(f"pi is not installed in this box (no {self.pi_bin!r} on PATH)", status=503)
        if not self._exceptions():
            raise GuestError(
                "no router exception installed: the agents cannot reach the model",
                status=409,
            )
        brief = self.config_root / f"roles/{role}.md"
        if not brief.is_file():
            raise GuestError(f"this image has no brief for {role} at {brief}", status=422)
        provider = payload.get("provider") or {}
        base = str(provider.get("base_url") or "").strip()
        model = str(provider.get("model") or "").strip()
        if not base.startswith("http") or not model:
            raise GuestError(
                f"job names base {base!r} and model {model!r}: the agents would be pointed at nothing",
                status=422,
            )
        if not self.api_key:
            raise GuestError(f"no {KEY_ENV} in the guest environment: the agents have no key", status=503)
        submit_to = str(payload.get("submit_to") or self.submit_url or "").rstrip("/")
        if not submit_to:
            raise GuestError("no submit address: the result would have nowhere to go", status=422)
        template = self.config_root / "models.json.in"
        if not template.is_file():
            raise GuestError(f"this image has no {template}", status=422)

        work = Path(tempfile.mkdtemp(prefix=f"{job_id[:12]}.", dir=self.jobs_dir))
        agent_dir = self.agent_root / job_id[:12]
        keep = False
        events_dir = self.state_dir / f"events.{job_id[:12]}.{int(time.time())}"
        events_dir.mkdir(parents=True, exist_ok=True)
        events_path = events_dir / "pi.jsonl"
        agent_dir.mkdir(parents=True, exist_ok=True)
        try:
            for rel, text in files.items():
                target = _inside(work, rel)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8")

            def _room(key: str, setting: str, default: int) -> int:
                try:
                    value = int(provider.get(key) or 0)
                except TypeError, ValueError:
                    value = 0
                if value > 0:
                    return value
                try:
                    return int(os.environ.get(setting) or 0) or default
                except TypeError, ValueError:
                    return default

            context = _room("context_window", CONTEXT_ENV, PI_DEFAULT_CONTEXT)
            max_tokens = _room("max_output_tokens", MAX_TOKENS_ENV, max(context - PI_OUTPUT_MARGIN, 1))
            template_text = template.read_text(encoding="utf-8")
            if KEY_PLACEHOLDER not in template_text:
                raise GuestError(
                    f"{template} has no {KEY_PLACEHOLDER}: refusing to run a model file that may hold a key",
                    status=500,
                )
            rendered = (
                template_text.replace(BASE_PLACEHOLDER, base)
                .replace(MODEL_PLACEHOLDER, model)
                .replace(CONTEXT_PLACEHOLDER, str(context))
                .replace(MAX_TOKENS_PLACEHOLDER, str(max_tokens))
            )
            try:
                declared = json.loads(rendered)["providers"]["armarium"]["models"][0]
            except (ValueError, KeyError, TypeError) as e:
                raise GuestError(f"{template} renders to something pi cannot read: {e}", status=500) from e
            if not int(declared.get("maxTokens") or 0):
                raise GuestError(f"{template} declares no maxTokens", status=500)
            if KEY_PLACEHOLDER not in rendered or any(p in rendered for p in PLACEHOLDERS):
                raise GuestError(f"{template} did not render: refusing to run a model file that may hold a key", status=500)
            (agent_dir / "models.json").write_text(rendered, encoding="utf-8")
            os.chmod(agent_dir / "models.json", 0o600)
            cmd = [
                self.pi_bin,
                "--agent-dir",
                str(agent_dir),
                "--model",
                f"armarium/{model}",
                "--api-key",
                self.api_key,
                *DEFAULT_PI_FLAGS,
                "--system-prompt",
                str(brief),
                "--tools",
                ",".join(tools),
                files.get("brief.md") or "Translate chapter.md into English. Write draft.md.",
            ]
            pi_env = self.pi_env(work)
            timeout_s = float(payload.get("timeout_s") or translate_contract.DEFAULT_TIMEOUT_S)
            with events_path.open("wb") as events:
                proc = self._spawn(cmd, work, pi_env, events, job_id, role, timeout_s)
                try:
                    _, stderr_bytes = proc.communicate(timeout=timeout_s if timeout_s > 0 else None)
                except subprocess.TimeoutExpired:
                    # The bound is this box's to enforce: the whole group goes, so a `pi` that
                    # spawned a child does not outlive its run. Then it is reported the way it
                    # always was — the exception leaves the run unanswered, as `subprocess.run` left it.
                    _signal_group(proc, force=True)
                    with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                        proc.wait(timeout=BOUND_KILL_S)
                    raise
                finally:
                    self._forget(job_id)
                if self._take_cancelled(job_id):
                    return {"state": "cancelled", "reason": "the app killed this run", "ok": False, "files": []}
                returncode = proc.returncode
                stderr = (stderr_bytes or b"").decode("utf-8", "replace").strip()
            produced = {}
            for want in payload.get("expects") or translate_contract.ROLE_OUTPUTS.get(role, []):
                if want.endswith("/"):
                    produced.update(_tree_out(work, want))
                    continue
                path = work / want
                if path.is_file():
                    produced[want] = path.read_text(encoding="utf-8", errors="replace")
            events_log = _read_events(events_path)
            if returncode != 0 and not produced:
                keep = True
                reason = f"pi exited {returncode}: {stderr[-300:] or 'no stderr'}"
                self._log("armarium-agent", f"{role} run {job_id[:12]} kept {work} after failure")
                return {
                    "state": "failed",
                    "reason": reason,
                    "kept": str(work),
                    "events": str(events_dir / "pi.jsonl"),
                    "ok": False,
                }
            refusal = "" if produced else translate_contract.model_error(events_log)
            if refusal:
                keep = True
                self._log("armarium-agent", f"{role} run {job_id[:12]} kept {work}: the endpoint refused the call")
            if not keep:
                with contextlib.suppress(shutil.Error):
                    shutil.rmtree(work, ignore_errors=True)
            result = {
                "job_id": payload.get("job_id"),
                "role": role,
                "novel_id": payload.get("novel_id"),
                "chapter_id": payload.get("chapter_id"),
                "revision_id": payload.get("revision_id"),
                "library_digest": payload.get("library_digest"),
                "files": produced,
                "events": events_log,
            }
            if refusal:
                result["model_error"] = refusal
            if keep:
                result["kept"] = str(work)
            try:
                r = httpx.post(
                    submit_to,
                    json=result,
                    timeout=httpx.Timeout(
                        connect=SUBMIT_CONNECT_S,
                        read=SUBMIT_READ_S,
                        write=SUBMIT_READ_S,
                        pool=SUBMIT_CONNECT_S,
                    ),
                    headers={"Authorization": f"Bearer {self.token}"},
                )
            except httpx.HTTPError as e:
                return {
                    "state": "unsubmitted",
                    "reason": f"submit failed: {type(e).__name__}: {e}",
                    "files": sorted(produced),
                    "ok": False,
                }
            body = r.json() if r.content else {}
            accepted = r.status_code < 400 and body.get("ok") is not False
            return {
                "state": "done" if accepted else "refused",
                "status": r.status_code,
                "response": body,
                "files": sorted(produced),
                "usage": translate_contract.usage(events_log),
                "reason": str(body.get("error") or body.get("reason") or ""),
                "ok": accepted,
            }
        finally:
            if not keep:
                with contextlib.suppress(OSError):
                    events_path.unlink()
                with contextlib.suppress(OSError):
                    events_dir.rmdir()
            if not keep:
                with contextlib.suppress(shutil.Error):
                    shutil.rmtree(work, ignore_errors=True)
                with contextlib.suppress(shutil.Error):
                    shutil.rmtree(agent_dir, ignore_errors=True)

    def probe(self, url: str, adapter_id: str | None = None) -> dict:
        """The chapter list, on its own: a page a reader spends ten seconds on, not a visit.

        Charged to the pacer but not waited on. The visit that follows has already claimed the site's
        slot in the app, so this is not a second visit to gate — but it is a second request to the
        site, and a pacer that has not seen it schedules the next ask too soon.
        """
        self.probes.append(url)
        adapter = _adapter_for(url, adapter_id)
        with self.fetcher(adapter) as fetch:
            host = scrape_contract.host_of(url)
            if host:
                self.pacer.settle(host)
            pr = adapter.probe(fetch, url)
        scrape_contract.cache_probe(self.probe_cache, adapter, url, pr, lock=self._lock)
        self._save_probe_cache()
        return scrape_contract.probe_summary(pr, adapter)

    def scrape(self, payload: dict) -> dict:
        self.dispatches.append(payload)
        url = str(payload.get("url") or "")
        adapter = _adapter_for(url, payload.get("adapter"))
        submit_to = str(payload.get("submit_to") or self.submit_url or "").rstrip("/")
        if not submit_to:
            raise GuestError("no submit target (payload submit_to or ARMARIUM_SUBMIT_URL)", status=422)
        if not self.token:
            raise GuestError(
                "ARMARIUM_SUBMIT_TOKEN is unset: refusing to scrape with nowhere authenticated to submit to",
                status=409,
            )
        try:
            with self.fetcher(adapter) as fetch:
                body = scrape_contract.run_scrape(
                    adapter, fetch, payload, pacer=self.pacer, sleep=self.sleep, probe_cache=self.probe_cache, probe_cache_lock=self._lock
                )
        except Blocked as e:
            said = "the site did not answer" if e.status is None else "the site refused us"
            raise GuestError(f"{said}: {e}", status=409) from e
        except FetchError as e:
            raise GuestError(f"fetch failed: {e}", status=502) from e
        finally:
            # A fresh probe inside a failed scrape is still a probe the site answered.
            self._save_probe_cache()
        self.pacer.save(self.pacing_path)
        try:
            r = httpx.post(
                f"{submit_to}/machine/scrape",
                json=body,
                timeout=httpx.Timeout(
                    connect=SUBMIT_CONNECT_S,
                    read=SUBMIT_READ_S,
                    write=SUBMIT_READ_S,
                    pool=SUBMIT_CONNECT_S,
                ),
                headers={"Authorization": f"Bearer {self.token}"},
            )
        except httpx.HTTPError as e:
            raise GuestError(f"submit failed: {type(e).__name__}: {e}", status=502) from e
        self._log(
            "armarium-agent",
            f"submitted novel {payload.get('novel_id')}: {len(body['chapters'])} chapter(s) -> {r.status_code}",
        )
        return {
            "submitted": r.status_code < 400,
            "status": r.status_code,
            "chapters": len(body["chapters"]),
            "response": r.json() if r.content else {},
        }


def _signal_group(proc: subprocess.Popen, *, force: bool = False) -> bool:
    """Signal a run's whole process group, so a `pi` that spawned children dies with it.

    False when there was nothing to signal. The run's own thread reaps it: waiting here too would
    race the `communicate` that is already reading its pipes.
    """
    if proc.poll() is not None:
        return False
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL if force else signal.SIGTERM)
    except OSError:
        return False
    return True


def _inside(root: Path, rel: str) -> Path:
    """A job file's path, resolved *inside* the run directory or refused."""
    given = Path(str(rel))
    if given.is_absolute() or ".." in given.parts or not str(rel).strip():
        raise GuestError(f"job file {rel!r} is not a relative path", status=422)
    target = (root / given).resolve()
    if root.resolve() not in target.parents:
        raise GuestError(f"job file {rel!r} resolves outside the run directory", status=422)
    return target


def _tree_out(root: Path, prefix: str) -> dict[str, str]:
    """Every file under `prefix` in the run directory, keyed by its relative path."""
    out: dict[str, str] = {}
    base = root / prefix.rstrip("/")
    if not base.is_dir():
        return out
    for path in sorted(base.rglob("*")):
        if path.is_file():
            out[path.relative_to(root).as_posix()] = path.read_text(encoding="utf-8", errors="replace")
    return out


def _read_events(path: Path) -> list[dict]:
    out: list[dict] = []
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for line in raw.splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict):
            out.append(e)
    return out


def _adapter_for(url: str, adapter_id: str | None = None):
    named = REGISTRY.get(str(adapter_id or ""))
    if named is not None:
        return named
    for adapter in REGISTRY.values():
        if adapter.matches(url):
            return adapter
    raise GuestError(
        f'no adapter matches {url!r} (name one with "adapter": {", ".join(sorted(REGISTRY)) or "none installed"})',
        status=422,
    )


class _Handler(BaseHTTPRequestHandler):
    server_version = f"armarium-guest/{AGENT_VERSION}"
    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:
        del args

    # --- plumbing ---------------------------------------------------------

    @property
    def guest(self) -> Guest:
        return self.server.guest  # type: ignore[attr-defined]

    def _authed(self) -> bool:
        got = self.headers.get("authorization", "")
        return got == f"Bearer {self.guest.token}" and bool(self.guest.token)

    def _send(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict:
        n = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        try:
            data = json.loads(raw or b"{}")
        except ValueError:
            raise GuestError("body is not JSON", status=422) from None
        return data if isinstance(data, dict) else {}

    # --- routes -----------------------------------------------------------

    def do_GET(self) -> None:
        if not self._authed():
            self._send(401, {"error": "unauthorized"})
            return
        if self.path == "/guest/healthz":
            self._send(200, self.guest.healthz())
            return
        self._send(404, {"error": "no such route"})

    def do_POST(self) -> None:
        if not self._authed():
            self._send(401, {"error": "unauthorized"})
            return
        try:
            body = self._body()
            if self.path == "/guest/router":
                self._send(
                    200,
                    self.guest.apply_router(
                        str(body.get("host") or ""),
                        list(body.get("addrs") or []),
                        body.get("port", 443),
                        str(body.get("note") or ""),
                    ),
                )
            elif self.path == "/guest/router/remove":
                self._send(200, self.guest.remove_router(str(body.get("host") or ""), body.get("port", 443)))
            elif self.path == "/guest/model_probe":
                self._send(200, self.guest.model_probe(str(body.get("models_url") or "")))
            elif self.path == "/guest/adapter":
                self._send(
                    200,
                    self.guest.apply_adapter(
                        str(body.get("site_id") or ""),
                        str(body.get("source") or ""),
                        str(body.get("digest") or ""),
                        note=str(body.get("note") or ""),
                    ),
                )
            elif self.path == "/dispatch/evidence":
                self._send(200, self.guest.evidence(body))
            elif self.path == "/guest/adapter/check":
                self._send(
                    200,
                    self.guest.check_adapter(body, timeout_s=float(body.get("timeout_s") or 180.0)),
                )
            elif self.path == "/dispatch/probe":
                self._send(200, self.guest.probe(str(body.get("url") or ""), body.get("adapter") or None))
            elif self.path == "/dispatch/scrape":
                self._send(200, self.guest.scrape(body))
            elif self.path == translate_contract.DISPATCH_PATH:
                self._send(202, self.guest.run_agent(body))
            elif self.path == "/guest/cancel":
                self._send(
                    200,
                    self.guest.cancel(
                        str(body.get("job_id") or ""),
                        all_live=bool(body.get("all")),
                        force=bool(body.get("force")),
                    ),
                )
            else:
                self._send(404, {"error": "no such route"})
        except GuestError as e:
            self._send(e.status, {"error": e.reason})
        except (NoBrowser, BrowserBusy) as e:
            self._send(503, {"error": str(e)})
        # `Blocked` is the site refusing (409, the novel is blocked); a plain `FetchError` is
        # this box failing to fetch (502, transient) — the same split `scrape()` makes, so a
        # probe cannot turn a missing browser driver into a blocked novel. `Blocked` subclasses
        # `FetchError`, so it must be caught first.
        except Blocked as e:
            self._send(409, {"error": str(e)})
        except FetchError as e:
            self._send(502, {"error": str(e)})


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    DROPPED = (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, TimeoutError)

    def handle_error(self, request, client_address) -> None:
        if isinstance(sys.exc_info()[1], self.DROPPED):
            return
        super().handle_error(request, client_address)

    def __init__(self, addr: tuple[str, int], guest: Guest) -> None:
        super().__init__(addr, _Handler)
        self.guest = guest


def from_env() -> Guest:
    state = os.environ.get("ARMARIUM_GUEST_STATE") or "/var/lib/armarium"
    proxy = (os.environ.get("ARMARIUM_GUEST_PROXY") or "").strip() or None
    router_file = (os.environ.get("ARMARIUM_ROUTER_EXCEPTION") or "").strip()
    config = (os.environ.get("ARMARIUM_GUEST_AGENT_CONFIG") or "").strip()
    return Guest(
        token=(os.environ.get("ARMARIUM_SUBMIT_TOKEN") or "").strip(),
        router_conf=Path(router_file) if router_file else None,
        submit_url=(os.environ.get("ARMARIUM_SUBMIT_URL") or "").strip(),
        proxy=proxy,
        state_dir=Path(state),
        pi_bin=(os.environ.get("ARMARIUM_GUEST_PI_BIN") or "pi").strip() or "pi",
        config_root=Path(config) if config else Path(GUEST_AGENT_CONFIG),
        api_key=(os.environ.get(KEY_ENV) or "").strip(),
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Armarium scraper VM agent")
    ap.add_argument("--bind", default=os.environ.get("ARMARIUM_GUEST_BIND", "0.0.0.0"))
    ap.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("ARMARIUM_GUEST_PORT") or DEFAULT_GUEST_PORT),
    )
    ap.add_argument("--token", default=None)
    ap.add_argument("--submit-url", default=None)
    ap.add_argument("--proxy", default=None)
    ap.add_argument("--state-dir", default=None)
    ap.add_argument("--print-version", action="store_true")
    args = ap.parse_args(argv)
    if args.print_version:
        print(
            json.dumps(
                {
                    "agent_version": AGENT_VERSION,
                    "adapters": {s: a.adapter_version for s, a in REGISTRY.items()},
                }
            )
        )
        return 0
    guest = from_env()
    if args.token is not None:
        guest.token = args.token
    if args.submit_url is not None:
        guest.submit_url = args.submit_url
    if args.proxy is not None:
        guest.proxy = args.proxy or None
    if args.state_dir is not None:
        guest.state_dir = Path(args.state_dir)
        guest.state_dir.mkdir(parents=True, exist_ok=True)
        guest.pacing_path = guest.state_dir / "pacing.json"
        guest.pacer = Pacer.load(guest.pacing_path)
        guest._load_probe_cache()
    if not guest.token:
        print("ARMARIUM_SUBMIT_TOKEN is empty: every request would be refused (401 anyway)", file=sys.stderr)
        return 2
    server = _Server((args.bind, args.port), guest)
    print(
        f"armarium-agent {AGENT_VERSION} on {args.bind}:{args.port}; adapters "
        f"{', '.join(sorted(REGISTRY)) or 'none'}; proxy {guest.proxy or 'direct'}",
        file=sys.stderr,
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
