"""Doctor — the GREEN list from DESIGN, as code."""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import sqlite3
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from app import adapters_runtime, repo, scrape_contract
from app.db import DB
from app.env import Config
from app.llm import Provider
from app.store import Store
from app.vm_client import VMClient, VMError

OK, WARN, FAIL, SKIP = "ok", "warn", "fail", "skip"


@dataclass
class Check:
    name: str
    state: str
    detail: str = ""

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class Report:
    checks: list[Check] = field(default_factory=list)

    def add(self, name: str, state: str, detail: str = "") -> None:
        self.checks.append(Check(name, state, detail))

    def add_check(self, check: Check) -> None:
        self.checks.append(check)

    @property
    def state(self) -> str:
        states = {c.state for c in self.checks}
        if FAIL in states:
            return FAIL
        if WARN in states:
            return WARN
        return OK

    def as_dict(self) -> dict:
        return {"state": self.state, "checks": [c.as_dict() for c in self.checks]}


def _read_env(path: str) -> dict[str, str]:
    """An env file the doctor may not open, answered as "nothing here" and explained by the caller."""
    from app.env import parse_env_file

    try:
        return parse_env_file(path)
    except OSError:
        return {}


def check_healthz(db: DB) -> Check:
    row = db.conn.execute("select 1 n").fetchone()
    return Check("app_healthz", OK if row and row["n"] == 1 else FAIL, "db answers select 1")


def check_worker(db: DB, *, expect: dict[str, int] | None = None) -> Check:
    """Is every queue loop this box is configured to run alive?

    The HTTP server answers happily with nothing running, and a beat that simply stopped arriving is
    not evidence of anything on its own: one live loop out of four looks exactly like four live
    loops unless the configured count is what this is read against. The expectation comes from what
    this box's worker processes registered (`app.worker.expected_beats`); `expect` stands in for a
    box whose workers have not reported.
    """
    from app.worker import HEARTBEAT_KEEP_S, expected_beats, heartbeats

    beats = heartbeats(db)
    want = expected_beats(db, expect)
    missing = sorted(want - beats.keys())
    if not beats:
        expected = f" (expected {len(want)})" if want else ""
        return Check("worker_loop", WARN, f"no queue loop is reporting{expected}: is `--role worker` up?")
    stale: list[str] = []
    said: list[str] = []
    for name in sorted(beats):
        beat = beats[name]
        age = repo.now() - float(beat["at"])
        who = str(beat.get("worker") or name)
        line = f"{name} ({who}): {int(age)}s"
        if beat.get("job"):
            line += f", job {beat['job']} in hand {int(float(beat.get('busy_s') or 0))}s"
        (stale if age > HEARTBEAT_KEEP_S else said).append(line)
    if stale or missing:
        parts = [f"stopped: {'; '.join(stale)}"] if stale else []
        if missing:
            parts.append(f"never reported: {', '.join(missing)}")
        tail = f" — alive: {'; '.join(said)}" if said else ""
        return Check("worker_loop", WARN, "; ".join(parts) + tail)
    return Check("worker_loop", OK, "; ".join(said))


def _how_long(seconds: float) -> str:
    """A duration an operator can hold in their head: `45s`, `30m`, `1h 05m`. A bare second count
    makes them do the arithmetic while already worried about the queue."""
    left = int(round(seconds))
    if left < 60:
        return f"{left}s"
    if left < 3600:
        return f"{left // 60}m"
    hours, rest = divmod(left, 3600)
    return f"{hours}h {rest // 60:02d}m"


