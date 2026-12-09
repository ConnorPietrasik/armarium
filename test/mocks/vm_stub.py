"""Mock scraper VM: the guest half of the dispatch/submit contract.

It really runs the adapter (that is the point of the VM: adapter code executes in the
guest, never in the app container), really enforces an allowlist on its fetcher, really
writes a proxy config file and a journald-shaped line per change, and really posts the
result back to the app's submit listener with the machine token. So the whole
scrape -> submit -> queue -> translate path is testable on one laptop with no VM.

Faults: reject_token, drift_allowlist (applied != pushed, for the doctor's WARN),
fail_scrape ("blocked" | "crash"), no_submit (fetch ok, never posts back).
"""

from __future__ import annotations

import base64
import hmac
import json
import shutil
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from adapters.base import Blocked
from adapters.registry import REGISTRY, AdapterRejected, check_source
from adapters.registry import sha256 as adapter_sha256
from app import guest_evidence, scrape_contract, translate_contract
from app.fetch import HttpFetcher
from app.guest import agent as guest_agent
from app.pacing import Pacer
from test.mocks import pi
from test.mocks.http import QuietServer


class MockVM:
    def __init__(
        self,
        *,
        site: Any = None,
        token: str = "vm-token",
        adapter: Any = None,
        state_dir: Path | None = None,
        allowlist: tuple[str, ...] = (),
        model_key: str = "mock-model-key",
    ) -> None:
        self.token = token
        self.site = site
        # The key this box "was built with", which is what `model_probe` presents. The mock LLM router
        # checks keys for real, so a test can put a different value here and get a real 401 back — which
        # is the state after a fleet rotation with no image rebuild, and the one the doctor's
        # `vm_agent_model_key` check exists to catch. A mock that ignored the key could only ever prove
        # the happy path, which is the lesson rule 44 already learned from this file.
        self.model_key = model_key
        # the mock resolves its adapter the way the guest does - from the run-time registry,
        # by the id the job named. Nothing here imports a site module, because none exists.
        self.adapter = adapter or REGISTRY["shape_a"]
        self.allowlist = list(allowlist)
        self.state_dir = state_dir or Path("/tmp/armarium-vm")
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.proxy_conf = self.state_dir / "proxy-allowlist.json"
        # what the app pushed as the model-router exception. Same shape as the real guest's
        # /var/lib/armarium/router-exception.json, because the mock is the contract.
        self.router_exception: dict | None = None
        # What the *ruleset* holds, as opposed to what was pushed. On the real box these are written by
        # two different processes: the agent writes the file, and `armarium-nft.path` wakes a root-run
        # unit that installs the rules and records the digest it installed. So for a moment after every
        # push the file says one thing and `nft` says another — and the mock used to collapse them, which
        # is how every offline test saw a firewall that catches up instantly and nobody noticed that the
        # app dispatches a model run into that window. `router_lag_s` is that window; 0 keeps the old
        # behaviour, and the test that cares about the window sets it.
        self.router_installed: dict | None = None
        self.router_lag_s = 0.0
        # what the guest has loaded, by digest: health reports this and the app compares it to what the
        # store says should be there, so a push that never landed cannot look like a push that did
        # what the adapter pipeline asked this box to do, counted: an evidence pass is a walk over
        # somebody's web server, and a pipeline that re-walks it for round two is both rude and unable
        # to say "the second attempt fixed the problem" about a different set of pages.
        self.evidence_calls = 0
        self.evidence_limits: list[int] = []
        self.adapters: dict[str, str] = {}
        self.adapter_sources: dict[str, str] = {}
        self.pacer_path = self.state_dir / "pacing.json"
        self.pacer = Pacer.load(self.pacer_path)
        self.journal: list[dict] = []
        self.dispatches: list[dict] = []
        self.probes: list[str] = []
        self.submits: list[dict] = []
        self.submit_statuses: list[int] = []
        # The agent half: jobs received, results posted home, and canned `pi` runs keyed by chapter
        # id. `pi_script` is how a test says "chapter 4 comes back with Chinese still in it".
        self.translate_jobs: list[dict] = []
        self.agent_results: list[dict] = []
        self.agent_submit_statuses: list[int] = []
        #: The app's reply body to each `POST /machine/translate`. A 500 without this is a dead end.
        self.agent_submit_replies: list[dict] = []
        self.pi_script: dict[str, pi.PiRun | None] = {}
        #: What this box says it is. The real guest answers with `app.guest.agent.AGENT_VERSION`, so the
        #: mock starts from that constant rather than from a string that will quietly stop being true; a
        #: test that wants a box behind the checkout sets this to an older number.
        self.agent_version = guest_agent.AGENT_VERSION
        #: Set this to make the box report an endpoint refusal on a run that wrote nothing, exactly as
        #: `app/guest/agent.py` does: pi exits 0 on a 400 from the router, so the answer that comes home
        #: would otherwise say only "no draft.md came back" and the sentence that explains it would stay
        #: in the guest's event stream. The field is absent when nothing was refused.
        self.pi_error: str = ""
        self.faults: dict[str, Any] = {
            "reject_token": False,
            "drift_allowlist": False,
            "fail_scrape": None,
            "no_submit": False,
            "no_agent_submit": False,
            "wrong_job_id": False,
            "agent_without_router": False,
            "no_pi": False,
        }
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
    def allowlist_sha256(self) -> str:
        return scrape_contract.allowlist_sha256(self.allowlist)

    def _settle_router(self) -> None:
        """Install a pushed exception once the reload lag has passed — the path unit, in miniature."""
        pushed = self.router_exception
        if not pushed or pushed is self.router_installed:
            return
        if time.monotonic() - float(pushed.get("pushed_mono") or 0.0) >= self.router_lag_s:
            # A copy, not an alias: a test that edits the pushed dict to fake a provider move must not
            # silently rewrite what the box claims its ruleset holds. Those are the two facts the app
            # compares, and an alias makes them agree no matter what the box did.
            self.router_installed = {**pushed, "addrs": list(pushed["addrs"])}

    def firewall(self) -> dict:
        """What the real guest reports about its own nftables: the doctor reads this and
        never trusts the guest to claim it without the counters."""
        return {
            "active": True,
            "summary": "nftables inet armarium: proxy-only egress, 2 exceptions",
            "egress": {
                "proxy_only": True,
                "deny_private": True,
                "deny_direct_80_443": True,
                # reported from what was actually pushed, not from a constant: the doctor's
                # vm_agent_router compares this against the app's own settings, and a mock
                # that always claims an exception can never show the drift it exists to catch
                "router_exception": self.installed_router(),
                # The real unit rewrites a marked block in /etc/hosts from the same push, because
                # the agent resolves the base URL itself and the firewall is address-pinned. The
                # mock has no /etc/hosts, so it reports the pin it *would* have installed — same
                # shape, so a caller that reads it does not work against the mock and blind
                # against the guest.
                # A digest, so the app compares a number instead of parsing the sentence above — and
                # empty when the box has never installed one, which is the answer that lets
                # `vm_agent_router` and `agent_dispatch` tell "not yet" from "not this one".
                "router_sha256": self.installed_router_sha(),
                "hosts_pin": (
                    f"{self.router_installed['host']} -> {', '.join(self.router_installed['addrs'])}"
                    if self.router_installed
                    else "none"
                ),
                "app_exception": "172.17.0.4:8791",
                "dns_via_proxy": True,
            },
        }

    def router_state(self) -> dict:
        """Intent: what this box was *told*, not what `nft` installed. See `installed_router`."""
        if not self.router_exception:
            return {"pushed": False}
        e = self.router_exception
        return {
            "pushed": True,
            "host": e["host"],
            "addrs": list(e["addrs"]),
            "port": e["port"],
            "pushed_utc": e.get("pushed_utc", ""),
        }

    def installed_router(self) -> str:
        self._settle_router()
        if not self.router_installed:
            return "none"
        e = self.router_installed
        return f"{e['port']} to {','.join(e['addrs'])} ({e['host']})"

    def installed_router_sha(self) -> str:
        """`router_sha256` of what the ruleset holds — see `scrape_contract.installed_router_sha`."""
        self._settle_router()
        e = self.router_installed
        if not e:
            return ""
        return scrape_contract.router_sha256(e["host"], e["addrs"], e["port"])

    def pushed_router_sha(self) -> str:
        """`router_sha256` of what the app *told* this box, which is the other half of the comparison."""
        e = self.router_exception
        if not e:
            return ""
        return scrape_contract.router_sha256(e["host"], e["addrs"], e["port"])

    def model_probe(self, models_url: str = "") -> dict:
        """`GET /models` with this box's own key — the same request the real guest answers with.

        Same implementation, deliberately: this mock is the executable definition of the contract, and it
        makes the request rather than reporting a verdict, so a test that hands this box a key the mock
        router does not accept gets a real 401 back the way the real guest would. A mock that answered
        "fine" would be the rule-44 failure again: every test above it proving nothing.

        `router_pushed` mirrors the real guest's field, which distinguishes "the firewall is wrong" from
        "nothing has pushed an exception since this boot" — on a real box those two time out identically
        and only the box knows which happened.
        """
        url = str(models_url or "").strip()
        if (self.router_exception or {}).get("addrs"):
            out = scrape_contract.model_probe(url, self.model_key)
            out["router_pushed"] = True
            return out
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

    def apply_router(self, host: str, addrs: list, port: int = 443, note: str = "") -> dict:
        """Same validation as the real agent: literal addresses only, one port, one named host."""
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
        digest = scrape_contract.router_sha256(host, literals, port)
        before = self.pushed_router_sha()
        self.router_exception = {
            "host": host,
            "addrs": literals,
            "port": port,
            "note": note,
            "pushed_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "pushed_mono": time.monotonic(),
        }
        self.journal.append(
            {
                "ts": time.time(),
                "unit": "armarium-nft",
                "message": f"router exception: {host} {literals}:{port}",
            }
        )
        return {
            "applied": {"host": host, "addrs": literals, "port": port},
            # The app compares this against its own provider settings; a private formula here is
            # how the allowlist digest drifted for a month. `scrape_contract.router_sha256` owns it.
            "sha256": digest,
            # Same fact the real box reports: without it the app's "the provider moved" line never fires.
            "changed": digest != before,
            # What the ruleset says *at this instant* — which on the real box is the reload that has not
            # happened yet, so a caller that treats this as confirmation is reading intent as fact.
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
        # The guest's own enforcement, line for line with `app/guest/agent.py.fetcher`: an adapter
        # host that is not on the pushed allowlist means no request leaves, *and an empty allowlist
        # denies everything*. A mock that read an empty list as "no restriction" (or quietly allowed
        # the origin) made every offline scrape pass against a box the real guest would refuse.
        return HttpFetcher(allowlist=tuple(self.allowlist), enforce=True)

    def last_probe(self) -> dict | None:
        return self._last_probe

    def probe(self, url: str, adapter: str | None = None) -> dict:
        """Probe, with the adapter a job *named* when it named one.

        The real guest refuses a name it does not have loaded, and this box does not refuse yet —
        existing tests aim at a site served on loopback whose host no adapter declares, and switching
        them all at once would hide more than it proves. What it does instead is use the named adapter
        when it has it and say so in the journal when it falls back, so a test that believes it probed
        through the adapter under review can check that it did.
        """
        self.probes.append(url)
        use = REGISTRY.get(adapter) if adapter else None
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
        summary = {
            "site_id": probe_adapter.site_id,
            "adapter": f"{probe_adapter.site_id}@{probe_adapter.adapter_version}",
            "title": pr.meta.title,
            "author": pr.meta.author,
            "status": pr.meta.status,
            "complete": pr.meta.complete,
            "synopsis": pr.meta.synopsis,
            "chapters": [
                {"number": c.number, "title": c.title, "kind": c.kind, "url": c.url} for c in pr.chapters
            ],
            "bulk_links": [link.url for link in pr.bulk_links],
            "warnings": list(pr.warnings),
        }
        self._last_probe = summary
        return summary

    def evidence(self, payload: dict) -> dict:
        """The shared gatherer, over this box's own fetcher and pacer.

        The mock is free to fake the *site*, never the guest: `app/guest_evidence.gather` is what the
        real box runs, so an offline test exercises the same walk, the same politeness and the same
        byte/text split.
        """
        url = str(payload.get("url") or (payload.get("urls") or [""])[0] or "").strip()
        if not url:
            raise ValueError("evidence request names no url")
        self.evidence_calls += 1
        self.evidence_limits.append(int(payload.get("limit") or 0))
        try:
            with self._fetcher() as fetch:
                out = guest_evidence.gather(
                    fetch,
                    url,
                    limit=int(payload.get("limit") or 0),
                    budget_s=float(payload.get("budget_s") or 0) or None,
                    pacer=self.pacer,
                    tier=str(payload.get("tier") or "normal"),
                    # The mock does not sleep. What the tier *decides* is asserted where the tier is the
                    # subject (the paced-scrape tests capture the sleep call); a suite that honoured a
                    # `safe` tier here would spend a minute per page proving a rule it already proves.
                    sleep=lambda _s: None,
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

        The verdict goes in the journal because "did this box actually grade the draft, or did the app
        mark its own homework" is the question a shipped adapter asks six weeks later, and the journal is
        the only place the box's side of that is written down.
        """
        out = guest_evidence.run_check(
            str(payload.get("source") or ""),
            list(payload.get("pages") or []),
            url=str(payload.get("url") or ""),
            site_id=str(payload.get("site_id") or ""),
            timeout_s=float(payload.get("timeout_s") or 0) or guest_evidence.DEFAULT_CHECK_TIMEOUT_S,
        )
        self.journal.append(
            {
                "ts": time.time(),
                "unit": "armarium-batch",
                "message": (
                    f"checked {payload.get('site_id')}: "
                    f"{'ok' if out.get('ok') else str(len(out.get('blocking') or [])) + ' blocking'}"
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
            adapter = REGISTRY.load_text(site_id, source)
        except AdapterRejected as e:
            raise ValueError("; ".join(e.problems)) from e
        self.adapters[site_id] = mine
        self.adapter_sources[site_id] = source
        self.journal.append(
            {"ts": time.time(), "unit": "adapters", "message": f"{site_id} loaded ({mine[:12]})"}
        )
        return {
            "site_id": site_id,
            "adapter_version": adapter.adapter_version,
            "digest": REGISTRY.digests().get(site_id, ""),
            "hosts": list(adapter.hosts),
        }

    def scrape(self, payload: dict) -> dict:
        """probe -> fetch (bulk-first when the site offers it) -> submit back to the app."""
        self.dispatches.append(payload)
        url = payload.get("url") or ""
        if self.faults["fail_scrape"] == "crash":
            raise RuntimeError("simulated guest crash")
        # The box refuses to guess which adapter owns a URL, and so does this mock: a scrape that names an
        # adapter this machine was never given is answered 422, the same way the real guest answers it.
        # The mock used to run whatever adapter the fixture happened to hold and journal a shrug, which is
        # how "the novel row never got its adapter" survived a whole release offline: every test that
        # dispatched a scrape was quietly graded by a box that improvised.
        named = str(payload.get("adapter") or payload.get("adapter_id") or "") or None
        if named and named not in self.adapters:
            return self._send(
                422,
                {
                    "error": f'no adapter matches {url!r} (name one with "adapter"; this box holds '
                    f"{sorted(self.adapters) or 'nothing'})"
                },
            )
        if named:
            self.adapter = REGISTRY.get(named) or self.adapter
        # No improvisation here. This used to read `tuple(self.allowlist) or (_hosts(origin),)`, which
        # both let an un-allowlisted origin through and *rewrote the box's own allowlist* to agree with
        # it — so an offline run could never show the state every deployment actually starts in (the real
        # box's allowlist lives on tmpfs and is seeded empty by the build). Whatever the fixture or the
        # app pushed is what this box enforces.
        with self._fetcher() as fetch:
            pr = self.adapter.probe(fetch, url)
            if self.faults["fail_scrape"] == "blocked":
                raise Blocked(url, 403, "site blocked us (simulated)")
            body: dict[str, Any] = {
                "novel_id": payload.get("novel_id"),
                "source_url": pr.meta.source_url,
                "adapter": f"{self.adapter.site_id}@{self.adapter.adapter_version}",
                "session_id": payload.get("session_id"),
                "meta": {
                    "title": pr.meta.title,
                    "author": pr.meta.author,
                    "synopsis": pr.meta.synopsis,
                    "status": pr.meta.status,
                    "complete": pr.meta.complete,
                    "chapters_list": [
                        {"number": c.number, "title": c.title, "kind": c.kind} for c in pr.chapters
                    ],
                },
                "chapters": [],
            }
            walked: set[str] = set()
            # The tier the app named for this novel, honoured the same way the real contract honours it:
            # as a floor on whatever pace this box already had for the host.
            tier = str(payload.get("politeness") or "") or None
            if pr.bulk_links and payload.get("mode", "bulk") == "bulk":
                walked |= {_hosts(link.url) for link in pr.bulk_links}
                bulk = self.adapter.bulk(fetch, pr.meta)
                body["mode"] = "bulk"
                body["bulk_b64"] = base64.b64encode(bulk.raw).decode()
                # Like the real contract: the cap bounds pages fetched, never the chapters of a bulk
                # file that has already been downloaded whole.
                for ch in self.adapter.bulk_chapters(bulk):
                    body["chapters"].append(_chapter_json(ch))
            else:
                body["mode"] = "chapters"
                started = time.monotonic()
                wanted = payload.get("chapters")
                refs = [r for r in pr.numbered if wanted is None or r.number in wanted]
                budget = float(payload.get("budget_s") or 0) or None
                cap = int(payload.get("limit") or 10_000)
                for ref in refs[:cap]:
                    # The real contract stops a visit that would run past its time budget, and the mock
                    # is the executable definition of that contract: same arithmetic, same meta key, so
                    # a test of the follow-up queue tests the rule and not a stub's imitation of it.
                    host = _hosts(ref.url)
                    wait = self.pacer.wait_seconds(host)
                    if (
                        budget is not None
                        and body["chapters"]
                        and wait != float("inf")
                        and time.monotonic() - started + wait + scrape_contract.FETCH_GRACE_S > budget
                    ):
                        body["meta"]["visit_stopped"] = (
                            f"time budget {budget:.0f}s: fetched {len(body['chapters'])} "
                            f"of {min(cap, len(refs))} pages this visit"
                        )
                        break
                    self.pacer.floor(host, tier)
                    self.pacer.record_request(host)
                    walked.add(host)
                    ch = self.adapter.chapter(fetch, ref)
                    body["chapters"].append(_chapter_json(ch, raw=True))
        # The same report the real guest produces: the host this visit walked, not whichever entry the
        # pacer happens to have first. The mock is the executable definition of the contract, so a
        # "first entry" bug here would hide the bug in the box.
        body["pacing"] = scrape_contract.pacing_for(self.pacer, url, walked)
        self.pacer.save(self.pacer_path)

        if self.faults["no_submit"]:
            return {"submitted": False, "chapters": len(body["chapters"])}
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
        """The canned run for this job, if a test scripted one.

        Three keys, most specific first: `"translator@4"` (this role, this chapter), `"translator"`
        (this role, every chapter), `"4"` (every role on this chapter). An explicit `None` means "use
        the fake's default", which is how a test scripts one bad chapter inside a run of good ones.

        Role first, and not for neatness: one chapter goes translator → reviewer → fixer, so a script
        keyed only by chapter would answer the reviewer with a draft and the fixer with a draft, and
        every test downstream of the first acceptance would assert on the wrong file.
        """
        chapter, role = str(payload.get("chapter_id")), str(payload.get("role"))
        for key in (f"{role}@{chapter}", role, chapter):
            if key in self.pi_script:
                run = self.pi_script[key]
                return run if isinstance(run, pi.PiRun) else None
        return None

    def translate(self, payload: dict) -> tuple[int, dict]:
        """One agent run, as the guest would have done it.

        The refusals come *before* any work, because that is what the real runner must do: a box
        with no `pi`, no router exception, or a shell in the tool list has no business starting a
        model call, and a 202 followed by silence is the worst possible answer.

        The job directory is written to disk and the answer is posted back to the app's submit
        listener with the machine token, so the app's acceptance logic — job id, revision,
        `read_back` — is exercised over a real socket by the offline suite.
        """
        if self.faults["no_pi"]:
            return 503, {"error": "pi is not installed in this box"}
        if not self.faults["agent_without_router"] and self.router_exception is None:
            return 409, {"error": "no router exception installed: the agents cannot reach the model"}
        if self.faults["agent_without_router"]:
            return 409, {"error": "router exception installed but the address does not answer"}
        role = str(payload.get("role") or "")
        tools = [str(t) for t in payload.get("tools") or []]
        if "bash" in tools:
            # Belt and braces: the app's gate refuses a role that asks for a shell, and so does the
            # box, because the gate is a checkout and the box is a running firewall.
            return 422, {"error": "role asks for bash"}
        if role not in translate_contract.ROLE_OUTPUTS:
            return 422, {"error": f"unknown role {role!r}"}
        files = payload.get("files") or {}
        if not isinstance(files, dict) or not translate_contract.has_required_input(role, files):
            return 422, {"error": f"job for {role} has no {translate_contract.required_input(role)}"}

        self.translate_jobs.append(payload)
        work = self.state_dir / "jobs" / str(payload.get("job_id"))
        scripted = self.scripted(payload)
        # What to answer with: the chapter's script entry, else the role's, else `pi`'s default for
        # the role. The lookup happens here, where the job is known, and `pi.run` gets exactly one
        # canned run or none — a dict it might mis-read is a mock bug that looks like an app bug.
        run = pi.run(role, payload, scripted if isinstance(scripted, pi.PiRun) else None)
        produced = dict(run["files"])
        for stray in scripted.extra_files if scripted is not None else ():
            # A model that writes a file nobody asked for is not misbehaving, it is being helpful;
            # the app's refusal to read it is what makes that harmless.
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
                # The real runner's vocabulary, and this is the case it exists for: the box took the
                # job and promises no answer, so the app must make the chapter claimable again rather
                # than file a run that never happened.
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
        # The id the guest answers with is the id the *contract* computes from the files it was
        # given. When it does not match what the app sent, the fault is on purpose: the app must
        # refuse a result it cannot tie to a job, and this is the only way to prove it does.
        job_id = str(payload.get("job_id"))
        if not self.faults["wrong_job_id"] and job.identity() != job_id:
            # The app and the box disagree about what this job *is*. That is a contract bug in the
            # app, and the answer that makes it findable is 422 with both ids, not a stack trace in
            # a guest log: every test that expected acceptance fails with this sentence in it.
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
            # Same field, same shape as the real box's: the mock makes the request shape, it does not
            # grade the answer.
            result["model_error"] = self.pi_error
        self.agent_results.append(result)
        r = httpx.post(
            str(payload["submit_to"]),
            json=result,
            headers={"Authorization": f"Bearer {self.token}"},
            timeout=60.0,
        )
        self.agent_submit_statuses.append(r.status_code)
        # The body, not just the code: a 500 that says nothing sends the next hour to `pdb`.
        self.agent_submit_replies.append(r.json() if r.content else {"raw": r.text[:500]})
        # The refusal's sentence belongs in the journal too. A 422 that only says "422" leaves the
        # reader to guess whether the draft had Chinese in it or the wrong number of paragraphs, and
        # guessing is what the fake box exists to avoid.
        answer = f"run {str(payload['job_id'])[:12]} answered {r.status_code}"
        if r.status_code >= 400:
            answer += f": {str(self.agent_submit_replies[-1].get('error') or '')[:160]}"
        else:
            answer += (
                ": "
                + ", ".join(sorted(produced))
                + f" ({translate_contract.usage(run['events'])['tokens_out']} tokens out)"
            )
        self.journal.append({"ts": time.time(), "unit": "armarium-agent", "message": answer})
        reply = r.json() if r.content else {}
        return 202, {
            "accepted": True,
            "job_id": payload["job_id"],
            "submitted": r.status_code < 400,
            "status": r.status_code,
            # `state` and `reason` are what the real runner answers with, and the app tells
            # `refused` (the app saw the answer and said no — terminal, the queue row is already
            # closed) apart from `unsubmitted` (never got home — retry me) on the strength of them.
            # A mock that omits them lets the app's distinction be wrong in production and green here.
            "state": "done" if r.status_code < 400 else "refused",
            "reason": str(reply.get("error") or reply.get("reason") or ""),
            "response": reply,
        }

    def _job_dir(self, work: Path, inputs: dict, produced: dict) -> None:
        """Lay the run out the way the real runner does, and clean up after it.

        Kept on disk (under the mock's state dir) because when a test fails, "what was the agent
        shown and what did it write" is the whole question; removed on success because a test suite
        that leaves ten thousand directories behind is a suite nobody runs twice.
        """
        for rel, text in sorted(inputs.items()):
            target = work / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(str(text), encoding="utf-8")
        for rel, text in sorted(produced.items()):
            (work / rel).parent.mkdir(parents=True, exist_ok=True)
            (work / rel).write_text(str(text), encoding="utf-8")
        if not self.faults["no_agent_submit"]:
            shutil.rmtree(work, ignore_errors=True)

    def apply_allowlist(self, domains: list[str], note: str = "") -> dict:
        before = sorted(self.allowlist)
        applied = sorted({d.strip().lower() for d in domains if d.strip()})
        if self.faults["drift_allowlist"]:
            # Drift is a shape, not a spelling: the guest ends up enforcing fewer domains than it was
            # handed. This used to drop whatever started with `downloads.`, which quietly stopped
            # happening the day a test stopped naming a host that, and a doctor check that must warn
            # reported ok.
            applied = applied[:-1]
        self.allowlist = applied
        # Same shape as the guest's real proxy config: the proxy binds loopback, serves
        # only these domains, and resolves DNS itself so no lookup leaks past the firewall.
        self.proxy_conf.write_text(
            json.dumps(
                {
                    "listen": "127.0.0.1:8888",
                    "dns_via_proxy": True,
                    "default": "deny",
                    "domains": applied,
                    "sha256": self.allowlist_sha256,
                    "note": note,
                },
                indent=1,
            ),
            encoding="utf-8",
        )
        self.journal.append(
            {
                "ts": time.time(),
                "unit": "armarium-proxy",
                "message": f"allowlist rewritten: {len(before)} -> {len(applied)} domains"
                + (f" ({note})" if note else ""),
                "sha256": self.allowlist_sha256,
            }
        )
        return {"applied": applied, "sha256": self.allowlist_sha256, "reloaded": True, "restart": False}


def _hosts(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def _chapter_json(ch: Any, *, raw: bool = False) -> dict:
    out = {
        "number": ch.number,
        "title": ch.title,
        "kind": ch.kind,
        "url": ch.url,
        "text": ch.text,
        "metadata": ch.metadata,
    }
    if raw:
        out["raw_b64"] = base64.b64encode(ch.raw).decode()
    elif ch.metadata.get("raw_ref"):
        out["raw_ref"] = True
    return out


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
                    # The real guest says which agent code it is running and the doctor compares it with the
                    # checkout's; a mock that omits the field leaves that reader written against a key that
                    # only exists on a real box.
                    "agent_version": vm.agent_version,
                    "allowlist_sha256": vm.allowlist_sha256,
                    "domains": len(vm.allowlist),
                    "router": vm.router_state(),
                    # Intent and fact, both, exactly as the real image reports them: `agents.router_sha256`
                    # is the digest of the file this box was handed, `firewall.egress.router_sha256` the
                    # digest its installer recorded. A mock that answers only one of the two leaves the
                    # app's reader written against a field that exists only on a real box.
                    "agents": {
                        "router": vm.router_state(),
                        "router_sha256": vm.pushed_router_sha(),
                        "runs": len(vm.dispatches),
                        # the real guest reports both of these; a mock that answers only the router half
                        # leaves the doctor written against a field that only exists on a real box
                        "key": bool(vm.model_key),
                        "key_sha256": scrape_contract.key_sha256(vm.model_key),
                    },
                    "pacer": str(vm.pacer_path),
                    "firewall": vm.firewall(),
                    "adapters": sorted(vm.adapters),
                    "adapter_digests": dict(vm.adapters),
                },
            )
        return self._send(404, {"error": "not found"})

    def do_POST(self) -> None:
        vm: MockVM = self.server.vm  # type: ignore[attr-defined]
        if not self._auth_ok():
            return self._send(401, {"error": "bad token"})
        body = self._body()
        try:
            if self.path == "/guest/allowlist":
                return self._send(200, vm.apply_allowlist(body.get("domains") or [], body.get("note", "")))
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
        except ValueError as e:  # a bad push is the caller's error, not a guest crash
            return self._send(422, {"error": str(e)})
        except Blocked as e:  # the site said no: a status the app can act on
            vm.journal.append({"ts": time.time(), "unit": "armarium-batch", "message": f"blocked: {e}"})
            return self._send(409, {"error": "blocked", "detail": str(e), "site_status": e.status})
        except Exception as e:  # a guest-side crash must surface as a 500, not a hang
            vm.journal.append({"ts": time.time(), "unit": "armarium-batch", "message": f"crash: {e}"})
            return self._send(500, {"error": f"{type(e).__name__}: {e}"})
        return self._send(404, {"error": "not found"})
