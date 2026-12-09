"""The scraper VM's agent — the guest half of the dispatch/submit contract.

Runs inside the guest and listens on the private edge segment. It is the only listener in
the image, it is authenticated with the machine token in both directions, and it grants
nothing beyond scraping: no model access, no panel, no shell, no UI.

What it does is exactly what `test/mocks/vm_stub.py` does, because both call
`app.scrape_contract.run_scrape` — the mock is the executable definition of the contract,
and the guest is not allowed to drift from what the tests prove.

Egress from this process is confined twice: the fetcher refuses any host that is not on
the allowlist the app pushed, and the guest's nftables sends everything that is not the
local proxy to /dev/null. Both are deliberate: reachability is not a gate.

Run it with no arguments to take everything from the environment (see .env.example), or
pass the flags by hand when testing it against the mock site on a laptop.
"""

from __future__ import annotations

import argparse
import contextlib
import ipaddress
import json
import os
import shutil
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

from adapters import REGISTRY
from adapters.base import Blocked, FetchError
from adapters.registry import AdapterRejected, check_source
from adapters.registry import sha256 as adapter_sha256
from app import env, guest_evidence, scrape_contract, translate_contract
from app.env import DEFAULT_UI_PORT, GUEST_AGENT_CONFIG
from app.fetch import HttpFetcher
from app.pacing import Pacer

# Patch bump when the box's behaviour changes, because this string is the only answer to "is the
# VM behind the checkout?" that the operator can see without root. 1.2.1: the scrape handler
# honours `budget_s` (a visit stops inside its own time budget instead of running past the
# app's patience) and a site that never answered is no longer reported as one that refused us.
AGENT_VERSION = "1.7.3"  # 1.7: /guest/model_probe answers with the key this box was built with; 1.7.1 says so at once when no router exception exists yet; 1.7.2 sends the endpoint's own refusal sentence home and keeps the run that got one; 1.7.3 puts that sentence's facts before the provider's body, because the reason is stored truncated
FIREWALL_UNIT = "armarium-nft.service"
# The key's name in `/etc/armarium/guest.env`, and the *literal* placeholder the committed
# `models.json.in` carries for pi to expand. The runner substitutes the base URL and the model and
# never this: a rendered models.json with the secret in it sits in a directory the agent can read,
# and the text it is translating was written by whoever runs the novel site.
KEY_PLACEHOLDER = "$ARMARIUM_LLM_API_KEY"
KEY_ENV = "ARMARIUM_LLM_API_KEY"
#: The environment a `pi` run is spawned with: an allowlist, never this process's environment.
#: This box's own environment comes from `/etc/armarium/guest.env` and carries
#: `ARMARIUM_SUBMIT_TOKEN` — the one credential that may post into the app's machine listener — and
#: every `pi` run is a process full of model-controlled code reading hostile text, whose tool list
#: includes `read`, which is every thing it takes to open `/proc/self/environ`. The agent has no use
#: for that token: it does not submit, this process posts the answer home after the run. Servitor's
#: launcher makes the same cut for the same reason ("env is an explicit allowlist, never the app's
#: inherited environment"), and `test_guest_runner` proves the machine token never arrives.
PI_ENV_NAMES = ("PATH", "LANG", "LC_ALL", "TZ", "USER", "LOGNAME", "SHELL", "TERM")
#: How many failed runs keep their evidence in `/var/lib/armarium` before the next run sweeps the
#: older ones. A run that died leaves its work directory, its `models.json` and its event stream
#: behind on purpose — "pi exited 1" is not a diagnosis — but that path is tmpfs, so the keeps are
#: RAM, and a long night of failures is a guest that OOM-kills its own next run and reports it as a
#: failed job with nothing in the UI naming memory as the cause.
KEEP_FAILED_RUNS = 3
# The two names `agent-config/models.json.in` carries for the runner to fill in per run: the base URL
# and the model are the app's settings, not facts about this build, so they arrive in the job. Named
# by concatenation, not as literals: the env gate reads every `ARMARIUM_*` word in this tree and asks
# .env.example about it, and these two are placeholders in a template, not settings anyone sets here.
AT = chr(64)  # "@"
MODEL_PLACEHOLDER = f"{AT}ARMARIUM_PI_MODEL{AT}"
BASE_PLACEHOLDER = f"{AT}ARMARIUM_ROUTER_BASE_URL{AT}"
CONTEXT_PLACEHOLDER = f"{AT}ARMARIUM_PI_CONTEXT{AT}"
MAX_TOKENS_PLACEHOLDER = f"{AT}ARMARIUM_PI_MAX_TOKENS{AT}"
# Every hole `render_models` fills, as one list. The smoke test in the image renders the same template and
# used to do it with its own `sed`, which knew two of these four — so the file it handed pi still had
# `"contextWindow": @ARMARIUM_PI_CONTEXT@` in it, pi parsed no config at all, and reported `Model
# "armarium/x" not found`, which is a sentence about the model and a bug in the test. Anything that renders
# this template fills this list or has no business rendering it.
PLACEHOLDERS = (BASE_PLACEHOLDER, MODEL_PLACEHOLDER, CONTEXT_PLACEHOLDER, MAX_TOKENS_PLACEHOLDER)
# The env names this box falls back to when the job's settings carry no number (documented in
# `.env.example`, because an operator who greps for a name in the template should land there).
MAX_TOKENS_ENV = f"{AT}ARMARIUM_PI_MAX_TOKENS{AT}".strip(AT)
CONTEXT_ENV = f"{AT}ARMARIUM_PI_CONTEXT{AT}".strip(AT)
#: pi's own default `maxTokens` is 16 384 and `contextWindow` 128 000, and on an OpenAI-compatible
#: endpoint reasoning and the answer **share** that output limit. Two live drafting runs ended inside
#: their own thinking — 18 570 and 20 741 output tokens, the last message a thinking block, no tool
#: call: the answer was not lazy, it was cut off. Nothing here limits thinking (AGENTS rule 12); the fix
#: is to tell pi how much room the model actually has, from the app's own settings, with a floor for a
#: router that advertises no window.
#: Only for a router that advertises no window at all; the router's own `max_model_len` (250 000 and
#: 500 000 on the models this project runs against) outranks it, and pi's 128 000 does not.
PI_DEFAULT_CONTEXT = 131072
#: What is left for the answer once the prompt is accounted for. The number sent as `maxTokens` is the
#: model's window less this margin, because a request that asks for more than the window leaves is refused
#: outright by a vLLM-style endpoint — so the largest honest request is the window, not a made-up limit.
#: Nothing here caps reasoning: pi's compaction keeps a long task running inside it.
PI_OUTPUT_MARGIN = 8192
DEFAULT_PI_FLAGS = (
    "--no-session",
    "--no-extensions",
    "--no-skills",
    "--no-context-files",
    "--mode",
    "json",
)


