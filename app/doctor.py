"""Doctor — the GREEN list from DESIGN, as code.

Tri-state per check: ok / warn / fail, plus skip with a reason (a check that needs the
server on a laptop says so instead of lying). `--local` runs the subset that is
meaningful on a dev box; the server run is what `make doctor` / the panel action uses.

Read-only by design: the doctor never repairs, it tells you what is not true.

The host half — the unit, the libvirt domain and network, the firewall rules the guest needs, the
ownership of the state directories — lives in `app/doctor_host.py` and runs unless `--local`. It runs
commands, so every check there answers `skip` with a reason rather than a failure when the tool or the
privilege is missing: a laptop must not fail a deployment for not being the server, and the server must
not pass one for a missing rule.
"""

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
from app.llm import LLM, Provider
from app.store import Store
from app.vm_client import VMClient, VMError

OK, WARN, FAIL, SKIP = "ok", "warn", "fail", "skip"

# Host paths come from configuration (ARMARIUM_PANEL_ENV / _REPO_ENV / _TRAEFIK_DYNAMIC);
# these names are only the argument defaults so the checks stay readable.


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
    """An env file the doctor may not open, answered as "nothing here" and explained by the caller.

    `parse_env_file` raises, and rightly does when a program was told to read a file and cannot; the doctor
    is different because it is asking about *two* files that belong to other services and other users —
    `/opt/panel/.env` is root-owned mode 0600 on the server, and `python -m app.doctor` runs as whoever ran
    it. A PermissionError there used to end the whole doctor with a traceback about pathlib, on the box
    where the check matters most, which is the opposite of rule 40's `skip` with a reason: the operator
    gets no other check, and no line naming the file.
    """
    from app.env import parse_env_file

    try:
        return parse_env_file(path)
    except OSError:  # PermissionError, a directory in place of the file, an undecodable capture
        return {}


def check_healthz(db: DB) -> Check:
    row = db.conn.execute("select 1 n").fetchone()
    return Check("app_healthz", OK if row and row["n"] == 1 else FAIL, "db answers select 1")


#: how long a queue loop may go without writing its heartbeat before the doctor says so
WORKER_STALE_S = 120.0


def check_worker(db: DB) -> Check:
    """Is the queue loop alive? The HTTP server answers happily with nothing running.

    A worker thread that died on its first pass leaves two listeners, a green `/healthz` and a queue
    that never moves — the failure an operator notices as "it has been translating for six hours" while
    the numbers do not change. `Worker.run` writes `worker_heartbeat` every fifteen seconds, so the age
    of that one row is the only honest answer to "is anybody working", and this is the check that reads it.
    """
    beat = db.setting("worker_heartbeat") or {}
    if not isinstance(beat, dict) or not beat.get("at"):
        return Check(
            "worker_loop",
            WARN,
            "no heartbeat: no queue loop has run against this database "
            "(is `--role all` or `--role worker` actually up?)",
        )
    age = repo.now() - float(beat["at"])
    who = str(beat.get("worker") or "unknown")
    if age > WORKER_STALE_S:
        return Check(
            "worker_loop",
            WARN,
            f"{who}: last pass {int(age)}s ago — the loop is stopped, or the process holding it died",
        )
    return Check("worker_loop", OK, f"{who}: last pass {int(age)}s ago")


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
        # Not a failure and not a pass: the store is the service's to create, and a doctor that creates it
        # (as root, on the server) leaves directories inside a store the service user owns and cannot
        # write into. So the question is answered with the fact and the fix.
        return Check(
            "blob_store",
            WARN,
            f"{store.root} does not exist yet: the service creates it on its first run "
            "(deploy/setup.sh makes the parent and owns it to the service user)",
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
            f"{store.root} resolves to {store.root.resolve()} — not on /models "
            f"({free} GB free); the root filesystem must not hold this",
        )
    return Check("blob_store", OK, f"{store.root.resolve()}, {free} GB free")