def check_queue_drain(db: DB, *, expect_drain: bool | None = None) -> Check:
    """Is the queue held by an update's drain, and for how much longer?

    A hold that outlives the update that set it — a SIGKILL, a panel timeout — stops every loop from
    claiming, which reads as a stopped queue while the loops are beating and the jobs are waiting.
    `deploy/update.sh` keeps the hold through its final doctor (so a failed doctor's rollback
    cannot orphan a claim made during verification), so that one run says the hold is expected
    instead of warning on every clean update. Any other doctor run warns.
    """
    from app import jobs

    flag = jobs.drain_flag(db)
    if flag is None:
        return Check("queue_drain", OK, "no hold: loops claim freely")
    left = max(0.0, float(flag["until"]) - repo.now())
    if expect_drain is None:
        expect_drain = os.environ.get("ARMARIUM_DOCTOR_EXPECT_DRAIN") == "1"
    if expect_drain:
        return Check(
            "queue_drain",
            OK,
            f"held by {flag.get('by') or 'an update'} for another {_how_long(left)}: expected while the "
            "update verifies; the hold is released once the update finishes",
        )
    return Check(
        "queue_drain",
        WARN,
        f"held by {flag.get('by') or 'an update'} for another {_how_long(left)}: no loop claims, so "
        "chapters wait while the loops keep beating — that is an update draining, not a queue that has "
        "stopped. A hold from a killed update expires on its own; `python -m app.drain --release` "
        "clears one by hand sooner",
    )


def check_db_writable(db: DB) -> Check:
    try:
        db.conn.execute("create table if not exists _doctor_probe (x integer)")
        db.conn.execute("insert into _doctor_probe(x) values (1)")
        db.conn.execute("drop table _doctor_probe")
    except sqlite3.Error as e:
        return Check("db_writable", FAIL, str(e))
    return Check("db_writable", OK, db.path)


def check_store(store: Store, *, server: bool, prefix: str = "/models") -> Check:
    if not store.root.is_dir():
        return Check(
            "blob_store",
            WARN,
            f"{store.root} does not exist yet: the service creates it on its first run "
            "(deploy/setup.sh makes the parent and owns it to the container's uid)",
        )
    try:
        probe = store.root / ".doctor-probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError as e:
        return Check("blob_store", FAIL, f"{store.root}: {e}")
    free = store.free_space_gb()
    on_models = store.on_models_fs(prefix)
    if not on_models:
        return Check(
            "blob_store",
            FAIL if server else WARN,
            f"{store.root} resolves to {store.root.resolve()} — not on /models ({free} GB free); the root filesystem must not hold this",
        )
    return Check("blob_store", OK, f"{store.root.resolve()}, {free} GB free")


def check_disk(cfg: Config, store: Store, *, server: bool = True) -> Check:
    """Free space on the filesystem the object store lives on, against a number the operator chose."""
    if not store.root.is_dir():
        return Check("disk_space", SKIP, f"{store.root} does not exist yet: nothing to measure")
    try:
        free = store.free_space_gb()
    except OSError as e:
        return Check("disk_space", SKIP, f"cannot read the filesystem behind {store.root}: {e}")
    floor = max(0, int(cfg.min_free_gb or 0))
    if floor <= 0:
        return Check("disk_space", SKIP, f"{free} GB free; ARMARIUM_MIN_FREE_GB=0, so this is not judged")
    if free < floor:
        remedy = "" if server else " (a dev box: a warning, not a fault)"
        return Check(
            "disk_space",
            FAIL if server else WARN,
            f"{free} GB free on {store.root}, below the {floor} GB floor{remedy}: the object store only "
            "grows and a job that cannot write has already spent its model call. Purge an "
            "archived novel (`DELETE /api/novels/{id}`), move ARMARIUM_STORE, or raise the "
            "floor if this box really is meant to run this close",
        )
    if free < floor * 2:
        return Check("disk_space", WARN, f"{free} GB free on {store.root}: above the {floor} GB floor, under twice it")
    return Check("disk_space", OK, f"{free} GB free on {store.root} (floor {floor} GB)")


def _role_split(res, provider: Provider) -> str:
    roles = {r: m for r, m in (res.roles or {}).items() if m and m != provider.model}
    if not roles:
        return ""
    return " (" + ", ".join(f"{r}={m}" for r, m in sorted(roles.items())) + ")"