def _atomic_write(path: Path, payload: str, mode: int = 0o600) -> None:
    """Write a config file so any other process reading it sees a whole file or nothing.

    Both files this agent writes have a reader that reacts to the file *appearing*: the proxy
    re-reads its allowlist, and `armarium-nft.path` fires the root-run firewall unit the moment
    the router exception changes. `write_text` truncates and then writes, and the change is
    published at the truncate — so the reader can open the file while it is empty. That is not
    hypothetical: the first push of a router exception reloaded nftables against a zero-byte
    file, and the box came up reporting, perfectly truthfully, `router exception none`. The
    proxy has always had this reader, and got lucky only because it polls.

    Same directory, a mode fixed *before* the content lands, `fsync`, then `os.replace`: rename
    is atomic within a filesystem, and it is the rename the watcher sees.

    The mode is a parameter because the two files have different readers. The router exception is
    read only by root, so owner-only is right. The proxy allowlist is read by a *different
    unprivileged user* (`armarium-proxy`) — a *different group*, because a file's group comes from
    the process that created it and not from its directory. The first version of this helper
    shipped 0600 for both and the real loop failed every scrape with "not on the site allowlist",
    which was true from where the proxy sat: it could not open its own config, and healthz
    cheerfully reported the digest the agent had just written.
    """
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
            tmp.unlink()  # only still there if something failed between open and replace


class GuestError(RuntimeError):
    def __init__(self, reason: str, *, status: int = 500) -> None:
        super().__init__(reason)
        self.reason, self.status = reason, status