def check_disk(cfg: Config, store: Store, *, server: bool = True) -> Check:
    """Free space on the filesystem the object store lives on, against a number the operator chose.

    This is the one capacity fact in the system with a deadline attached to it. The store is immutable
    for the life of a novel (rule 4) and a fix round writes another candidate rather than editing one,
    so the tree only grows; `app/purge.py` is the single place bytes come back and it is deliberately
    manual. Nothing truncates a chapter or caps an output to fit (rule 12), so when the disk is full the
    next thing that happens is a failed job whose model tokens were already spent, reported as a
    translation error three screens away from a filesystem. `/healthz` prints `store_free_gb` and always
    has; printing a number next to no threshold is how it stayed unread.
    """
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
        # Red only on a box that claims to be the server (rule 40), and the number that decided it is in
        # the sentence either way, so the two printings cannot be confused for each other.
        remedy = "" if server else " (a dev box: a warning, not a fault)"
        return Check(
            "disk_space",
            FAIL if server else WARN,
            f"{free} GB free on {store.root}, below the {floor} GB floor{remedy}: the object store only "
            "grows (rule 4) and a job that cannot write has already spent its model call. Purge an "
            "archived novel (`DELETE /api/novels/{id}`, rule 47), move ARMARIUM_STORE, or raise the "
            "floor if this box really is meant to run this close",
        )
    if free < floor * 2:
        return Check(
            "disk_space", WARN, f"{free} GB free on {store.root}: above the {floor} GB floor, under twice it"
        )
    return Check("disk_space", OK, f"{free} GB free on {store.root} (floor {floor} GB)")


def _role_split(res, provider: Provider) -> str:
    """` (translator=Qwen4-35B, reviewer=Qwen3.8-27B)` when the roles are split across
    models: a check that names one model while the prompts run on two is a check that
    misleads about what translated the chapter."""
    roles = {r: m for r, m in (res.roles or {}).items() if m and m != provider.model}
    if not roles:
        return ""
    return " (" + ", ".join(f"{r}={m}" for r, m in sorted(roles.items())) + ")"


def check_provider(llm: LLM | None, provider: Provider) -> Check:
    if llm is None:
        return Check("model_router", SKIP, "no provider configured in settings")
    res = llm.preflight()
    if not res.ok:
        return Check("model_router", FAIL, f"{provider.base_url} model {provider.model}: {res.reason}")
    return Check(
        "model_router",
        OK,
        f"{provider.base_url} serves {provider.model}{_role_split(res, provider)}, "
        f"probe {res.latency_ms} ms, {len(res.models)} model(s)",
    )


def check_edge_key(cfg: Config) -> Check:
    if not cfg.edge_key:
        return Check("edge_key", WARN, "unset: dev mode, loopback bind only")
    a, b = _read_env(cfg.panel_env), _read_env(cfg.repo_env)
    if not a or not b:
        # Which of the two, and whether it is missing or merely private. "not readable here" about a file
        # that does not exist sends an operator to chmod, on the wrong file, on a box that has not merged
        # the panel fragments yet — and this is the one check that answers the question a first deploy
        # cannot answer for itself (do the two sides agree?), so it has to name which silence it is
        # hearing, the way rule 43's router probe and rule 61's two endings do.
        missing = [
            p for p, got in ((cfg.panel_env, a), (cfg.repo_env, b)) if not got and not os.path.isfile(p)
        ]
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
    """The address the guest is told to post its answers to, and whether anything can reach it.

    It is derived from the address this process binds — the only address guaranteed to have a listener —
    which is right on a laptop and quietly wrong on the server, where Traefik arrives at the docker
    host-gateway address while the guest arrives over `virbr0`. A wildcard bind is worse still: the URL
    the guest is handed would be `http://0.0.0.0:8791`, which is the guest's own door. And a loopback
    bind with a guest configured is the state a fresh install is in before the edge merge, so it is said
    as a warning with its consequence rather than as a failure: while the app binds loopback, the guest
    cannot submit anything, and every scrape will fail as "submit failed".
    """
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
            "it can reach (RUNBOOK step 3's firewall rule has to name the same destination)",
        )
    return Check(
        "submit_address",
        OK,
        f"the guest submits to {url}"
        + ("" if cfg.submit_host else " (derived from ARMARIUM_BIND)")
        + "; RUNBOOK step 3 must allow this destination from the guest's network",
    )