def check_providers(providers) -> list[Check]:
    """One check per configured provider, or the single check the old shape produced."""
    defs = providers.definitions()
    if not defs:
        return [Check("model_router", SKIP, "no provider configured in settings")]
    if len(defs) == 1:
        definition = next(iter(defs.values()))
        if not definition.base_url or not definition.model:
            return [Check("model_router", SKIP, "no provider configured in settings")]
        # Probe through the registry, not the bare definition: role assignments
        # (different models, dangling providers) are part of what is configured.
        res = providers.preflight()
        if not res.ok:
            return [Check("model_router", FAIL, f"{definition.base_url} model {definition.model}: {res.reason}")]
        return [
            Check(
                "model_router",
                OK,
                f"{definition.base_url} serves {definition.model}{_role_split(res, definition)}, "
                f"probe {res.latency_ms} ms, {len(res.models)} model(s)",
            )
        ]
    checks: list[Check] = []
    res = providers.preflight()
    for pid, definition in defs.items():
        name = f"model_router:{pid}"
        if not definition.base_url or not definition.model:
            checks.append(Check(name, SKIP, "provider not configured"))
            continue
        per = (res.providers or {}).get(pid)
        if per is None:
            checks.append(Check(name, SKIP, f"{definition.base_url} not probed"))
        elif not per.get("ok"):
            checks.append(Check(name, FAIL, f"{definition.base_url} model {definition.model}: {per.get('reason')}"))
        else:
            checks.append(
                Check(
                    name,
                    OK,
                    f"{definition.base_url} serves {definition.model}, probe {per.get('latency_ms')} ms, {len(per.get('models') or [])} model(s)",
                )
            )
    return checks


def check_edge_key(cfg: Config) -> Check:
    if not cfg.edge_key:
        return Check("edge_key", WARN, "unset: dev mode, loopback bind only")
    a, b = _read_env(cfg.panel_env), _read_env(cfg.repo_env)
    if not a or not b:
        missing = [p for p, got in ((cfg.panel_env, a), (cfg.repo_env, b)) if not got and not os.path.isfile(p)]
        private = [p for p, got in ((cfg.panel_env, a), (cfg.repo_env, b)) if not got and os.path.isfile(p)]
        why = []
        if missing:
            why.append("no such file: " + " ".join(missing))
        if private:
            why.append("not readable: " + " ".join(private) + " (needs root, or the group that owns it)")
        return Check("edge_key", SKIP, "; ".join(why) or "neither env file names an ARMARIUM_EDGE_KEY")
    pa, pb = a.get("ARMARIUM_EDGE_KEY", ""), b.get("ARMARIUM_EDGE_KEY", "")
    if not pa or not pb:
        return Check("edge_key", FAIL, "one of the two .env files has no ARMARIUM_EDGE_KEY")
    if pa != pb:
        return Check("edge_key", FAIL, "ARMARIUM_EDGE_KEY differs between the two .env files")
    if pa != cfg.edge_key:
        return Check("edge_key", FAIL, "process env ARMARIUM_EDGE_KEY differs from the .env files")
    return Check("edge_key", OK, "agrees in both .env files and the process env")


def check_submit_address(cfg: Config) -> Check:
    """The address the guest is told to post its answers to, and whether anything can reach it."""
    url, problem = cfg.submit_url()
    if problem:
        return Check("submit_address", FAIL if cfg.vm_ip else WARN, problem)
    host = (cfg.submit_host or cfg.bind).strip()
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host in ("localhost", "ip6-localhost")
    if loopback:
        return Check(
            "submit_address",
            WARN if cfg.vm_ip else SKIP,
            f"the guest is told to submit to {url}, and 127.0.0.1 inside the guest is the guest itself: "
            "a guest configured on this box cannot report anything until ARMARIUM_BIND names an address "
            "it can reach (the host's egress rule has to name the same destination)",
        )
    return Check(
        "submit_address",
        OK,
        f"the guest submits to {url}"
        + ("" if cfg.submit_host else " (derived from ARMARIUM_BIND)")
        + "; the host must allow this destination from the guest's network (`vm_egress_rule` says whether it does)",
    )


