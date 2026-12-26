"""Mock scraper VM: the guest half of the dispatch/submit contract."""

from __future__ import annotations

import hmac
import json
import random
import shutil
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any

import httpx

from adapters.base import Blocked, FetchError
from adapters.registry import AdapterRejected, check_source
from adapters.registry import sha256 as adapter_sha256
from app import guest_evidence, scrape_contract, translate_contract
from app.fetch import HttpFetcher
from app.guest import agent as guest_agent
from app.pacing import Pacer
from test.mocks import pi
from test.mocks.http import QuietServer

PACER_SEED = 20240607


class SimClock:
    """The guest's clock, which moves when it says it slept.

    Tests must not sleep for real, but a pacer whose slots are reserved and never drained thinks
    time is frozen, and a visit then looks like it ran out of budget having done no work.
    """

    def __init__(self) -> None:
        self.t = time.monotonic()
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self.t

    def advance(self, seconds: float) -> None:
        with self._lock:
            self.t += max(0.0, float(seconds))


class MockVM:
    def __init__(
        self,
        *,
        site: Any = None,
        token: str = "vm-token",
        adapter: Any = None,
        state_dir: Path | None = None,
        model_key: str = "mock-model-key",
        rendering: bool = True,
    ) -> None:
        self.token = token
        self.site = site
        self.model_key = model_key
        self.adapter = adapter or guest_agent.REGISTRY["shape_a"]
        # The image ships chromium, so the mock box says it can render; the no-browser world is a
        # test's to ask for, not the default the suite should drift into.
        self.rendering = rendering
        self.state_dir = state_dir or Path("/tmp/armarium-vm")
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._router_exceptions: dict[tuple[str, int], dict] = {}
        self._router_installed_exceptions: dict[tuple[str, int], dict] = {}
        self.router_lag_s = 0.0
        self.evidence_calls = 0
        self.evidence_limits: list[int] = []
        self.evidence_renders: list[bool] = []
        self.evidence_extra: list[list[str]] = []
        self.adapters: dict[str, str] = {}
        self.adapter_versions: dict[str, str] = {}
        self.refused_adapters: dict[str, list[str]] = {}
        self.adapter_sources: dict[str, str] = {}
        self.pacer_path = self.state_dir / "pacing.json"
        # Seeded: how many chapters fit in a visit is a draw, and a double that changes
        # shape between runs makes a test pass or fail on luck rather than on behaviour.
        self.clock = SimClock()
        self.pacer = Pacer.load(self.pacer_path, rng=random.Random(PACER_SEED), clock=self.clock)
        self.probe_cache: dict = {}
        self.journal: list[dict] = []
        self.dispatches: list[dict] = []
        self.probes: list[str] = []
        self.submits: list[dict] = []
        self.submit_statuses: list[int] = []
        self.translate_jobs: list[dict] = []
        self.agent_results: list[dict] = []
        self.agent_submit_statuses: list[int] = []
        self.agent_submit_replies: list[dict] = []
        self.pi_script: dict[str, pi.PiRun | None] = {}
        self.agent_version = guest_agent.AGENT_VERSION
        # The box's identity, which healthz reports and the app keys its "the guest refused these bytes"
        # memory on. A test that replaces the box gives it a new one.
        self.boot = f"mock@{time.time():.0f}"
        self.pi_error: str = ""
        self.faults: dict[str, Any] = {
            "reject_token": False,
            "fail_scrape": None,
            "fail_check": False,
            "no_submit": False,
            "no_agent_submit": False,
            "wrong_job_id": False,
            "agent_without_router": False,
            "no_pi": False,
            # A run that stays live until it is cancelled or `agent_hang_s` passes, so a test can
            # have something out to the box the way a real guest has one.
            "agent_hang": False,
        }
        self.agent_hang_s = 60.0
        self.live: dict[str, dict] = {}
        self._live_lock = threading.Lock()
        self.cancelled: list[str] = []
        self._server: QuietServer | None = None
        self._thread: threading.Thread | None = None
        self._last_probe: dict | None = None

    # --- lifecycle --------------------------------------------------------

    def start(self) -> MockVM:
        self._server = QuietServer(("127.0.0.1", 0), _Handler)
        self._server.vm = self  # type: ignore[attr-defined]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    def __enter__(self) -> MockVM:
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()

    @property
    def port(self) -> int:
        assert self._server is not None
        return self._server.server_address[1]

    @property
    def host(self) -> str:
        return "127.0.0.1"

    @property
    def router_exception(self) -> dict | None:
        """The pushed exception, for tests that push one; None when none is pushed."""
        return next(iter(self._router_exceptions.values()), None)

    @router_exception.setter
    def router_exception(self, value: dict | None) -> None:
        self._router_exceptions = {}
        if isinstance(value, dict) and value.get("host"):
            self._router_exceptions[(str(value["host"]).lower(), int(value.get("port") or 443))] = dict(value)

    @property
    def router_installed(self) -> dict | None:
        return next(iter(self._router_installed_exceptions.values()), None)

    @router_installed.setter
    def router_installed(self, value: dict | None) -> None:
        self._router_installed_exceptions = {}
        if isinstance(value, dict) and value.get("host"):
            self._router_installed_exceptions[(str(value["host"]).lower(), int(value.get("port") or 443))] = dict(value)

    def _settle_router(self) -> None:
        """Install pushed exceptions once the reload lag has passed — the path unit, in miniature."""
        for key, pushed in list(self._router_exceptions.items()):
            installed = self._router_installed_exceptions.get(key)
            if installed and installed.get("addrs") == pushed.get("addrs"):
                continue
            if time.monotonic() - float(pushed.get("pushed_mono") or 0.0) >= self.router_lag_s:
                self._router_installed_exceptions[key] = {**pushed, "addrs": list(pushed["addrs"])}

    def firewall(self) -> dict:
        self._settle_router()
        installed = list(self._router_installed_exceptions.values())
        return {
            "active": True,
            "summary": "nftables inet armarium: proxy-only egress, 2 exceptions",
            "egress": {
                "proxy_only": True,
                "deny_private": True,
                "deny_direct_80_443": True,
                "router_exception": ", ".join(f"{e['port']} to {','.join(e['addrs'])} ({e['host']})" for e in installed) or "none",
                "router_sha256": self.installed_router_sha(),
                "router_exceptions": [
                    {
                        "host": e["host"],
                        "addrs": list(e["addrs"]),
                        "port": e["port"],
                        "sha256": scrape_contract.router_sha256(e["host"], e["addrs"], e["port"]),
                    }
                    for e in installed
                ],
                "hosts_pin": ", ".join(f"{e['host']} -> {', '.join(e['addrs'])}" for e in installed) or "none",
                "app_exception": "172.17.0.4:8791",
                "dns_via_proxy": True,
            },
        }

    def router_state(self) -> dict:
        """Intent: what this box was *told*, not what `nft` installed. See `installed_router`."""
        if not self._router_exceptions:
            return {"pushed": False, "exceptions": []}
        return {
            "pushed": True,
            "exceptions": [
                {
                    "host": e["host"],
                    "addrs": list(e["addrs"]),
                    "port": e["port"],
                    "pushed_utc": e.get("pushed_utc", ""),
                    "sha256": scrape_contract.router_sha256(e["host"], e["addrs"], e["port"]),
                }
                for e in self._router_exceptions.values()
            ],
        }

    def installed_router(self) -> str:
        self._settle_router()
        if not self._router_installed_exceptions:
            return "none"
        return ", ".join(f"{e['port']} to {','.join(e['addrs'])} ({e['host']})" for e in self._router_installed_exceptions.values())

    def installed_router_sha(self) -> str:
        """`router_sha256` of what the ruleset holds — see `scrape_contract.installed_router_sha`."""
        self._settle_router()
        return (
            scrape_contract.router_sha256_set(list(self._router_installed_exceptions.values())) if self._router_installed_exceptions else ""
        )

    def pushed_router_sha(self) -> str:
        """`router_sha256` of what the app *told* this box, which is the other half of the comparison."""
        return scrape_contract.router_sha256_set(list(self._router_exceptions.values())) if self._router_exceptions else ""

    def model_probe(self, models_url: str = "") -> dict:
        """`GET /models` with this box's own key — as the real guest answers."""
        url = str(models_url or "").strip()
        if self._router_exceptions:
            out = scrape_contract.model_probe(url, self.model_key)
            out["router_pushed"] = True
        else:
            out = scrape_contract.model_probe(
                url,
                self.model_key,
                blocked=(
                    "this box has no router exception yet: the app pushes it on the worker's own pass and "
                    f"nothing has done so since this boot, so nothing inside the guest can reach {url}. "
                    "Normal on a box that has not been given work yet; if the worker is up, `make sync` and "
                    "re-ask"
                ),
            )
            out["router_pushed"] = False
        return out

    def remove_router(self, host: str, port: int = 443) -> dict:
        """Take one exception out of the set, by (host, port). Idempotent."""
        host = str(host or "").strip()
        port = int(port)
        key = (host.lower(), port)
        if key not in self._router_exceptions:
            return {
                "removed": False,
                "host": host,
                "port": port,
                "sha256": self.pushed_router_sha(),
                "changed": False,
                "restart": False,
            }
        before = self.pushed_router_sha()
        del self._router_exceptions[key]
        self._router_installed_exceptions.pop(key, None)
        digest = self.pushed_router_sha()
        return {
            "removed": True,
            "host": host,
            "port": port,
            "sha256": digest,
            "changed": digest != before,
            "restart": False,
        }

    def apply_router(self, host: str, addrs: list, port: int = 443, note: str = "") -> dict:
        """Same validation as the real agent: literal addresses only, one port, one named host. Merges by (host, port)."""
        import ipaddress
        import time

        host = str(host).strip()
        if not host or any(c.isspace() for c in host):
            raise ValueError(f"router host is not a host: {host!r}")
        port = int(port)
        if not 0 < port < 65536:
            raise ValueError(f"router port out of range: {port}")
        if not addrs:
            raise ValueError("no addresses: the app resolves the router and pushes numbers")
        literals = [str(ipaddress.ip_address(str(a).strip())) for a in addrs]
        before = self.pushed_router_sha()
        self._router_exceptions[(host.lower(), port)] = {
            "host": host,
            "addrs": literals,
            "port": port,
            "note": note,
            "pushed_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "pushed_mono": time.monotonic(),
        }
        digest = self.pushed_router_sha()
        self.journal.append(
            {
                "ts": time.time(),
                "unit": "armarium-nft",
                "message": f"router exception: {host} {literals}:{port}",
            }
        )
        return {
            "applied": {"host": host, "addrs": literals, "port": port},
            "sha256": digest,
            "changed": digest != before,
            "in_effect": self.installed_router(),
            "restart": False,
        }

    def healthz(self) -> dict:
        import httpx

        r = httpx.get(
            f"http://{self.host}:{self.port}/guest/healthz",
            headers={"authorization": f"Bearer {self.token}"},
            timeout=10,
        )
        r.raise_for_status()
        return r.json()

    # --- guest behaviour --------------------------------------------------

    def _fetcher(self) -> HttpFetcher:
        return HttpFetcher()

    def last_probe(self) -> dict | None:
        return self._last_probe

    def probe(self, url: str, adapter: str | None = None) -> dict:
        """Probe, with the adapter a job *named* when it named one."""
        self.probes.append(url)
        use = guest_agent.REGISTRY.get(adapter) if adapter else None
        if use is None and adapter:
            self.journal.append(
                {
                    "ts": time.time(),
                    "unit": "armarium-batch",
                    "message": f"probe named {adapter!r}, which is not loaded here; used "
                    f"{self.adapter.site_id} instead — this mock does not refuse an unknown adapter "
                    "the way the real guest does",
                }
            )
        elif use is not None:
            self.journal.append(
                {
                    "ts": time.time(),
                    "unit": "armarium-batch",
                    "message": f"probe used the named adapter {adapter}",
                }
            )
        probe_adapter = use or self.adapter
        with self._fetcher() as fetch:
            pr = probe_adapter.probe(fetch, url)
        scrape_contract.cache_probe(self.probe_cache, probe_adapter, url, pr)
        host = scrape_contract.host_of(url)
        if host:
            self.pacer.settle(host)  # what the real guest does: counted, not waited on
        summary = {
            "site_id": probe_adapter.site_id,
            "adapter": f"{probe_adapter.site_id}@{probe_adapter.adapter_version}",
            "title": pr.meta.title,
            "author": pr.meta.author,
            "status": pr.meta.status,
            "complete": pr.meta.complete,
            "synopsis": pr.meta.synopsis,
            "chapters": [{"number": c.number, "title": c.title, "kind": c.kind, "url": c.url} for c in pr.chapters],
            "bulk_links": [link.url for link in pr.bulk_links],
            "warnings": list(pr.warnings),
        }
        self._last_probe = summary
        return summary

    def evidence(self, payload: dict) -> dict:
        """The shared gatherer, over this box's own fetcher and pacer."""
        url = str(payload.get("url") or (payload.get("urls") or [""])[0] or "").strip()
        extra = [str(u).strip() for u in (payload.get("extra") or ()) if str(u).strip()]
        if not url:
            raise ValueError("evidence request names no url")
        self.evidence_calls += 1
        self.evidence_limits.append(int(payload.get("limit") or 0))
        self.evidence_renders.append(bool(payload.get("render")))
        self.evidence_extra.append(list(extra))
        try:
            with self._fetcher() as fetch:
                out = guest_evidence.gather(
                    fetch,
                    url,
                    limit=int(payload.get("limit") or 0),
                    budget_s=float(payload.get("budget_s") or 0) or None,
                    render=bool(payload.get("render")),
                    pacer=self.pacer,
                    sleep=self.clock.advance,
                    extra=extra,
                )
        except guest_evidence.Refused as e:
            raise Blocked(str(e), status=e.status) from e
        self.journal.append(
            {
                "ts": time.time(),
                "unit": "evidence",
                "message": f"{url}: {len(out.get('pages') or [])} page(s)",
            }
        )
        return out

    def check_adapter(self, payload: dict) -> dict:
        """Run the draft over its own evidence, with the same hang guard the real box uses.

        `executes=True` is the stub standing in for the guest, which is the only thing in the system
        that runs a draft. The app sends its drafts here precisely so it does not have to.
        """
        if self.faults["fail_check"]:
            raise RuntimeError("simulated guest that never ran the check")
        out = guest_evidence.run_check(
            str(payload.get("source") or ""),
            list(payload.get("pages") or []),
            url=str(payload.get("url") or ""),
            site_id=str(payload.get("site_id") or ""),
            timeout_s=float(payload.get("timeout_s") or 0) or guest_evidence.DEFAULT_CHECK_TIMEOUT_S,
            rendering=self.rendering,
            executes=True,
        )
        self.journal.append(
            {
                "ts": time.time(),
                "unit": "armarium-batch",
                "message": (
                    f"checked {payload.get('site_id')}: {'ok' if out.get('ok') else str(len(out.get('blocking') or [])) + ' blocking'}"
                ),
            }
        )
        return out

    def apply_adapter(self, site_id: str, source: str, digest: str = "", *, note: str = "") -> dict:
        """Check the source here too, then report the digest actually loaded."""
        problems = check_source(source)
        mine = adapter_sha256(source)
        if not problems and digest and digest != mine:
            problems = [f"digest mismatch: sent {digest[:12]}, these bytes hash to {mine[:12]}"]
        if problems:
            raise ValueError(f"adapter {site_id} refused: " + "; ".join(problems))
        try:
            adapter = guest_agent.REGISTRY.load_text(site_id, source)
        except AdapterRejected as e:
            raise ValueError("; ".join(e.problems)) from e
        self.adapters[site_id] = mine
        self.adapter_versions[site_id] = adapter.adapter_version
        self.refused_adapters.pop(site_id, None)
        self.adapter_sources[site_id] = source
        self.journal.append({"ts": time.time(), "unit": "adapters", "message": f"{site_id} loaded ({mine[:12]})"})
        return {
            "site_id": site_id,
            "adapter_version": adapter.adapter_version,
            "digest": guest_agent.REGISTRY.digests().get(site_id, ""),
            "hosts": list(adapter.hosts),
        }

    def scrape(self, payload: dict) -> dict:
        """probe -> fetch (bulk-first when the site offers it) -> submit back to the app."""
        self.dispatches.append(payload)
        url = payload.get("url") or ""
        if self.faults["fail_scrape"] == "crash":
            raise RuntimeError("simulated guest crash")
        named = str(payload.get("adapter") or payload.get("adapter_id") or "") or None
        if named and named not in self.adapters:
            return self._send(
                422,
                {"error": f'no adapter matches {url!r} (name one with "adapter"; this box holds {sorted(self.adapters) or "nothing"})'},
            )
        if named:
            self.adapter = guest_agent.REGISTRY.get(named) or self.adapter
        if self.faults["fail_scrape"] == "blocked":
            raise Blocked(url, 403, "site blocked us (simulated)")
        with self._fetcher() as fetch:
            body = scrape_contract.run_scrape(
                self.adapter, fetch, payload, pacer=self.pacer, sleep=self.clock.advance, probe_cache=self.probe_cache
            )
        self.pacer.save(self.pacer_path)

        if self.faults["no_submit"]:
            # The real guest's post home failing is a 502 `GuestError`, never a bare
            # `submitted: False`: a refused post always carries its status.
            return {"submitted": False, "status": 502, "chapters": len(body["chapters"])}
        submit_to = (payload.get("submit_to") or "").rstrip("/") + "/machine/scrape"
        r = httpx.post(submit_to, json=body, headers={"Authorization": f"Bearer {self.token}"}, timeout=120.0)
        self.submit_statuses.append(r.status_code)
        self.submits.append(body)
        return {
            "submitted": r.status_code < 400,
            "status": r.status_code,
            "chapters": len(body["chapters"]),
            "response": r.json() if r.content else {},
        }

    def scripted(self, payload: dict) -> pi.PiRun | None:
        """The canned run for this job, if a test scripted one."""
        chapter, role = str(payload.get("chapter_id")), str(payload.get("role"))
        for key in (f"{role}@{chapter}", role, chapter):
            if key in self.pi_script:
                run = self.pi_script[key]
                return run if isinstance(run, pi.PiRun) else None
        return None

    def translate(self, payload: dict) -> tuple[int, dict]:
        """One agent run, as the guest would have done it."""
        if self.faults["no_pi"]:
            return 503, {"error": "pi is not installed in this box"}
        if not self.faults["agent_without_router"] and not self._router_exceptions:
            return 409, {"error": "no router exception installed: the agents cannot reach the model"}
        if self.faults["agent_without_router"]:
            return 409, {"error": "router exception installed but the address does not answer"}
        role = str(payload.get("role") or "")
        tools = [str(t) for t in payload.get("tools") or []]
        if "bash" in tools:
            return 422, {"error": "role asks for bash"}
        if role not in translate_contract.ROLE_OUTPUTS:
            return 422, {"error": f"unknown role {role!r}"}
        files = payload.get("files") or {}
        if not isinstance(files, dict) or not translate_contract.has_required_input(role, files):
            return 422, {"error": f"job for {role} has no {translate_contract.required_input(role)}"}

        if self.faults["agent_hang"]:
            return self._hang(str(payload.get("job_id") or ""), role, float(payload.get("timeout_s") or 0))

        self.translate_jobs.append(payload)
        work = self.state_dir / "jobs" / str(payload.get("job_id"))
        scripted = self.scripted(payload)
        run = pi.run(role, payload, scripted if isinstance(scripted, pi.PiRun) else None)
        produced = dict(run["files"])
        for stray in scripted.extra_files if scripted is not None else ():
            produced[stray] = "written by a model that had ideas"
        self._job_dir(work, files, produced)

        if self.faults["no_agent_submit"]:
            self.journal.append(
                {
                    "ts": time.time(),
                    "unit": "armarium-agent",
                    "message": f"run {payload['job_id'][:12]} accepted, no answer sent",
                }
            )
            return 202, {
                "accepted": True,
                "job_id": payload["job_id"],
                "submitted": False,
                "state": "unsubmitted",
                "reason": "no answer sent (fault: no_agent_submit)",
            }

        job = translate_contract.Job(
            role=role,
            novel_id=int(payload.get("novel_id") or 0),
            chapter_id=int(payload.get("chapter_id") or 0),
            revision_id=int(payload.get("revision_id") or 0),
            files={str(k): str(v) for k, v in files.items()},
            library_digest=str(payload.get("library_digest") or ""),
            source=str(payload.get("source") or ""),
        )
        job_id = str(payload.get("job_id"))
        if not self.faults["wrong_job_id"] and job.identity() != job_id:
            return 422, {
                "error": f"job_id {job_id[:12]} is not what these files hash to ({job.identity()[:12]})",
                "source_in_payload": bool(payload.get("source")),
            }
        if self.faults["wrong_job_id"]:
            job_id = "0" * 64
        result = {
            "job_id": job_id,
            "role": role,
            "novel_id": job.novel_id,
            "chapter_id": job.chapter_id,
            "revision_id": job.revision_id,
            "library_digest": job.library_digest,
            "files": produced,
            "events": run["events"],
        }
        if self.pi_error and not produced:
            result["model_error"] = self.pi_error
        self.agent_results.append(result)
        r = httpx.post(
            str(payload["submit_to"]),
            json=result,
            headers={"Authorization": f"Bearer {self.token}"},
            timeout=60.0,
        )
        self.agent_submit_statuses.append(r.status_code)
        self.agent_submit_replies.append(r.json() if r.content else {"raw": r.text[:500]})
        answer = f"run {str(payload['job_id'])[:12]} answered {r.status_code}"
        if r.status_code >= 400:
            answer += f": {str(self.agent_submit_replies[-1].get('error') or '')[:160]}"
        else:
            answer += ": " + ", ".join(sorted(produced)) + f" ({translate_contract.usage(run['events'])['tokens_out']} tokens out)"
        self.journal.append({"ts": time.time(), "unit": "armarium-agent", "message": answer})
        reply = r.json() if r.content else {}
        return 202, {
            "accepted": True,
            "job_id": payload["job_id"],
            "submitted": r.status_code < 400,
            "status": r.status_code,
            "state": "done" if r.status_code < 400 else "refused",
            "reason": str(reply.get("error") or reply.get("reason") or ""),
            "response": reply,
        }

    def cancel(self, job_id: str = "", *, all: bool = False, force: bool = False) -> dict:
        """Kill the runs this box is inside, the way the real guest does: nothing posts home for them."""
        with self._live_lock:
            found = dict(self.live) if all else ({job_id: self.live[job_id]} if job_id in self.live else {})
            for run in found.values():
                run["cancelled"] = True
                run["release"].set()
            self.cancelled.extend(id_[:12] for id_ in found)
            live = [id_[:12] for id_ in self.live]
        return {"cancelled": [id_[:12] for id_ in found], "already_gone": [], "force": bool(force), "live": live}

    def live_runs(self) -> list[dict]:
        """What this box is running now, the way the real guest reports it in `healthz`."""
        with self._live_lock:
            return [
                {
                    "job_id": id_[:12],
                    "role": str(run["role"]),
                    "seconds": round(time.time() - float(run["started"]), 1),
                    "bound_s": run["bound"],
                }
                for id_, run in sorted(self.live.items(), key=lambda kv: float(kv[1]["started"]))
            ]

    def _hang(self, job_id: str, role: str, bound: float) -> tuple[int, dict]:
        """Stay inside one run until it is cancelled or its own bound passes, as a real run does."""
        gate = threading.Event()
        with self._live_lock:
            self.live[job_id] = {"release": gate, "cancelled": False, "started": time.time(), "role": role, "bound": bound}
        try:
            gate.wait(timeout=self.agent_hang_s)
        finally:
            with self._live_lock:
                run = self.live.pop(job_id, None)
        killed = bool(run and run["cancelled"])
        message = f"run {job_id[:12]} killed" if killed else f"run {job_id[:12]} ran out of its bound"
        self.journal.append({"ts": time.time(), "unit": "armarium-agent", "message": message})
        return 202, {
            "accepted": True,
            "job_id": job_id,
            "submitted": False,
            "state": "cancelled" if killed else "unsubmitted",
            "reason": message,
        }

    def _job_dir(self, work: Path, inputs: dict, produced: dict) -> None:
        """Lay the run out the way the real runner does, and clean up after it."""
        for rel, text in sorted(inputs.items()):
            target = work / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(str(text), encoding="utf-8")
        for rel, text in sorted(produced.items()):
            (work / rel).parent.mkdir(parents=True, exist_ok=True)
            (work / rel).write_text(str(text), encoding="utf-8")
        if not self.faults["no_agent_submit"]:
            shutil.rmtree(work, ignore_errors=True)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:
        del args

    def _auth_ok(self) -> bool:
        vm: MockVM = self.server.vm  # type: ignore[attr-defined]
        if vm.faults["reject_token"]:
            return False
        got = (self.headers.get("authorization") or "").removeprefix("Bearer ").strip()
        return hmac.compare_digest(got, vm.token)

    def _send(self, status: int, payload: Any) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self) -> dict:
        length = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            return json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return {}

    def do_GET(self) -> None:
        vm: MockVM = self.server.vm  # type: ignore[attr-defined]
        if self.path == "/guest/healthz":
            if not self._auth_ok():
                return self._send(401, {"error": "bad token"})
            return self._send(
                200,
                {
                    "ok": True,
                    "agent_version": vm.agent_version,
                    "boot": vm.boot,
                    "router": vm.router_state(),
                    "agents": {
                        "router": vm.router_state(),
                        "router_sha256": vm.pushed_router_sha(),
                        "runs": len(vm.dispatches),
                        "live": vm.live_runs(),
                        "key": bool(vm.model_key),
                        "key_sha256": scrape_contract.key_sha256(vm.model_key),
                    },
                    "pacer": str(vm.pacer_path),
                    "firewall": vm.firewall(),
                    "adapters": dict(vm.adapter_versions),
                    "adapter_digests": dict(vm.adapters),
                    "refused_adapters": dict(vm.refused_adapters),
                },
            )
        return self._send(404, {"error": "not found"})

    def do_POST(self) -> None:
        vm: MockVM = self.server.vm  # type: ignore[attr-defined]
        if not self._auth_ok():
            return self._send(401, {"error": "bad token"})
        body = self._body()
        try:
            if self.path == "/guest/router":
                return self._send(
                    200,
                    vm.apply_router(
                        body.get("host", ""),
                        body.get("addrs") or [],
                        body.get("port") or 443,
                        body.get("note", ""),
                    ),
                )
            if self.path == "/guest/router/remove":
                return self._send(200, vm.remove_router(body.get("host", ""), body.get("port") or 443))
            if self.path == "/dispatch/evidence":
                return self._send(200, vm.evidence(body))
            if self.path == "/guest/adapter/check":
                return self._send(200, vm.check_adapter(body))
            if self.path == "/guest/model_probe":
                return self._send(200, vm.model_probe(body.get("models_url", "")))
            if self.path == "/guest/adapter":
                return self._send(
                    200,
                    vm.apply_adapter(
                        body.get("site_id", ""),
                        body.get("source", ""),
                        body.get("digest", ""),
                        note=body.get("note", ""),
                    ),
                )
            if self.path == "/dispatch/probe":
                return self._send(200, vm.probe(body.get("url", ""), body.get("adapter")))
            if self.path == "/dispatch/scrape":
                return self._send(200, vm.scrape(body))
            if self.path == translate_contract.DISPATCH_PATH:
                status, out = vm.translate(body)
                return self._send(status, out)
            if self.path == "/guest/cancel":
                return self._send(
                    200,
                    vm.cancel(
                        str(body.get("job_id") or ""),
                        all=bool(body.get("all")),
                        force=bool(body.get("force")),
                    ),
                )
        except ValueError as e:
            return self._send(422, {"error": str(e)})
        except Blocked as e:
            vm.journal.append({"ts": time.time(), "unit": "armarium-batch", "message": f"blocked: {e}"})
            return self._send(409, {"error": "blocked", "detail": str(e), "site_status": e.status})
        except FetchError as e:
            vm.journal.append({"ts": time.time(), "unit": "armarium-batch", "message": f"fetch failed: {e}"})
            return self._send(502, {"error": "fetch failed", "detail": str(e)})
        except Exception as e:
            vm.journal.append({"ts": time.time(), "unit": "armarium-batch", "message": f"crash: {e}"})
            return self._send(500, {"error": f"{type(e).__name__}: {e}"})
        return self._send(404, {"error": "not found"})