def check_traefik(cfg: Config) -> Check:
    """The UI port is the only thing Traefik may route, no router rule may claim the internal submit
    namespace/port, and the upstream has to name an address something is listening behind.

    The third clause is the one that bites on a first deploy. The app is a host process and Traefik is a
    container, so the upstream in `armarium.yml` is the docker host-gateway address — and if `.env` still
    says `ARMARIUM_BIND` is loopback (which is what `.env.example` ships, and right for a laptop), every
    request 502s with **nothing in the app's log**, because the connection never arrives. A route that
    points at `127.0.0.1` is the same trap wearing a different hat: that is Traefik's own loopback.
    """
    path = f"{cfg.traefik_dynamic}/armarium.yml"
    p = Path(path)
    if not p.exists():
        return Check("traefik_routes", SKIP, f"{path} not present (dev box)")
    text = p.read_text(encoding="utf-8")
    if str(cfg.submit_port) in text:
        return Check(
            "traefik_routes",
            FAIL,
            f"submit port {cfg.submit_port} appears in a router/service: the internal "
            "namespace must stay unrouted",
        )
    if f":{cfg.port}" not in text and "url:" not in text:
        return Check("traefik_routes", FAIL, f"service does not point at :{cfg.port}")

    # The upstream's *address and port*. Quote-agnostic and prefix-agnostic the way `_virsh_ip` is: a
    # regex that quietly fails to match would turn "where does the route point" into "nobody asked", so
    # a file with no readable url is said as a WARN rather than passing on the coarse `:{port}` test.
    m = re.search(r"""url:\s*["']?https?://([^/:\s"']+)(?::(\d+))?""", text)
    if m is None:
        return Check(
            "traefik_routes",
            WARN,
            f"only :{cfg.port} is mentioned, but no loadBalancer url could be read out of {path}",
        )
    upstream, upstream_port = m.group(1), m.group(2) or ""
    # Two placeholder shapes live in this file's history. `__X__` is the panel's own convention, owned
    # by a sed line in `stack_sync_configs` and legal only in a file that sed rewrites; the route file
    # is not one of those, so the host and port here are substituted by hand and marked `REPLACE_ME_*`
    # (a `__` token in here turns the *panel's* doctor red and rolls its whole update back). Either one
    # reaching Traefik is a 502 with an empty app log, so both are refused here.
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
        # A name, not an address (a compose service, `host.docker.internal`). Nothing to compare against
        # `ARMARIUM_BIND`, and guessing would be worse than saying what was seen.
        return Check("traefik_routes", OK, f"only :{cfg.port} is routed, upstream {upstream} (a name)")
    if addr.is_loopback:
        return Check(
            "traefik_routes",
            WARN,
            f"the service dials the loopback address {upstream}:{upstream_port or cfg.port}, which inside "
            "Traefik's container is the container itself — the app is never reached and every request 502s "
            "with nothing in its log. Point the route at the docker host-gateway address",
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
    return Check("vm", OK, f"{vm.base} up, {info.get('domains', '?')} allowlisted domain(s)")


def check_vm_firewall(vm: VMClient | None) -> tuple[Check, Check]:
    """The guest reports its own nftables state: the proxy must be the only path to a
    public address, and RFC1918/edge (except the app) blackholed."""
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


def check_allowlist(cfg: Config, db: DB, vm: VMClient | None) -> Check:
    rows = [str(r["domain"]) for r in repo.allowlist_rows(db)]
    if vm is None:
        return Check("allowlist_sync", SKIP, f"DB holds {len(rows)} domain(s); no VM to compare")
    try:
        info = vm.healthz()
    except VMError as e:
        return Check("allowlist_sync", FAIL, e.reason)
    want = scrape_contract.allowlist_sha256(rows)
    got = info.get("allowlist_sha256", "")
    if not got:
        return Check("allowlist_sync", WARN, "guest reported no allowlist hash")
    if got != want:
        return Check("allowlist_sync", WARN, f"drift: DB {len(rows)} domain(s) != applied in guest")
    return Check("allowlist_sync", OK, f"{len(rows)} domain(s) applied in the guest")


def check_submit_token(cfg: Config, *, vm: VMClient | None = None) -> Check:
    """The machine token, in both directions, proven rather than assumed.

    Nothing else in this report asks the question, and every other answer stays plausible without it.
    An unset `ARMARIUM_SUBMIT_TOKEN` leaves the submit listener answering 403 "disabled" to everything
    (`app/api/submit.py`), so a guest that was baked with the same empty value crash-loops on start
    (`app/guest/agent.py` exits 2, and `Restart=always` hides that as flapping rather than as a failure).
    The app still starts — `Config.missing_for_run()` only insists on the DB and the store — so what a
    person sees is a UI that works, an Operations page that looks idle, and no chapter that ever moves.
    `vm` is not used to decide anything; it is accepted so the caller can pass what it passes to
    `check_vm`, and it names the box whose silence would otherwise be blamed on the box.
    """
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
        return Check(
            "submit_token", WARN, f"only {len(cfg.submit_token)} characters: use 32+ random hex bytes"
        )
    if vm is None or not cfg.vm_ip:
        return Check("submit_token", OK, f"set ({len(cfg.submit_token)} chars); no VM to ask")
    # The one proof available over the wire: the guest answers, and it answers *this* token.
    try:
        vm.healthz()
    except VMError as e:
        return Check(
            "submit_token",
            SKIP,
            f"set locally; the guest did not confirm it ({e.reason[:120]}) — check_vm names the box",
        )
    return Check("submit_token", OK, "set, and the guest authenticates with the same value")


def check_allowlist_configured(db: DB) -> Check:
    """Is any site allowed at all? Separate from `allowlist_sync` on purpose.

    `check_allowlist` answers one question — do the database and the box hold the *same* list — and it
    correctly answers "yes, both empty" on a fresh install. This answers the other question, which is
    whether there is anything to scrape: an empty list means the guest's proxy refuses every host, so
    the first novel an operator pastes queues an adapter draft whose evidence pass is refused at the
    proxy and fails three layers from its cause. Two facts, two checks: the day they shared one verdict,
    "in sync" and "configured" kept overwriting each other (see `test_an_empty_applied_allowlist_…`).
    """
    rows = [str(r["domain"]) for r in repo.allowlist_rows(db)]
    if not rows:
        return Check(
            "allowlist_configured",
            WARN,
            "no site is allowed yet: the guest's proxy denies every host, so add the site's domain in "
            "Operations before adding a novel — adding a novel does not allow its host, deliberately",
        )
    return Check("allowlist_configured", OK, f"{len(rows)} domain(s) allowed")


def check_agent_version(vm: VMClient | None) -> Check:
    """Is the box that will run the chapter built from the tree that is building the chapter?

    A rebuilt image is not the running guest (rule 26), and this pair was printed at operators for weeks
    without ever being compared: `local-loop.sh` and `sync.sh` both say `agent 1.7.1` while the checkout
    says `1.7.2`, and the only reader of the difference was a human scrolling ssh output. It matters
    because that number is the one handle on which `pi` invocation, which tool allowlist, which briefs and
    which rendered `models.json` answered a chapter — the same kind of fact the adapter and allowlist
    digest comparisons above exist to hold, and the reason image 0.2.9 could ship a `models.json.in` whose
    thinking level the router refuses while every screen reported a healthy guest.

    WARN and not FAIL: a box built from an older tree still runs jobs, and a server updated in the last
    ten minutes is legitimately ahead of its running disk until `make guest` and a boot catch up.
    """
    from app.guest import (
        agent as guest_agent,
    )  # local: the doctor runs app-side and need not load the guest half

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
            f"the guest reports no agent_version: an image too old to say which agent it runs, and the "
            f"checkout is {want}. Rebuild",
        )
    if got != want:
        return Check(
            "vm_agent_version",
            WARN,
            f"the box runs agent {got}, this checkout is {want}: the disk behind the code (briefs, tool "
            "allowlists and the rendered models.json all travel in the image). Rebuild with `make guest`, "
            "then undefine/define/start as rule 26 says",
        )
    return Check("vm_agent_version", OK, f"agent {got}, the version this tree dispatches")