def check_traefik(cfg: Config) -> Check:
    path = f"{cfg.traefik_dynamic}/armarium.yml"
    p = Path(path)
    if not p.exists():
        return Check("traefik_routes", SKIP, f"{path} not present (dev box)")
    text = p.read_text(encoding="utf-8")
    if str(cfg.submit_port) in text:
        return Check(
            "traefik_routes",
            FAIL,
            f"submit port {cfg.submit_port} appears in a router/service: the internal namespace must stay unrouted",
        )
    if f":{cfg.port}" not in text and "url:" not in text:
        return Check("traefik_routes", FAIL, f"service does not point at :{cfg.port}")

    m = re.search(r"""url:\s*["']?https?://([^/:\s"']+)(?::(\d+))?""", text)
    if m is None:
        return Check(
            "traefik_routes",
            WARN,
            f"only :{cfg.port} is mentioned, but no loadBalancer url could be read out of {path}",
        )
    upstream, upstream_port = m.group(1), m.group(2) or ""
    if "__" in upstream or "REPLACE_ME" in upstream:
        return Check(
            "traefik_routes",
            FAIL,
            f"the service still holds the placeholder {upstream!r}: it was pasted and never substituted, "
            "so Traefik is dialing a name that cannot resolve. The route file is not a target of the "
            "panel's `stack_sync_configs` sed, so `__X__` must never appear in it either — the panel's "
            "placeholder-ownership check would fail the whole stack update on an Armarium token",
        )
    if upstream_port and upstream_port != str(cfg.port):
        return Check(
            "traefik_routes",
            FAIL,
            f"the service dials :{upstream_port} but this app listens on :{cfg.port}",
        )
    try:
        addr = ipaddress.ip_address(upstream)
    except ValueError:
        return Check("traefik_routes", OK, f"only :{cfg.port} is routed, upstream {upstream} (a name)")
    port = upstream_port or cfg.port
    if addr.is_loopback:
        return Check(
            "traefik_routes",
            WARN,
            f"the service dials the loopback address {upstream}:{port}, which inside "
            "Traefik's container is the container itself — the app is never reached and every request 502s "
            "with nothing in its log. Point the route at the compose service name on the edge network: "
            f"http://armarium-ui:{port}",
        )
    if cfg.bind in Config.WILDCARD_BINDS:
        return Check("traefik_routes", OK, f"only :{cfg.port} is routed, app on {cfg.bind}")
    if upstream != cfg.bind:
        return Check(
            "traefik_routes",
            WARN,
            f"the service dials {upstream}:{upstream_port or cfg.port} but ARMARIUM_BIND is {cfg.bind}: "
            "one of them is wrong, and the failure is a 502 with an empty app log",
        )
    return Check("traefik_routes", OK, f"only :{cfg.port} is routed, upstream {upstream} = ARMARIUM_BIND")


def check_vm(vm: VMClient | None) -> Check:
    if vm is None:
        return Check("vm", SKIP, "ARMARIUM_VM_IP not configured")
    try:
        info = vm.healthz()
    except VMError as e:
        return Check("vm", FAIL, e.reason)
    if not info.get("ok"):
        return Check("vm", FAIL, f"healthz: {info}")
    return Check("vm", OK, f"{vm.base} up, agent {info.get('agent_version', '?')}")


def check_guest_adapters(vm: VMClient | None, db: DB | None = None, store: Store | None = None) -> Check:
    """What the box actually holds, against what the table says is in service.

    This is the check that matters now that nothing on this side executes an adapter: the app can only
    ever know what the guest tells it, so the table is compared with the guest's own digests. Two halves,
    one verdict: adapters the box refused to load at boot, and active rows the box is not holding.
    """
    if vm is None:
        return Check("vm_adapters", SKIP, "no VM")
    try:
        info = vm.healthz() or {}
    except VMError as e:
        return Check("vm_adapters", SKIP, f"the guest did not answer healthz: {e.reason}")
    held = {str(k): str(v) for k, v in dict(info.get("adapter_digests") or {}).items()}
    refused = info.get("refused_adapters") or {}
    if refused:
        worst = "; ".join(f"{site}: {', '.join(problems)}" for site, problems in sorted(refused.items()))
        return Check("vm_adapters", FAIL, f"the box refuses {len(refused)} adapter(s) - {worst}")
    if db is None or store is None:
        return Check("vm_adapters", OK, f"{len(held)} adapter(s) loaded")
    want = adapters_runtime.digest_map(db, store)
    missing = sorted(site for site, digest in want.items() if held.get(site) != digest)
    if missing:
        return Check(
            "vm_adapters",
            FAIL,
            f"the box is not holding {len(missing)} active adapter(s): {', '.join(missing)} - "
            "the worker pushes them, so this is a sync that has not landed",
        )
    return Check("vm_adapters", OK, f"{len(want)} active adapter(s), all loaded in the guest")