@dataclass
class Guest:
    """The guest's whole world: a token, an allowlist, a pacer and a proxy config file."""

    token: str
    submit_url: str = ""
    proxy: str | None = None
    state_dir: Path = field(default_factory=lambda: Path("/var/lib/armarium"))
    proxy_conf: Path | None = None
    allowlist: list[str] = field(default_factory=list)
    port: int = 0  # filled by whoever binds the server
    firewall_state_path: Path = Path("/run/armarium/firewall-state.json")
    #: which address the agents may reach outside the proxy, pushed by the app. The file is
    #: what armarium-nftables.sh reads, and armarium-nft.path fires when it changes
    router_conf: Path | None = None
    reload_requests_stuck: str | None = None
    sleep: object = time.sleep  # the politeness wait; a test may watch it instead of feeling it
    site_base: str = ""  # dev/test only: rewrite the mock site's URLs onto a laptop port
    #: --- translation agents -------------------------------------------------
    #: The runner's world. `pi` and `agent-config/` are installed by the image; the API key is the
    #: only secret in the box and it is read once, from the environment, into a command line that
    #: nothing but root and this uid can read.
    pi_bin: str = "pi"
    config_root: Path = Path(GUEST_AGENT_CONFIG)
    jobs_dir: Path | None = None
    agent_root: Path | None = None
    api_key: str = ""
    #: one run at a time: `pi` is the heaviest thing in this box and `MemoryMax` is sized for it
    agent_concurrency: int = 1
    #: Names added to the spawn env beyond `PI_ENV_NAMES`. Production passes nothing; the offline fake
    #: `pi` needs two, and the allowlist means a test may no longer reach into a run by editing its own
    #: environment — which is the point of having one.
    pi_env_extra: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.state_dir = Path(self.state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.proxy_conf = self.proxy_conf or self.state_dir / "proxy-allowlist.json"
        self.pacing_path = self.state_dir / "pacing.json"
        self.pacer = Pacer.load(self.pacing_path)
        self.started = time.time()
        self.journal: list[dict] = []
        self.dispatches: list[dict] = []
        self.probes: list[str] = []
        # Every agent run this box has answered, in order: the doctor and `local-loop.sh` read the
        # same list the health endpoint reports, so "what did the box do?" has one answer.
        self.agent_runs: list[dict] = []
        self._agent_slots = threading.Semaphore(max(1, int(self.agent_concurrency)))
        self.jobs_dir = Path(self.jobs_dir or self.state_dir / "jobs")
        # adapters the app pushed before the last reboot. tmpfs, so on a fresh boot this is empty
        # and the worker's sync pushes them again; a file the registry refuses is left for a human.
        self.loaded_adapters = REGISTRY.load_dir(self.state_dir / "adapters")
        self.agent_root = Path(self.agent_root or self.state_dir / "agents")
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.agent_root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        if self.proxy_conf.exists():
            try:
                self.allowlist = list(json.loads(self.proxy_conf.read_text())["domains"])
            except ValueError, KeyError, OSError:
                self.allowlist = []
        self.router_conf = Path(self.router_conf or self.state_dir / "router-exception.json")
        self.router: dict = {}
        if self.router_conf.exists():
            try:
                back = json.loads(self.router_conf.read_text(encoding="utf-8"))
                self.router = back if isinstance(back, dict) else {}
            except ValueError, OSError:
                self.router = {}

    # --- router exception ----------------------------------------------

    def _request_firewall_reload(self, digest: str) -> None:
        """Leave a one-shot request file for the root-run unit that installs the rules.

        Writing `router-exception.json` is not enough: `armarium-nft.path` has to notice, and
        `PathChanged=` does not. systemd puts an inotify watch on *the file's inode*, so the
        first replacement of the name kills the watch and every later push is silent. Measured,
        not theorised — the guest took three pushes, wrote each one faithfully, and reloaded the
        firewall exactly once, on the create at boot.

        So the request is a separate file with a name that has never existed before, made from
        the digest of what was pushed: a create in a watched directory is the one event a path
        unit reliably sees. `armarium-nftables.sh` deletes the requests after it installs them,
        which is what makes the glob go false again and leaves it armed for the next push. Same
        content twice in a row produces the same name and no new event, which is correct — there
        is nothing for the firewall to learn.
        """
        req = self.state_dir / f"router-exception.{digest[:12]}.req"
        try:
            # Deliberately *not* `_atomic_write`. The config file has to be published whole, but
            # this file's only readers are a path unit that cares about existence and a script
            # that deletes it: a rename would be two events in the watched directory (create the
            # temp, move it in) for a file nobody parses incrementally.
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
            # The exception file is on disk and the doctor will see the ruleset disagree with it;
            # do not turn a successful push into a 500 because the doorbell is stuck.
            self.reload_requests_stuck = str(e)

    def apply_router(self, host: str, addrs: list[str], port: int = 443, note: str = "") -> dict:
        """Open the model router to the agent's own uid, by literal address.

        The translation agents run in this box and have to reach one HTTPS endpoint. That is
        an exception to "only the proxy leaves", so it is as narrow as it can be: one uid, one
        port, literal addresses. The app resolves the name and pushes the numbers because a
        firewall that asks a resolver what it is allowed to reach is not a firewall, and this
        box has no business deciding its own permissions.

        Writing the file is the whole action: the agent is unprivileged and cannot load
        nftables, and should not be able to — the process reading hostile scraped text is not
        the process that decides what the machine may contact. `armarium-nft.path` fires on the
        change and the root-run unit reinstalls the rules, so the answer to "is it in effect?"
        is in `firewall.egress.router_exception`, reported from the installed ruleset and not
        from this file's existence.
        """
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
        payload = json.dumps(
            {
                "host": host,
                "addrs": literals,
                "port": port,
                "note": note,
                "pushed_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            },
            indent=1,
        )
        # The digest of the *decision*, from the same function the app's doctor uses: a name that
        # changed on every push would ask the firewall to reinstall rules it had just installed.
        digest = scrape_contract.router_sha256(host, literals, port)
        with self._lock:
            # The digest of what this box was told *before* this push, so "the provider moved" is a fact
            # the app can log. `push_router` has always asked for `changed` and no guest ever sent it, so
            # a router change left no line anywhere in the app's own event log.
            before = (
                scrape_contract.router_sha256(
                    str(self.router.get("host") or ""),
                    [str(a) for a in self.router.get("addrs") or []],
                    int(self.router.get("port") or 0),
                )
                if self.router and self.router.get("addrs")
                else ""
            )
            try:
                self.router_conf.parent.mkdir(parents=True, exist_ok=True)
                _atomic_write(self.router_conf, payload)
                back = json.loads(self.router_conf.read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:
                raise GuestError(f"cannot write the router exception at {self.router_conf}: {e}") from e
            if [str(a) for a in back.get("addrs") or []] != literals or int(back.get("port") or 0) != port:
                raise GuestError(f"router exception read back as {back}, expected {payload}")
            self.router = back
            self._request_firewall_reload(digest)
        self._log(
            "armarium-nft",
            f"router exception pushed: {host} ({','.join(literals)}) port {port}; "
            "armarium-nft.path reinstalls the rules",
        )
        return {
            "applied": {"host": host, "addrs": literals, "port": port},
            "sha256": digest,
            "changed": digest != before,
            "in_effect": self.firewall_state().get("egress", {}).get("router_exception", "unknown"),
            "restart": False,
        }

    def model_probe(self, models_url: str = "") -> dict:
        """Call the model router with the key this box was built with, and report what came back.

        The app can only ever prove its *own* credential works (`model_router` asks with the key in the
        app's environment). This box holds a second copy, baked into the image, and a fleet rotation that
        did not come with a rebuild leaves it holding the old one. `agents.key` could say only "some
        string is in the env file", which is why a guest that could not translate one chapter could still
        answer every health check. The URL comes from the app because the app owns the provider settings;
        the key never leaves this process, and its digest is the only form of it that goes back.

        The router exception is checked first because it says which of two silences this is. Measured on a
        box booted ten minutes before this line was written: the probe timed out at 30 s and the honest
        reading was "the firewall is wrong", when the truth was that `/var/lib/armarium` is tmpfs, the
        exception lives there, and nothing had pushed one since the boot — a state that is normal until
        the worker's first pass and fatal after it. The box knows which it is; a probe that did not ask it
        would send an operator to `nft list ruleset` for a fault that one `make sync` fixes.
        """
        url = str(models_url or "").strip()
        if not (self.router or {}).get("addrs"):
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
        if not self.router:
            return {"pushed": False}
        return {
            "pushed": True,
            "host": str(self.router.get("host") or ""),
            "addrs": [str(a) for a in self.router.get("addrs") or []],
            "port": int(self.router.get("port") or 0),
            "pushed_utc": str(self.router.get("pushed_utc") or ""),
        }

    # --- allowlist --------------------------------------------------------

    #: the digest the app's doctor compares against its own database
    sha = staticmethod(scrape_contract.allowlist_sha256)

    def apply_allowlist(self, domains: list[str], note: str = "") -> dict:
        """Rewrite the proxy's config and reload it: never a VM restart, never a re-sync.

        The proxy reads this file and resolves DNS itself, so a domain that is not in the
        list is unreachable rather than merely unloved — the guest cannot even look it up.
        """
        before = sorted(self.allowlist)
        wanted = sorted({d.strip().lower() for d in domains if d.strip()})
        with self._lock:
            applied = self._write_proxy_conf(wanted, note)
        reloaded = _reload_proxy()
        message = f"allowlist rewritten: {len(before)} -> {len(applied)} domains" + (
            f" ({note})" if note else ""
        )
        self._log("armarium-proxy", message)
        return {"applied": applied, "sha256": self.sha(applied), "reloaded": reloaded, "restart": False}

    # --- adapters ---------------------------------------------------------

    def apply_adapter(self, site_id: str, source: str, digest: str = "", *, note: str = "") -> dict:
        """Take one adapter's source, check it *here*, load it, then report what is in memory.

        The app already ran the same check, and that is exactly why this side runs it again: the app
        grading code it generated is the app marking its own homework, and this is the box that
        executes it. What is refused is an adapter that imports its own way onto the network, calls
        `eval`, or reaches for `__globals__` - the shapes a model produces when it "just needs" a
        quick request.

        The file goes to the one writable path (`/var/lib/armarium`, tmpfs), and what health reports
        afterwards comes from the loaded modules, never from what was asked for: an adapter the guest
        was told about and never loaded is the allowlist bug with a different hat on.
        """
        problems = check_source(source)
        mine = adapter_sha256(source)
        if not problems and digest and digest != mine:
            problems = [f"digest mismatch: sent {digest[:12]}, these bytes hash to {mine[:12]}"]
        if problems:
            raise GuestError(f"adapter {site_id} refused: " + "; ".join(problems), status=422)
        try:
            adapter = REGISTRY.load_text(site_id, source)
        except AdapterRejected as e:
            raise GuestError("; ".join(e.problems), status=422) from e
        target = self.state_dir / "adapters"
        target.mkdir(parents=True, exist_ok=True)
        try:
            (target / f"{site_id}.py").write_text(source, encoding="utf-8")
        except OSError as e:
            # loaded in memory but not on disk: tmpfs, so a reboot loses it and the app re-pushes,
            # which is the designed behaviour - but say which of the two happened here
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
        """Fetch the pages an adapter has to be written from, with no adapter in sight.

        `app/guest_evidence.gather` is the shared definition — the app calls the same function when it
        checks a draft itself, and the mock guest calls it too, so "what the box brings back" is not
        something three implementations can disagree about. What is left here is the box's own
        vocabulary: which fetcher (the proxy, with the allowlist), which pacer, and what a refusal
        means as an HTTP status.
        """
        url = str(payload.get("url") or (payload.get("urls") or [""])[0] or "").strip()
        if not url:
            raise GuestError("evidence request names no url", status=422)
        try:
            with self.fetcher() as fetch:
                out = guest_evidence.gather(
                    fetch,
                    url,
                    limit=int(payload.get("limit") or 0),
                    budget_s=float(payload.get("budget_s") or 0) or None,
                    pacer=self.pacer,
                    sleep=self.sleep,
                    # An unknown tier name is refused by the shared gather, not swallowed: the box
                    # paces a stranger's web server with this string.
                    tier=str(payload.get("tier") or "normal"),
                )
        except guest_evidence.Refused as e:
            raise GuestError(str(e), status=409) from e
        self._log("evidence", f"{url}: {len(out.get('pages') or [])} page(s) for a draft")
        return out

    def check_adapter(self, payload: dict, *, timeout_s: float | None = None) -> dict:
        """Run a drafted adapter over the pages it was drafted from, and report what came out.

        It happens *here* as well as in the app because the app wrote the code, and an app grading its
        own generated code is marking its own homework in a box that then goes and talks to a web
        server on the owner's IP. `guest_evidence.run_check` bounds the answer: generated code is
        allowed to be stupid in a way a hand-written adapter is not, and a `while True` in a chapter
        loop must come back as a finding rather than as a guest that never answers.
        """
        try:
            return guest_evidence.run_check(
                str(payload.get("source") or ""),
                list(payload.get("pages") or []),
                url=str(payload.get("url") or ""),
                site_id=str(payload.get("site_id") or ""),
                timeout_s=float(timeout_s or payload.get("timeout_s") or 0)
                or guest_evidence.DEFAULT_CHECK_TIMEOUT_S,
            )
        except ValueError as e:
            raise GuestError(str(e), status=422) from e

    def _write_proxy_conf(self, applied: list[str], note: str) -> list[str]:
        """Write the proxy's config, then adopt what the file actually says.

        The order is the whole point. A first version set the in-memory list before the
        write and let the `OSError: Read-only file system` propagate: healthz then reported
        the new digest while the proxy still enforced the old one, the worker's sync saw no
        drift and stopped pushing, and every scrape failed with "not on the site allowlist"
        three layers away from the cause. What this reports is what the enforcement point
        holds, so a failed write is a failed request, and the doctor's drift check has a
        chance of agreeing with reality.
        """
        payload = json.dumps(
            {
                "listen": (self.proxy or "http://127.0.0.1:8888").split("://", 1)[-1],
                "dns_via_proxy": True,
                "default": "deny",
                "domains": applied,
                "sha256": self.sha(applied),
                "note": note,
            },
            indent=1,
        )
        try:
            self.proxy_conf.parent.mkdir(parents=True, exist_ok=True)
            # Group-readable is not enough here and the reason is instructive: the file the agent
            # creates belongs to `armarium:armarium`, because a new file's group is the creating
            # process's group, not its directory's. `armarium-proxy` is a different user in a
            # different group, so a 0640 file is unreadable by the very component that enforces
            # it. `/var/lib/armarium` is 0750 group `armarium-proxy`, so *that* is the boundary —
            # the file just has to not be owner-only. See _atomic_write for what this cost.
            _atomic_write(self.proxy_conf, payload, mode=0o644)
            os.chmod(self.proxy_conf, 0o644)
            back = json.loads(self.proxy_conf.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise GuestError(f"cannot write the proxy allowlist at {self.proxy_conf}: {e}") from e
        adopted = [str(d) for d in back.get("domains") or []]
        if adopted != applied:
            raise GuestError(f"proxy allowlist read back as {adopted}, expected {applied}")
        self.allowlist = adopted
        return adopted

    def _log(self, unit: str, message: str) -> None:
        """stdout is journald's; the list is what /guest/healthz shows an operator."""
        self.journal.append({"ts": time.time(), "unit": unit, "message": message})
        self.journal = self.journal[-200:]
        print(f"{unit}: {message}", file=sys.stderr, flush=True)

    # --- fetching ---------------------------------------------------------

    def fetcher(self) -> HttpFetcher:
        """Every request this guest makes goes through here: allowlist first, proxy second,
        and the firewall behind both.

        Deny-by-default. An empty allowlist is not "no restriction": it is "nothing has been pushed
        to this box", which is exactly what a rebuilt or rebooted guest looks like, because
        /var/lib/armarium is tmpfs and the file is seeded empty by the build. The proxy reads that
        absence as deny, so this layer has to read it the same way — two layers that answer the same
        question differently is how one broken layer becomes an open box.
        """
        allow = tuple(self.allowlist)
        if not allow and self.site_base:
            # dev/test only: the mock site is served on a laptop port and has no pushed allowlist
            allow = (scrape_contract.host_of(self.site_base),)
        return HttpFetcher(allowlist=allow, proxy=self.proxy, enforce=True)

    # --- the four endpoints ------------------------------------------------

    def healthz(self) -> dict:
        return {
            "ok": True,
            "agent_version": AGENT_VERSION,
            "adapters": {sid: a.adapter_version for sid, a in REGISTRY.items()},
            # the app compares these against what it believes it installed; a guest holding an older
            # adapter than the app thinks is a scrape that will fail in a way nothing else reports
            "adapter_digests": REGISTRY.digests(),
            "domains": len(self.allowlist),
            # always the digest of what is applied, including the empty list. Reporting ""
            # for "nothing on the list" made "an empty allowlist is applied" indistinguishable
            # from "no allowlist was ever pushed", so the doctor warned forever and the worker
            # re-pushed the same empty list on every pass.
            "allowlist_sha256": self.sha(self.allowlist),
            "proxy": str(self.proxy_conf),
            # what the app last pushed for the model router, and what the firewall says it
            # installed. Both, because they answer different questions: this file is intent,
            # `firewall.egress.router_exception` is the kernel's answer.
            "router": self.router_state(),
            "pacer": self.pacer.to_dict(),
            "firewall": self.firewall_state(),
            # what the translation agents could do *now*: not "is pi installed" but whether this box
            # could answer a dispatched job this minute, which is what the doctor's `vm_agent_router`
            # asks and what a failed run needs answered.
            "agents": {
                "pi": shutil.which(self.pi_bin) or "not installed",
                "key": bool(self.api_key),
                # The digest of the key this box will present, so the doctor can put it beside the app's
                # own without either side ever sending a secret. `key` alone could only say "a string is
                # in the env file", which is not a fact anybody can act on.
                "key_sha256": scrape_contract.key_sha256(self.api_key),
                "config": str(self.config_root),
                "briefs": sorted(p.stem for p in (self.config_root / "roles").glob("*.md"))
                if (self.config_root / "roles").is_dir()
                else [],
                # `router_sha256`, because the doctor compares this against the digest of the
                # provider it is holding. `bool(addrs)` could only ever say "some hole is open", which
                # is exactly the lie it is here to catch: a box with an exception for the *old* router
                # passes that test and every run fails.
                "router": self.router_state(),
                "router_sha256": scrape_contract.router_sha256(
                    str(self.router.get("host") or ""),
                    [str(a) for a in self.router.get("addrs") or []],
                    int(self.router.get("port") or 443),
                )
                if self.router.get("addrs")
                else "",
                "concurrency": self.agent_concurrency,
                "runs": len(self.agent_runs),
                "last": self.agent_runs[-1] if self.agent_runs else None,
            },
            "uptime_s": round(time.time() - self.started, 1),
        }

    def firewall_state(self) -> dict:
        """What the guest's own nftables says about this boot, read from the file the root-run
        `armarium-nft.service` leaves behind.

        The doctor has asked for this since the design was written and the mock VM has always
        answered, so every offline test believed the check worked; the real guest reported
        nothing and `vm_firewall` was a permanent warning on the one machine where the answer
        matters. The agent cannot ask nft itself — an unprivileged user cannot read the
        ruleset, and that is a feature — so the script that installs the rules, which does
        run as root, writes the answer down once per boot. Absent means the confinement never
        installed, and that is reported as `active: false`, not as a missing field.
        """
        try:
            raw = json.loads(Path(self.firewall_state_path).read_text(encoding="utf-8"))
        except OSError, ValueError:
            return {
                "active": False,
                "reason": f"nothing recorded at {self.firewall_state_path}: "
                f"{FIREWALL_UNIT} has not reported this boot",
            }
        return raw if isinstance(raw, dict) else {"active": False, "reason": "unreadable state file"}

    # --- translation agents ------------------------------------------------

    def run_agent(self, payload: dict) -> dict:
        """Answer one dispatched translation job with a real `pi` run, and post the result home.

        Everything that can be decided without spending a model is decided first, in the order an
        operator would ask about it: is this a job at all, does this box have `pi`, does it have a key,
        can the agents reach the router, are the tools allowed. A box that forks first and fails after
        costs money and reports nothing but a 500.

        The run is synchronous. `/guest/translate` answers when the draft is on its way back to the
        app, which is the shape `app/translate_contract.py` and `test/mocks/vm_stub.py` already
        describe: the app's own timeout bounds the run, so nobody has to invent an in-flight job
        registry inside a box that is designed to be disposable.

        The work directory is disposable and holds exactly what the job named; the event stream lives
        *outside* it, because an agent with `read` and `find` that discovers its own log reads it and
        reports on itself instead of translating. `models.json` is rendered per run with the key left
        as the placeholder pi expands: the file sits in a directory the agent can read, and the text it
        is translating came from somebody else's web server.
        """
        job_id = str(payload.get("job_id") or "")
        role = str(payload.get("role") or "")
        self._agent_slots.acquire()
        try:
            # Before this run needs its own room: the tmpfs a failed run left behind is memory, and the
            # OOM killer does not explain itself in the queue. The bound is the run's own timeout times
            # two, so a slow run in flight on another slot is never swept as debris.
            try:
                bound = float(payload.get("timeout_s") or translate_contract.DEFAULT_TIMEOUT_S) or 0.0
            except TypeError, ValueError:
                bound = 0.0
            self._prune_kept_runs(max(bound, 0.0) * 2)
            started = time.time()
            run = self._agent_run(job_id, payload)
        finally:
            self._agent_slots.release()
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
        """The environment `pi` is spawned with: an allowlist, the key, a home inside the disposable run
        directory, and a `PYTHONPATH` pointing at the tree this image installed.

        Never `**os.environ`: see `PI_ENV_NAMES`. Anything this box was started with would otherwise be
        readable by a process whose prompt is somebody else's web page.

        The install root is `env.GUEST_REPO`, not a string here: the same path is written into
        `guest.env`, into the units and into this process's `sys.path` by the build, and a second copy
        in Python is how a rebuilt image keeps running an agent against a tree that is no longer there.
        """
        spawn = {k: v for k, v in os.environ.items() if k in PI_ENV_NAMES}
        for name, value in (self.pi_env_extra or {}).items():
            spawn[str(name)] = str(value)
        spawn.update({KEY_ENV: self.api_key, "HOME": str(work), "PYTHONPATH": env.GUEST_REPO})
        return spawn

    def _prune_kept_runs(self, protect_s: float) -> int:
        """Sweep the evidence of old failed runs; see `KEEP_FAILED_RUNS`. Returns what it deleted.

        Three directories, newest first, each allowed to keep `KEEP_FAILED_RUNS` of its own; anything
        written inside `protect_s` is left alone whatever its age, because a run in flight is not debris
        and with `ARMARIUM_GUEST_CONCURRENCY` above 1 there can be one. A directory that cannot be
        removed is not worth failing a run over, so it is counted and left.
        """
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
                entries = [
                    p
                    for p in d.iterdir()
                    if p.is_dir() and (d != self.state_dir or p.name.startswith("events."))
                ]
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
        # The allowlist is the contract's, not a file's. `agent-config/roles.json` lists the same
        # tools and the contract gate fails the build if the two drift, but a refusal that reads a
        # config file first refuses for the wrong reason when the file is missing — and "no such tool"
        # is answered by this line, on a box with nothing installed but the code.
        forbidden = sorted(set(tools) - translate_contract.PI_TOOLS)
        if forbidden:
            raise GuestError(f"role asks for {', '.join(forbidden)}", status=422)
        files = {str(k): str(v) for k, v in (payload.get("files") or {}).items()}
        # Not "is there a chapter": an adapter drafting job has no chapter and must not be refused for
        # lacking one, but it is worthless without pages. Per role, so both refusals stay true.
        if not translate_contract.has_required_input(role, files):
            raise GuestError(
                f"job for {role} has no {translate_contract.required_input(role)}: refusing to run",
                status=422,
            )
        if not shutil.which(self.pi_bin):
            raise GuestError(f"pi is not installed in this box (no {self.pi_bin!r} on PATH)", status=503)
        if not self.api_key:
            raise GuestError(f"no {KEY_ENV} in the guest environment: the agents have no key", status=503)
        if not (self.router or {}).get("addrs"):
            raise GuestError(
                "no router exception installed: the agents cannot reach the model",
                status=409,
            )
        brief = self.config_root / f"roles/{role}.md"
        if not brief.is_file():
            raise GuestError(f"this image has no brief for {role} at {brief}", status=422)
        provider = payload.get("provider") or {}
        base = str(provider.get("base_url") or "").strip()
        model = str(
            provider.get("roles", {}).get(role, {}).get("model") or provider.get("model") or ""
        ).strip()
        if not base.startswith("http") or not model:
            raise GuestError(
                f"job names base {base!r} and model {model!r}: the agents would be pointed at nothing",
                status=422,
            )
        submit_to = str(payload.get("submit_to") or self.submit_url or "").rstrip("/")
        if not submit_to:
            raise GuestError("no submit address: the result would have nowhere to go", status=422)
        template = self.config_root / "models.json.in"
        if not template.is_file():
            raise GuestError(f"this image has no {template}", status=422)

        work = Path(tempfile.mkdtemp(prefix=f"{job_id[:12]}.", dir=self.jobs_dir))
        agent_dir = self.agent_root / job_id[:12]
        # Whether to leave the two directories behind. A run that answered gets its tmpfs back; a run
        # that died keeps its work directory, its models.json and its event stream, because "pi exited
        # 1" is not a diagnosis and the box will be rebooted before anyone asks about it.
        keep = False
        # Outside the work directory on purpose; see `run_agent`. Named per attempt in a directory per
        # job, because the same job id runs twice when the first attempt timed out (the second run's
        # evidence must not overwrite the first one's) and because a name the agent can guess is a name
        # the agent can `read`.
        events_dir = self.state_dir / f"events.{job_id[:12]}.{int(time.time())}"
        events_dir.mkdir(parents=True, exist_ok=True)
        events_path = events_dir / "pi.jsonl"
        agent_dir.mkdir(parents=True, exist_ok=True)
        try:
            for rel, text in files.items():
                target = _inside(work, rel)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8")
            # The model's numbers, per role, from the settings the job carried: a role whose model has a
            # 128 k window must not be asked to answer inside pi's 16 k default, because the first thing
            # that consumes it is the model's own reasoning.
            role_provider = dict((provider.get("roles") or {}).get(role) or {})

            def _room(key: str, setting: str, default: int) -> int:
                """How much room this run may ask for: the role's setting, the provider's, this box's env,
                then a floor. The order matters — the operator's number in the UI outranks everything, and
                the floor exists because pi's own default (16 384 output tokens, shared with reasoning) is
                small enough to end a run inside its own thinking.
                """
                for source in (role_provider, provider):
                    try:
                        value = int(source.get(key) or 0)
                    except TypeError, ValueError:
                        value = 0
                    if value > 0:
                        return value
                try:
                    return int(os.environ.get(setting) or 0) or default
                except TypeError, ValueError:
                    return default

            context = _room("context_window", CONTEXT_ENV, PI_DEFAULT_CONTEXT)
            # The model's own room, not a limit invented here: an explicit `max_output_tokens` from the
            # operator wins, otherwise the answer may have everything the window has left.
            max_tokens = _room("max_output_tokens", MAX_TOKENS_ENV, max(context - PI_OUTPUT_MARGIN, 1))
            rendered = (
                template.read_text(encoding="utf-8")
                .replace(BASE_PLACEHOLDER, base)
                .replace(MODEL_PLACEHOLDER, model)
                .replace(CONTEXT_PLACEHOLDER, str(context))
                .replace(MAX_TOKENS_PLACEHOLDER, str(max_tokens))
            )
            try:
                declared = json.loads(rendered)["providers"]["armarium"]["models"][0]
            except (ValueError, KeyError, TypeError) as e:  # a template that will not parse must not reach pi
                raise GuestError(f"{template} renders to something pi cannot read: {e}", status=500) from e
            if not int(declared.get("maxTokens") or 0):
                # pi would quietly use 16 384 again, and the run would end the way the last two did.
                raise GuestError(f"{template} declares no maxTokens", status=500)
            if KEY_PLACEHOLDER not in rendered:
                # Refuse the run rather than start it: a models.json whose placeholder was expanded at
                # build time is a file with a secret in it, in a directory the agent reads.
                raise GuestError(
                    f"{template} has no {KEY_PLACEHOLDER}: refusing to run a model file that may hold a key",
                    status=500,
                )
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
                proc = subprocess.run(
                    cmd,
                    cwd=str(work),
                    env=pi_env,
                    stdout=events,
                    stderr=subprocess.PIPE,
                    timeout=timeout_s if timeout_s > 0 else None,
                    check=False,
                )
            produced = {}
            for want in payload.get("expects") or translate_contract.ROLE_OUTPUTS.get(role, []):
                if want.endswith("/"):
                    produced.update(_tree_out(work, want))
                    continue
                path = work / want
                if path.is_file():
                    produced[want] = path.read_text(encoding="utf-8", errors="replace")
            stderr = (proc.stderr or b"").decode("utf-8", "replace").strip()
            events_log = _read_events(events_path)
            if proc.returncode != 0 and not produced:
                keep = True
                reason = f"pi exited {proc.returncode}: {stderr[-300:] or 'no stderr'}"
                self._log("armarium-agent", f"{role} run {job_id[:12]} kept {work} after failure")
                return {
                    "state": "failed",
                    "reason": reason,
                    "kept": str(work),
                    "events": str(events_dir / "pi.jsonl"),
                    "ok": False,
                }
            # A router that refuses the request does not fail this process, and nothing above would notice:
            # pi files the 400 in its own stream and exits 0 with zero tokens spent, so the run looks like a
            # model that wrote nothing. Read the sentence out of the stream, keep the evidence, and send the
            # sentence home (see `translate_contract.model_error`, which is where the measurement is).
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
                # The run directory is kept, so say where: the operator reading a red chapter line should
                # be able to open the stream this sentence came from.
                result["kept"] = str(work)
            try:
                r = httpx.post(
                    submit_to,
                    json=result,
                    timeout=60.0,
                    headers={"Authorization": f"Bearer {self.token}"},
                )
            except httpx.HTTPError as e:
                # The run happened; the app just has not been told. Say so with `ok: False`: a box
                # that reported success here would hide a whole chapter's work behind a network error.
                return {
                    "state": "unsubmitted",
                    "reason": f"submit failed: {type(e).__name__}: {e}",
                    "files": sorted(produced),
                    "ok": False,
                }
            body = r.json() if r.content else {}
            # The app answers a refused draft with 422; a 200 that says `ok: false` would be a
            # different bug, and the box should not report "done" for either of them.
            accepted = r.status_code < 400 and body.get("ok") is not False
            return {
                "state": "done" if accepted else "refused",
                "status": r.status_code,
                "response": body,
                "files": sorted(produced),
                "usage": translate_contract.usage(events_log),
                # The app's own sentence, verbatim, and nothing else. The box has no idea whether the
                # draft was any good; `app/agent_result.py` decided that, in the body of this answer,
                # and a reason invented here would be a guess sitting next to a fact.
                "reason": str(body.get("error") or body.get("reason") or ""),
                "ok": accepted,
            }
        finally:
            # The event stream travels with the answer, so it is not needed once the run is over —
            # unless the run failed, when it is the only account of what happened.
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
        self.probes.append(url)
        adapter = _adapter_for(url, adapter_id)
        with self.fetcher() as fetch:
            return scrape_contract.probe_summary(adapter.probe(fetch, url), adapter)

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
            with self.fetcher() as fetch:
                body = scrape_contract.run_scrape(adapter, fetch, payload, pacer=self.pacer, sleep=self.sleep)
        except Blocked as e:
            # The site refusing us is an answer: the app parks the job and marks the novel
            # blocked, which is the opposite of a crash. `status is None` is the other half of
            # `Blocked` and it is not a refusal — it is a timeout or a connection that went nowhere.
            # Both end the visit and both park, but they are different sentences for whoever reads the
            # queue at 3am: "403" means we are being turned away and needs a new route in, "timed out"
            # means the site was slow and a requeue an hour later is the whole answer.
            said = "the site did not answer" if e.status is None else "the site refused us"
            raise GuestError(f"{said}: {e}", status=409) from e
        except FetchError as e:
            raise GuestError(f"fetch failed: {e}", status=502) from e
        self.pacer.save(self.pacing_path)
        try:
            r = httpx.post(
                f"{submit_to}/machine/scrape",
                json=body,
                timeout=600.0,
                headers={"Authorization": f"Bearer {self.token}"},
            )
        except httpx.HTTPError as e:
            raise GuestError(f"submit failed: {type(e).__name__}: {e}", status=502) from e
        self._log(
            "armarium-agent",
            f"submitted novel {payload.get('novel_id')}: {len(body['chapters'])} "
            f"chapter(s) -> {r.status_code}",
        )
        return {
            "submitted": r.status_code < 400,
            "status": r.status_code,
            "chapters": len(body["chapters"]),
            "response": r.json() if r.content else {},
        }


def _inside(root: Path, rel: str) -> Path:
    """A job file's path, resolved *inside* the run directory or refused.

    The app assembles these names, so this is not defending against the app; it is defending against a
    job that arrived from somewhere with the token and a `files` key of `../../etc/passwd`. One rule,
    no symlinks, no parent escapes.
    """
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
    """pi's event stream, parsed. A line that is not JSON is dropped and not fatal: the run
    happened, and the completed assistant messages are still the account of what it cost."""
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


def _usage(events: list[dict]) -> dict:
    """What the run cost. One owner: the app computes the same numbers from the same events on the
    way in (`translate_contract.usage`), so the box's log and the chapter's log cannot disagree."""
    return translate_contract.usage(events)


def _adapter_for(url: str, adapter_id: str | None = None):
    """Pick the adapter. The app names the site (the novel row carries its site_id); host
    matching is the fallback for a hand-run probe.

    `matches` is host routing, not the safety check — the allowlist and the firewall are
    the safety checks — so a named adapter is used as named. That is also what lets the
    same code run against the mock site on a laptop, which serves the pilot paths from
    127.0.0.1.
    """
    named = REGISTRY.get(str(adapter_id or ""))
    if named is not None:
        return named
    for adapter in REGISTRY.values():
        if adapter.matches(url):
            return adapter
    raise GuestError(
        f'no adapter matches {url!r} (name one with "adapter": '
        f"{', '.join(sorted(REGISTRY)) or 'none installed'})",
        status=422,
    )


GUEST_MARKER = Path("/etc/armarium/guest.env")


def _reload_proxy() -> bool:
    """Ask the image's systemd to reload the proxy after an allowlist rewrite.

    Gated on the marker file only build.sh writes, so a laptop test never calls systemctl:
    a call for a unit that does not exist sits on dbus/polkit for 25 seconds and then
    fails, which is a terrible way to discover you are not in a guest. Off the image, the
    proxy re-reads its config file per connection, so writing the file is the reload.
    """
    if not GUEST_MARKER.exists() or not shutil.which("systemctl"):
        return True
    try:
        r = subprocess.run(
            ["systemctl", "try-reload-or-restart", "armarium-proxy.service"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        return False
    return r.returncode == 0


class _Handler(BaseHTTPRequestHandler):
    server_version = f"armarium-guest/{AGENT_VERSION}"
    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:
        del args  # no access log on stdout: journald gets the agent's own lines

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

    def do_GET(self) -> None:  # http.server's own name
        if not self._authed():
            self._send(401, {"error": "unauthorized"})
            return
        if self.path == "/guest/healthz":
            self._send(200, self.guest.healthz())
            return
        self._send(404, {"error": "no such route"})

    def do_POST(self) -> None:  # http.server's own name
        if not self._authed():
            self._send(401, {"error": "unauthorized"})
            return
        try:
            body = self._body()
            if self.path == "/guest/allowlist":
                self._send(
                    200,
                    self.guest.apply_allowlist(list(body.get("domains") or []), str(body.get("note") or "")),
                )
            elif self.path == "/guest/router":
                self._send(
                    200,
                    self.guest.apply_router(
                        str(body.get("host") or ""),
                        list(body.get("addrs") or []),
                        # `or 443` would silently turn an explicit 0 into 443; a body that
                        # names a port means that port, and a nonsense one is refused
                        body.get("port", 443),
                        str(body.get("note") or ""),
                    ),
                )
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
                # 202, and only after the draft is on its way back: a job that is a model run is not
                # "accepted, maybe later" — the app's own timeout is what bounds it, and a 200 here
                # would claim a finished translation before the app has been told about it.
                self._send(202, self.guest.run_agent(body))
            else:
                self._send(404, {"error": "no such route"})
        except GuestError as e:
            self._send(e.status, {"error": e.reason})
        except (Blocked, FetchError) as e:  # a site refusing us is never a 500
            self._send(409, {"error": str(e)})


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    #: a client that hangs up mid-response is normal on a network, and the stock handler
    #: prints a traceback for it into the journal every time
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
    allow: list[str] = []
    seed = (os.environ.get("ARMARIUM_GUEST_ALLOWLIST") or "").strip()
    if seed:
        allow = [d.strip().lower() for d in seed.split(",") if d.strip()]
    router_file = (os.environ.get("ARMARIUM_ROUTER_EXCEPTION") or "").strip()
    config = (os.environ.get("ARMARIUM_GUEST_AGENT_CONFIG") or "").strip()
    try:
        concurrency = int(os.environ.get("ARMARIUM_GUEST_CONCURRENCY") or 1)
    except ValueError as e:
        # Not a default: a value the operator wrote and the code cannot read is a mistake to report.
        raise SystemExit("ARMARIUM_GUEST_CONCURRENCY is not a number") from e
    return Guest(
        token=(os.environ.get("ARMARIUM_SUBMIT_TOKEN") or "").strip(),
        router_conf=Path(router_file) if router_file else None,
        submit_url=(os.environ.get("ARMARIUM_SUBMIT_URL") or "").strip(),
        proxy=proxy,
        state_dir=Path(state),
        allowlist=allow,
        pi_bin=(os.environ.get("ARMARIUM_GUEST_PI_BIN") or "pi").strip() or "pi",
        config_root=Path(config) if config else Path(GUEST_AGENT_CONFIG),
        api_key=(os.environ.get("ARMARIUM_LLM_API_KEY") or "").strip(),
        agent_concurrency=max(1, concurrency),
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Armarium scraper VM agent")
    ap.add_argument("--bind", default=os.environ.get("ARMARIUM_GUEST_BIND", "0.0.0.0"))
    ap.add_argument(
        "--port",
        type=int,
        default=int(
            os.environ.get("ARMARIUM_GUEST_PORT") or os.environ.get("ARMARIUM_PORT") or DEFAULT_UI_PORT
        ),
    )
    ap.add_argument("--token", default=None)
    ap.add_argument("--submit-url", default=None)
    ap.add_argument("--proxy", default=None)
    ap.add_argument("--state-dir", default=None)
    ap.add_argument("--allowlist", default="", help="comma-separated seed domains")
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
        guest.pacing_path = guest.state_dir / "pacing.json"
        guest.pacer = Pacer.load(guest.pacing_path)
    if args.allowlist:
        guest.allowlist = [d.strip().lower() for d in args.allowlist.split(",") if d.strip()]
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