def check_agent_router(provider: Provider, vm: VMClient | None) -> Check:
    """Can a translation agent, running in the guest, actually reach the model router?

    `model_router` answers "can *this* process reach the router", and for a long time that was
    green while the guest had no route to it at all — because the agents are designed to run in
    the scraper VM and the firewall only ever allowed the proxy out. Two different questions,
    and conflating them is how a system reaches the point where every translate job would fail
    in a box that reports itself healthy.
    """
    if vm is None:
        return Check("vm_agent_router", SKIP, "no VM")
    if not provider.base_url:
        return Check("vm_agent_router", SKIP, "no provider configured in settings")
    try:
        info = vm.healthz()
    except VMError as e:
        return Check("vm_agent_router", SKIP, f"guest unreachable ({e.reason})")
    where = urlsplit(provider.base_url)
    host = where.hostname or ""
    port = str(where.port or (443 if where.scheme == "https" else 80))
    pushed = info.get("router") or {}
    installed = str(((info.get("firewall") or {}).get("egress") or {}).get("router_exception") or "none")
    if not pushed.get("pushed"):
        return Check(
            "vm_agent_router",
            WARN,
            f"no router exception pushed: the guest cannot reach {host}:{port}. Harmless while "
            "translation runs in the app container; the day the agents run in the guest, every "
            "translate job fails there",
        )
    if str(pushed.get("host")) != host or str(pushed.get("port")) != port:
        return Check(
            "vm_agent_router",
            WARN,
            f"guest was told {pushed.get('host')}:{pushed.get('port')}, settings say {host}:{port}"
            " — the provider moved and the guest is still confined to the old one",
        )
    if installed in {"none", "invalid", ""}:
        return Check(
            "vm_agent_router",
            WARN,
            f"pushed {host}:{port} but the firewall reports {installed!r}: armarium-nft.path is"
            " not reinstalling the rules",
        )
    # The two digests, both off the one page: what the box was *told* and what `nft` *installed*. The
    # host/port checks above cannot see an address change (a CDN moves, the resolver answers differently)
    # and cannot see a reload that never ran, and this field has been written by the installer since the
    # confinement was built with the reader missing — the shape rule 49 keeps hitting: a fact recorded, a
    # table nobody reads.
    want = str((info.get("agents") or {}).get("router_sha256") or "").strip().lower()
    got = scrape_contract.installed_router_sha(info)
    if want and not got:
        return Check(
            "vm_agent_router",
            WARN,
            f"{host}:{port} was pushed but the guest cannot say its ruleset holds it "
            f"(firewall reports {installed!r}): armarium-nft-reload has not installed it, or the image "
            "predates the digest and needs a rebuild",
        )
    if want and got and want != got:
        return Check(
            "vm_agent_router",
            WARN,
            f"guest ruleset holds router exception {got[:12]}, the pushed file says {want[:12]} "
            f"({host}:{port}) — the exception the agents need is not the one in the kernel: check "
            "`systemctl status armarium-nft.path armarium-nft-reload.service` in the guest",
        )
    both = f"{host}:{port}" + (f", digest {got[:12]}" if want and got else "")
    return Check("vm_agent_router", OK, f"{both} reachable from the agent uid ({installed})")