def check_vm_firewall(vm: VMClient | None) -> tuple[Check, Check]:
    if vm is None:
        return (Check("vm_firewall", SKIP, "no VM"), Check("vm_firewall_egress", SKIP, "no VM"))
    try:
        info = vm.healthz()
    except VMError as e:
        return (Check("vm_firewall", FAIL, e.reason), Check("vm_firewall_egress", FAIL, e.reason))
    fw = info.get("firewall") or {}
    if not fw:
        return (
            Check("vm_firewall", WARN, "guest did not report nftables state"),
            Check("vm_firewall_egress", WARN, "guest did not report egress rules"),
        )
    active = Check("vm_firewall", OK if fw.get("active") else FAIL, str(fw.get("summary", "")))
    egress = fw.get("egress") or {}
    deny_ok = bool(egress.get("deny_private")) and bool(egress.get("deny_direct_80_443"))
    detail = f"router exception {egress.get('router_exception', 'none')}, app {egress.get('app_exception', 'none')}"
    return (active, Check("vm_firewall_egress", OK if deny_ok else FAIL, detail))


def check_submit_token(cfg: Config, *, vm: VMClient | None = None) -> Check:
    """The machine token, in both directions, proven rather than assumed."""
    if not cfg.submit_token:
        if not cfg.vm_ip:
            return Check(
                "submit_token",
                WARN,
                "unset: the machine submit listener answers 403 to everything. Harmless with no guest "
                "configured; deploy/guest/build.sh refuses to bake an empty one into the image",
            )
        return Check(
            "submit_token",
            FAIL,
            "unset while ARMARIUM_VM_IP is set: the submit listener refuses every post and a guest "
            "built with the same empty token exits at startup. deploy/setup.sh generates it",
        )
    if len(cfg.submit_token) < 32:
        return Check("submit_token", WARN, f"only {len(cfg.submit_token)} characters: use 32+ random hex bytes")
    if vm is None or not cfg.vm_ip:
        return Check("submit_token", OK, f"set ({len(cfg.submit_token)} chars); no VM to ask")
    try:
        vm.healthz()
    except VMError as e:
        return Check(
            "submit_token",
            SKIP,
            f"set locally; the guest did not confirm it ({e.reason[:120]}) — check_vm names the box",
        )
    return Check("submit_token", OK, "set, and the guest authenticates with the same value")


def check_agent_version(vm: VMClient | None) -> Check:
    """Is the box that will run the chapter built from the tree that is building the chapter?"""
    from app.guest import (
        agent as guest_agent,
    )

    if vm is None:
        return Check("vm_agent_version", SKIP, "no VM")
    try:
        got = str((vm.healthz() or {}).get("agent_version") or "")
    except VMError as e:
        return Check("vm_agent_version", SKIP, f"the guest did not answer healthz: {e.reason}")
    want = guest_agent.AGENT_VERSION
    if not got:
        return Check(
            "vm_agent_version",
            WARN,
            f"the guest reports no agent_version: an image too old to say which agent it runs, and the checkout is {want}. Rebuild",
        )
    if got != want:
        return Check(
            "vm_agent_version",
            WARN,
            f"the box runs agent {got}, this checkout is {want}: the disk behind the code (briefs, tool "
            "allowlists and the rendered models.json all travel in the image). Rebuild with `make guest`: "
            "a shut-off guest is redefined and started onto the new image, and a running one is left "
            "alone with the commands to replace it printed",
        )
    return Check("vm_agent_version", OK, f"agent {got}, the version this tree dispatches")