def check_agent_model_key(vm: VMClient | None, provider: Provider) -> Check:
    """Will a `pi` run in the guest be *accepted* by the router? Not "can it get there" — that is
    `vm_agent_router`; this is the credential.

    The model key exists twice on purpose (AGENTS rule 43): in the app's environment, and baked into the
    guest image by `build.sh`, because the box has no path to the panel's secrets. Rotating the fleet key
    therefore leaves two copies that disagree until someone rebuilds the disk, and until this check
    existed nothing could see it. `model_router` asks the router with the *new* key and passes;
    `vm_agent_router` reads the firewall and passes; `agents.key` says only "a string is in the env file".
    Every chapter then fails with a 401 and the operations page says `failed`, which is rule 43's sentence
    — "a key the router does not recognise turns every agent run into a 401 that reads like a model
    problem" — arriving with a green doctor attached to it.

    One `GET /models`, answered by the guest itself, so the answer is about the box that does the work.
    """
    if vm is None:
        return Check("vm_agent_model_key", SKIP, "no VM")
    if not provider.base_url:
        return Check("vm_agent_model_key", SKIP, "no provider configured in settings")
    try:
        res = vm.model_probe(provider.models_url)
    except VMError as e:
        if e.status == 404:
            return Check(
                "vm_agent_model_key",
                WARN,
                f"the guest has no /guest/model_probe ({e.reason}): its image predates this check, so "
                "nothing can say whether the key baked into it is the one the fleet uses. Rebuild",
            )
        return Check("vm_agent_model_key", SKIP, f"the guest did not answer the probe: {e.detail}")
    reason = str(res.get("reason") or "")
    theirs = str(res.get("key_sha256") or "")
    ours = scrape_contract.key_sha256(provider.api_key())
    drifted = (
        f"the guest's key is not the app's (guest {theirs[:12]}, app {ours[:12]}): the image was built "
        "against a key this box no longer holds. It works while the old key is still valid and fails "
        "every chapter the moment it is revoked — copy the current value into .env and rebuild (rule 43)"
    )
    if res.get("router_pushed") is False:
        # Nothing is open towards the router, so the request could not leave: a fresh boot, where
        # `/var/lib/armarium` is tmpfs and the exception arrives on the worker's first pass. That half is
        # `vm_agent_router`'s fact and the guest's own sentence says `make sync`. But the digest comparison
        # needs no network at all, so an unanswered probe still answers the half this check exists for.
        if ours and theirs and ours != theirs:
            return Check("vm_agent_model_key", WARN, drifted)
        return Check("vm_agent_model_key", WARN, reason or "no router exception pushed since this boot")
    if not res.get("ok"):
        # Three answers and they are not the same severity. A box with no key at all, or a key the router
        # refuses, is a box that cannot translate one chapter — `check_submit_token` fails on exactly that
        # reasoning for the machine token (rule 43), and the model key is the same shape: the app keeps
        # serving the UI and looks merely idle. A box that could not reach the URL at all is the
        # firewall's, and `vm_agent_router` is already standing there with the digest comparison.
        fatal = res.get("status") in (401, 403) or res.get("key") is False
        return Check(
            "vm_agent_model_key",
            FAIL if fatal else WARN,
            reason or f"the probe said nothing ({res.get('status')})",
        )
    if ours and theirs and ours != theirs:
        return Check("vm_agent_model_key", WARN, drifted)
    return Check(
        "vm_agent_model_key",
        OK,
        f"{provider.models_url} accepted the key baked into the guest (digest {theirs[:12]}), "
        f"{res.get('models')} model(s) answered",
    )


def check_adapter_registry(cfg: Config, db: DB, store: Store | None) -> Check:
    """What the table says is active, against what this process can actually load.

    An adapter is three things that have to agree - an object in the store, a row saying it is active,
    and a module that imports - and the interesting failures are the ones where only two of the three
    agree: a row pointing at an object that was never written, or source that a newer registry refuses
    to execute. Both would otherwise surface as a scrape job parked with "no adapter for this site".
    """
    if store is None:
        return Check("adapter_registry", WARN, "no object store: no adapter can be installed")
    try:
        rows = adapters_runtime.active_rows(db)
        # The read-only half, into a registry that dies with this check: the doctor is asked what the
        # table can load, not asked to rebuild the service's files as root.
        out = adapters_runtime.materialize(
            db, store, cfg.adapter_dir, adapters_runtime.Registry(), write=False
        )
    except Exception as e:  # a broken registry must be loud here, not at scrape time
        return Check("adapter_registry", FAIL, f"{type(e).__name__}: {e}")
    active = {str(r["site_id"]) for r in rows if str(r["state"]) == "active"}
    seen: dict[str, int] = {}
    for row in rows:
        if str(row["state"]) == "active":
            seen[str(row["site_id"])] = seen.get(str(row["site_id"]), 0) + 1
    twins = sorted(site for site, n in seen.items() if n > 1)
    if twins:
        # `materialize()` writes one file per site, so two active rows means one of them is a lie about
        # what the guest is running. `adapters_runtime.install` retires the older row now; this catches a
        # database that predates that rule, or a row written around it.
        return Check(
            "adapter_registry",
            FAIL,
            f"{len(twins)} site(s) with more than one active adapter row: {', '.join(twins)} — "
            "one site can only be one source at a time",
        )
    if not active:
        return Check(
            "adapter_registry",
            OK,
            "no adapters installed yet: one is built the first time a novel from a new site is added",
        )
    if out["refused"]:
        worst = "; ".join(f"{sid}: {p[0]}" for sid, p in sorted(out["refused"].items()))
        return Check("adapter_registry", FAIL, f"refused by the registry - {worst}")
    missing = sorted(active - set(out["loaded"]))
    if missing:
        return Check("adapter_registry", FAIL, f"active but not loaded: {', '.join(missing)}")
    loaded = ", ".join(f"{sid}@{adapters_runtime.REGISTRY[sid].adapter_version}" for sid in out["loaded"])
    return Check("adapter_registry", OK, f"{len(out['loaded'])} installed: {loaded}")