def check_agent_router(provider: Provider, vm: VMClient | None, *, name: str = "vm_agent_router") -> Check:
    """Can a translation agent, running in the guest, actually reach the model router?"""
    if vm is None:
        return Check(name, SKIP, "no VM")
    if not provider.base_url:
        return Check(name, SKIP, "no provider configured in settings")
    try:
        info = vm.healthz()
    except VMError as e:
        return Check(name, SKIP, f"guest unreachable ({e.reason})")
    where = urlsplit(provider.base_url)
    host = where.hostname or ""
    port = str(where.port or (443 if where.scheme == "https" else 80))
    pushed = info.get("router") or {}
    installed = str(((info.get("firewall") or {}).get("egress") or {}).get("router_exception") or "none")
    if not pushed.get("pushed"):
        return Check(
            name,
            SKIP,
            f"nothing pushed yet: the app pushes the {host}:{port} exception with the first agent "
            "dispatch, so there is nothing to judge until then",
        )
    exceptions = pushed.get("exceptions") if isinstance(pushed.get("exceptions"), list) else []
    if exceptions:

        def _is_mine(e: object) -> bool:
            if not isinstance(e, dict) or str(e.get("host") or "").lower() != host.lower():
                return False
            try:
                return int(e.get("port") or 0) == int(port)
            except TypeError, ValueError:
                return False

        if not any(_is_mine(e) for e in exceptions):
            return Check(
                name,
                WARN,
                f"guest holds {len(exceptions)} exception(s), none for {host}:{port}: the provider moved "
                "and the guest is still confined to the old one(s)",
            )
    else:
        pushed_host, pushed_port = str(pushed.get("host") or ""), str(pushed.get("port") or "")
        if pushed_host != host or pushed_port != port:
            return Check(
                name,
                WARN,
                f"guest was told {pushed_host}:{pushed_port}, settings say {host}:{port}"
                " — the provider moved and the guest is still confined to the old one",
            )
    if installed in {"none", "invalid", ""}:
        return Check(
            name,
            WARN,
            f"pushed {host}:{port} but the firewall reports {installed!r}: armarium-nft.path is not reinstalling the rules",
        )
    want = str((info.get("agents") or {}).get("router_sha256") or "").strip().lower()
    got = scrape_contract.installed_router_sha(info)
    if want and not got:
        return Check(
            name,
            WARN,
            f"{host}:{port} was pushed but the guest cannot say its ruleset holds it "
            f"(firewall reports {installed!r}): armarium-nft-reload has not installed it, or the image "
            "predates the digest and needs a rebuild",
        )
    if want and got and want != got:
        return Check(
            name,
            WARN,
            f"guest ruleset holds router exception {got[:12]}, the pushed file says {want[:12]} "
            f"({host}:{port}) — the exception the agents need is not the one in the kernel: check "
            "`systemctl status armarium-nft.path armarium-nft-reload.service` in the guest",
        )
    both = f"{host}:{port}" + (f", digest {got[:12]}" if want and got else "")
    return Check(name, OK, f"{both} reachable from the agent uid ({installed})")


def check_agent_model_key(vm: VMClient | None, provider: Provider, *, name: str = "vm_agent_model_key") -> Check:
    if vm is None:
        return Check(name, SKIP, "no VM")
    if not provider.base_url:
        return Check(name, SKIP, "no provider configured in settings")
    try:
        res = vm.model_probe(provider.models_url)
    except VMError as e:
        if e.status == 404:
            return Check(
                name,
                WARN,
                f"the guest has no /guest/model_probe ({e.reason}): its image predates this check, so "
                "nothing can say whether the key baked into it is the one the fleet uses. Rebuild",
            )
        return Check(name, SKIP, f"the guest did not answer the probe: {e.detail}")
    reason = str(res.get("reason") or "")
    theirs = str(res.get("key_sha256") or "")
    ours = scrape_contract.key_sha256(provider.api_key())
    drifted = (
        f"the guest's key is not the app's (guest {theirs[:12]}, app {ours[:12]}): the image was built "
        "against a key this box no longer holds. It works while the old key is still valid and fails "
        "every chapter the moment it is revoked — copy the current value into .env and rebuild"
    )
    if res.get("router_pushed") is False:
        if ours and theirs and ours != theirs:
            return Check(name, WARN, drifted)
        return Check(
            name,
            SKIP,
            reason or "nothing pushed yet, so there is no probe to judge the key against",
        )
    if not res.get("ok"):
        fatal = res.get("status") in (401, 403) or res.get("key") is False
        return Check(
            name,
            FAIL if fatal else WARN,
            reason or f"the probe said nothing ({res.get('status')})",
        )
    if ours and theirs and ours != theirs:
        return Check(name, WARN, drifted)
    return Check(
        name,
        OK,
        f"{provider.models_url} accepted the key baked into the guest (digest {theirs[:12]}), {res.get('models')} model(s) answered",
    )


def check_agent_routers(providers, vm: VMClient | None) -> list[Check]:
    """One check per distinct endpoint, or the single check the old shape produced."""
    defs = providers.definitions()
    if not defs:
        return [check_agent_router(Provider(base_url="", model=""), vm)]
    if len(defs) == 1:
        return [check_agent_router(next(iter(defs.values())), vm)]
    return [check_agent_router(definition, vm, name=f"vm_agent_router:{pid}") for pid, definition in defs.items()]


def check_agent_model_key_endpoints(providers, vm: VMClient | None) -> list[Check]:
    """One key check per distinct endpoint, or the single check the old shape produced."""
    seen: dict[str, tuple[str, Provider]] = {}
    for pid, definition in providers.definitions().items():
        if definition.base_url:
            seen.setdefault(definition.base_url, (pid, definition))
    if not seen:
        return [check_agent_model_key(vm, Provider(base_url="", model=""))]
    if len(seen) == 1:
        return [check_agent_model_key(vm, next(iter(seen.values()))[1])]
    return [check_agent_model_key(vm, definition, name=f"vm_agent_model_key:{pid}") for pid, definition in seen.values()]


def check_adapter_registry(cfg: Config, db: DB, store: Store | None) -> Check:
    """What the table says is active, against the source the store actually holds for it.

    "Can this process run it" is not a question any more and is not checked here: adapters execute in
    the guest alone, and `check_guest_adapters` is where what the guest holds gets compared.
    """
    if store is None:
        return Check("adapter_registry", WARN, "no object store: no adapter can be installed")
    try:
        rows = adapters_runtime.active_rows(db)
        out = adapters_runtime.materialize(db, store, cfg.adapter_dir, write=False)
    except Exception as e:
        return Check("adapter_registry", FAIL, f"{type(e).__name__}: {e}")
    active = {str(r["site_id"]) for r in rows if str(r["state"]) == "active"}
    if not active:
        return Check(
            "adapter_registry",
            OK,
            "no adapters installed yet: one is built the first time a novel from a new site is added",
        )
    if out["refused"]:
        worst = "; ".join(f"{sid}: {p[0]}" for sid, p in sorted(out["refused"].items()))
        return Check("adapter_registry", FAIL, f"refused by the source checks - {worst}")
    missing = sorted(active - set(out["written"]))
    if missing:
        return Check("adapter_registry", FAIL, f"active but with no readable source: {', '.join(missing)}")
    versions = {str(r["site_id"]): str(r["adapter_version"]) for r in rows}
    listed = ", ".join(f"{sid}@{versions.get(sid, '?')}" for sid in sorted(out["written"]))
    return Check("adapter_registry", OK, f"{len(out['written'])} stored and ready to push: {listed}")