def open_reported_db(cfg: Config) -> tuple[DB, Check | None]:
    """Open the database the doctor is asked about, and never create it.

    The doctor is a question about state the service owns, and on the server it is run as root
    (`ufw status` needs it) while the unit runs as `armarium`. Opening a missing SQLite path read-write
    *creates* the file — root-owned, in a directory the service user owns, at the exact moment the
    RUNBOOK tells the operator to run the doctor and then start the unit. The service then starts,
    binds both ports, answers `/healthz`, and cannot write its own queue.

    So a file that is there is opened; a file that is not there is reported, and the checks that want a
    database run against an empty one in memory. WARN and not FAIL because "the service has not run
    yet" is the state a fresh install is supposed to be in when the doctor is run for the first time.
    """
    path = (cfg.db_path or "").strip()
    if not path:
        return DB.open(":memory:"), None
    if not os.path.exists(path):
        return DB.open(":memory:"), Check(
            "database_present",
            WARN,
            f"{path} does not exist: nothing has run against it yet. Start the unit "
            "(systemctl start armarium) and run this again — the service creates it as its own user, "
            "and this program deliberately will not create it for him",
        )
    return DB.open(path), None


def run(
    cfg: Config,
    *,
    local: bool = True,
    vm: VMClient | None = None,
    db: DB | None = None,
    store: Store | None = None,
    host: bool | None = None,
    host_runner=None,
    unit: str = "armarium",
    domain: str = "armarium-guest",
    service_user: str = "armarium",
) -> Report:
    """`host` is the half that needs this machine's tools — systemctl, virsh, ufw, the ownership of the
    state directories — and it defaults to "on unless --local", because those are exactly the things the
    app cannot see from inside its own process and exactly the things that have made a dead deployment
    look green. `host_runner` is the command runner, injected by any test that would rather answer
    `virsh` than run it."""
    rep = Report()
    if db is None:
        db, missing = open_reported_db(cfg)
        if missing is not None:
            rep.add_check(missing)
    if store is None:
        # `create=False`: the doctor asks about the store, it does not lay it down. See `open_reported_db`
        # for the same argument about the database, one directory away.
        store = Store.open(cfg.store_root or "/tmp/armarium-store", create=False)

    rep.add_check(check_healthz(db))
    rep.add_check(check_db_writable(db))
    rep.add_check(check_worker(db))
    rep.add_check(check_store(store, server=not local, prefix=cfg.store_prefix))
    rep.add_check(check_disk(cfg, store, server=not local))
    provider = Provider.from_settings(db.setting("provider") or {})
    llm = LLM(provider) if provider.base_url and provider.model else None
    rep.add_check(check_provider(llm, provider))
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
    rep.add_check(check_allowlist(cfg, db, vm))
    rep.add_check(check_allowlist_configured(db))
    rep.add_check(check_agent_router(provider, vm))
    rep.add_check(check_agent_model_key(vm, provider))
    rep.add_check(check_agent_version(vm))
    rep.add_check(check_adapter_registry(cfg, db, store))

    want_host = (not local) if host is None else host
    if want_host:
        # imported here, not at the top: `app.doctor_host` is a module *about* `Check`, and a cycle
        # between the two is the price of putting the host checks in their own file. It is paid at call
        # time instead, which is also where the real command runner lives.
        from app.doctor_host import host_checks, shell_runner

        for c in host_checks(
            cfg, run=host_runner or shell_runner, unit=unit, domain=domain, service_user=service_user
        ):
            rep.add_check(c)
    return rep


def main() -> int:
    from app.env import apply_env_file

    apply_env_file()
    ap = argparse.ArgumentParser(prog="armarium-doctor")
    ap.add_argument("--local", action="store_true", help="dev-box subset (no host/libvirt checks)")
    ap.add_argument("--host", action="store_true", help="run the host checks even with --local")
    ap.add_argument("--unit", default="armarium", help="systemd unit name (default: armarium)")
    ap.add_argument("--domain", default="armarium-guest", help="libvirt domain name of the scraper VM")
    ap.add_argument("--service-user", default="armarium", help="user the unit runs as")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    cfg = Config.from_env()
    rep = run(
        cfg,
        local=args.local,
        host=True if args.host else None,
        unit=args.unit,
        domain=args.domain,
        service_user=args.service_user,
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