def open_reported_db(cfg: Config) -> tuple[DB, Check | None]:
    """Open the database the doctor is asked about, and never create it."""
    path = (cfg.db_path or "").strip()
    if not path:
        return DB.open(":memory:"), None
    if not os.path.exists(path):
        return DB.open(":memory:"), Check(
            "database_present",
            WARN,
            f"{path} does not exist: nothing has run against it yet. Start the stack "
            "(docker compose up -d armarium-worker) and run this again — the container creates it as its own "
            "uid, and this program deliberately will not create it for him",
        )
    try:
        return DB.open(path), None
    except sqlite3.Error as e:
        # A database the doctor cannot open (read-only mount, wrong uid, corrupt header) is a
        # finding, not a traceback: the other checks still get the in-memory stand-in, and this
        # FAIL is what makes the run red.
        return DB.open(":memory:"), Check(
            "database_openable",
            FAIL,
            f"{path} exists but cannot be opened: {e}",
        )


def run(
    cfg: Config,
    *,
    local: bool = True,
    vm: VMClient | None = None,
    db: DB | None = None,
    store: Store | None = None,
    host: bool | None = None,
    host_runner=None,
    domain: str = "armarium-guest",
    expect_drain: bool | None = None,
) -> Report:
    rep = Report()
    if db is None:
        db, missing = open_reported_db(cfg)
        if missing is not None:
            rep.add_check(missing)
    if store is None:
        store = Store.open(cfg.store_root or "/tmp/armarium-store", create=False)

    rep.add_check(check_healthz(db))
    rep.add_check(check_db_writable(db))
    from app.worker import expected_loops

    # Registrations from the live worker processes, with the environment's counts as the stand-in
    # for a box whose workers have not reported (yet, or past the prune window).
    rep.add_check(check_worker(db, expect=expected_loops(db, fallback=cfg.loop_counts(db))))
    rep.add_check(check_queue_drain(db, expect_drain=expect_drain))
    rep.add_check(check_store(store, server=not local, prefix=cfg.store_prefix))
    rep.add_check(check_disk(cfg, store, server=not local))
    from app.llm import Providers

    providers = Providers.from_settings(db.setting("provider") or {})
    for check in check_providers(providers):
        rep.add_check(check)
    if local:
        rep.add_check(Check("edge_key", SKIP, "local run: host .env files not consulted"))
    else:
        rep.add_check(check_edge_key(cfg))
        rep.add_check(check_traefik(cfg))
    if vm is None and cfg.vm_ip:
        vm = VMClient(cfg.vm_ip, cfg.vm_port, cfg.submit_token)
    rep.add_check(check_submit_token(cfg, vm=vm))
    rep.add_check(check_submit_address(cfg))
    rep.add_check(check_vm(vm))
    for c in check_vm_firewall(vm):
        rep.add_check(c)
    for check in check_agent_routers(providers, vm):
        rep.add_check(check)
    for check in check_agent_model_key_endpoints(providers, vm):
        rep.add_check(check)
    rep.add_check(check_agent_version(vm))
    rep.add_check(check_adapter_registry(cfg, db, store))
    rep.add_check(check_guest_adapters(vm, db, store))

    want_host = (not local) if host is None else host
    if want_host:
        from app.doctor_host import host_checks, shell_runner

        for c in host_checks(cfg, run=host_runner or shell_runner, domain=domain):
            rep.add_check(c)
    return rep


def main() -> int:
    from app.env import apply_env_file

    apply_env_file()
    ap = argparse.ArgumentParser(prog="armarium-doctor")
    ap.add_argument("--local", action="store_true", help="dev-box subset (no host/libvirt checks)")
    ap.add_argument("--host", action="store_true", help="run the host checks even with --local")
    ap.add_argument("--domain", default="armarium-guest", help="libvirt domain name of the scraper VM")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    cfg = Config.from_env()
    rep = run(
        cfg,
        local=args.local,
        host=True if args.host else None,
        domain=args.domain,
    )
    if args.json:
        print(json.dumps(rep.as_dict(), indent=1))
    else:
        for c in rep.checks:
            print(f"{c.state.upper():4} {c.name:20} {c.detail}")
        print(f"--- {rep.state.upper()}")
    return {"ok": 0, "warn": 1, "fail": 2}[rep.state]


if __name__ == "__main__":
    raise SystemExit(main())
