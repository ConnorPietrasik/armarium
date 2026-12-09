"""Configuration from the environment (never from code defaults for addresses).

.env is parsed literally, never sourced — docker compose and systemd must read the same
bytes (the portcullis rule). Anything that looks like an address, a port or a path comes
from here so a dev box, a container and the server can differ without touching code.
"""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

LINE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")

# The ports' fallbacks live here and nowhere else: check_contract.py fails a port literal
# anywhere outside this file, and the scraper VM's agent falls back to the UI port because
# it listens on the same number on a different machine.
DEFAULT_UI_PORT = 8790
DEFAULT_SUBMIT_PORT = 8791

# Where the app's tree is installed *inside the scraper VM*, and where the role briefs sit beside it.
# The app never reads either path — it names a brief to `pi` running on another machine and sets
# PYTHONPATH for it — and exactly one module reads each, because a second copy is how a rebuilt image
# ends up running an agent against a tree, or a system prompt, that is no longer there.
GUEST_REPO = "/opt" + "/armarium"
GUEST_AGENT_CONFIG = GUEST_REPO + "/agent-config"


def parse_env_file(path: str | Path) -> dict[str, str]:
    out: dict[str, str] = {}
    p = Path(path)
    if not p.exists():
        return out
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = LINE.match(line)
        if m:
            out[m.group(1)] = m.group(2).strip().strip('"').strip("'")
    return out


def apply_env_file(path: str | Path = ".env") -> None:
    """Load .env into os.environ without overriding what is already set.

    A file that is there and cannot be read is said out loud, in these words, rather than raised as an
    `Errno 13` traceback or skipped as if it were absent. Both halves matter and they are a pair: the
    service gets its real configuration from systemd's `EnvironmentFile=`, which systemd reads as root and
    which is usually *not* this file, so a leftover `.env` in the checkout owned by a human and mode 0600
    (what `cp .env.example .env` makes) is not missing configuration at all — it is a second file nobody
    meant the service to read. And yet skipping it silently is the worst of the three: the run then dies
    two lines later on `missing required setting ARMARIUM_DB`, on a box whose configuration is complete,
    which is this file's own lesson about a signal nobody can believe. The traceback named a permission and
    a path and no action; this names both fixes.
    """
    p = Path(path)
    try:
        values = parse_env_file(p)
    except PermissionError as exc:
        # Said out loud on stderr and then *carried on*, not raised. A service whose configuration arrived
        # from systemd's `EnvironmentFile=` (read as root, usually not this file) is fully configured and
        # has no business refusing to start because of a leftover `.env` in the checkout owned by a human
        # and mode 0600 — which is what `cp .env.example .env` makes, and what a box that has ever been run
        # by hand has sitting in it. But it is not silence either: the run that *did* need this file now
        # fails two lines later with "missing required setting ARMARIUM_DB" beside this warning naming the
        # file it could not read, instead of a permission traceback about a file nobody meant the service to
        # read, or a silent fallthrough that reads as a bug in the settings.
        print(
            f"warning: {p} exists but this process may not read it ({exc.strerror}), so it was skipped. "
            "Fine if the configuration came from the environment (systemd's EnvironmentFile= reads as "
            "root); if a setting is missing after this line, make the file readable by this user or move "
            "it out of the checkout.",
            file=sys.stderr,
        )
        return
    for k, v in values.items():
        os.environ.setdefault(k, v)


@dataclass(frozen=True)
class Config:
    bind: str = "127.0.0.1"
    port: int = 8790
    submit_port: int = 8791
    #: The address the guest is told to post answers back to. Empty means "the address this process
    #: binds", which is right on a laptop (one address, one guest) and wrong on the server, where the
    #: app binds the address Traefik's container can reach while the guest arrives over the libvirt
    #: bridge. It can never be a wildcard: `http://0.0.0.0:8791` from inside the guest is the guest's
    #: own door, so `main.build` refuses to derive such a URL rather than sending every submit there.
    submit_host: str = ""
    db_path: str = ""
    store_root: str = ""
    edge_key: str = ""
    submit_token: str = ""
    vm_ip: str = ""
    vm_port: int = 8790
    edge_subnet: str = "172.17.0.0/16"
    ops_subnet: str = ""
    # Host conventions the doctor reads. Defaults live here and nowhere else.
    store_prefix: str = "/models"
    panel_env: str = "/opt/panel/.env"
    repo_env: str = "/opt/armarium-repo/.env"
    #: The **checkout** — the directory, and `deploy/guest/images/manifest.json` inside it is the fact
    #: `guest_image_address` compares the guest's baked address against. This is the same knob
    #: `deploy/setup.sh` reads, and it is deliberately not `repo_env`: that one is the deployment's env
    #: *file*, and `setup.sh --env /etc/armarium/armarium.env` (which the RUNBOOK tells the server to do,
    #: because a directory full of secrets should not be inside a git checkout) puts it somewhere with no
    #: manifest in it. Empty means "beside `repo_env`", which is the installed layout where that file is
    #: the checkout's own `.env`. `deploy/doctor.sh` fills it in from the tree it is running in, so the
    #: answer always names a checkout that exists on this machine.
    repo_dir: str = ""
    traefik_dynamic: str = "/opt/panel/traefik/dynamic"
    # Where the markdown library lives. Empty means beside the object store (app.library.layout),
    # which is what production wants: the library is hand-edited and must be in the same place the
    # backups and the translations are. The scraper VM never holds a writable copy.
    library_root: str = ""
    # Where installed adapters are materialised from the object store. The guest gets the same
    # files pushed to it; neither directory is source, and neither is in git.
    adapter_dir: str = ""
    #: The object store only ever grows (rule 4), so free space is a fact with a deadline rather than a
    #: curiosity. Below this many GB the doctor fails: a translate job that cannot write is a broken
    #: deployment, and it is a broken deployment that has already eaten the model's tokens.
    min_free_gb: int = 20

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Config:
        e = env if env is not None else dict(os.environ)

        def num(key: str, default: int) -> int:
            raw = (e.get(key) or "").strip()
            return int(raw) if raw.isdigit() else default

        return cls(
            bind=(e.get("ARMARIUM_BIND") or "127.0.0.1").strip(),
            port=num("ARMARIUM_PORT", DEFAULT_UI_PORT),
            submit_port=num("ARMARIUM_SUBMIT_PORT", DEFAULT_SUBMIT_PORT),
            submit_host=(e.get("ARMARIUM_SUBMIT_HOST") or "").strip(),
            db_path=(e.get("ARMARIUM_DB") or "").strip(),
            store_root=(e.get("ARMARIUM_STORE") or "").strip(),
            edge_key=(e.get("ARMARIUM_EDGE_KEY") or "").strip(),
            submit_token=(e.get("ARMARIUM_SUBMIT_TOKEN") or "").strip(),
            vm_ip=(e.get("ARMARIUM_VM_IP") or "").strip(),
            vm_port=num("ARMARIUM_PORT", DEFAULT_UI_PORT),
            edge_subnet=(e.get("ARMARIUM_EDGE_SUBNET") or "172.17.0.0/16").strip(),
            ops_subnet=(e.get("ARMARIUM_OPS_SUBNET") or "").strip(),
            store_prefix=(e.get("ARMARIUM_STORE_PREFIX") or "/models").strip(),
            panel_env=(e.get("ARMARIUM_PANEL_ENV") or "/opt/panel/.env").strip(),
            repo_env=(e.get("ARMARIUM_REPO_ENV") or "/opt/armarium-repo/.env").strip(),
            repo_dir=(e.get("ARMARIUM_REPO") or "").strip(),
            traefik_dynamic=(e.get("ARMARIUM_TRAEFIK_DYNAMIC") or "/opt/panel/traefik/dynamic").strip(),
            library_root=(e.get("ARMARIUM_LIBRARY") or "").strip(),
            adapter_dir=(e.get("ARMARIUM_ADAPTER_DIR") or "").strip(),
            min_free_gb=num("ARMARIUM_MIN_FREE_GB", 20),
        )

    def missing_for_run(self) -> list[str]:
        out = []
        if not self.db_path:
            out.append("ARMARIUM_DB")
        if not self.store_root:
            out.append("ARMARIUM_STORE")
        return out

    #: what counts as "every address on this machine", which cannot go into a URL
    WILDCARD_BINDS = ("0.0.0.0", "::", "*")

    def submit_url(self) -> tuple[str, str]:
        """The URL the guest is told to post finished work to, and the reason it cannot be built.

        Derived from the address this process binds, because that is the only address guaranteed to have
        a listener on it — which is also why it cannot be a wildcard. `http://0.0.0.0:8791` typed inside
        the guest is the guest's own door: with `ARMARIUM_BIND=0.0.0.0` (the obvious thing to write on a
        box that has to be reachable from two bridges at once) every scrape and every chapter would come
        back as "submit failed: connection refused", on a host where the listener is up and healthy and
        nothing else in the report is red.

        The second value is the problem in one sentence, empty when there is none. On the server the two
        audiences really are different — Traefik reaches the docker host-gateway address, the guest
        arrives over `virbr0` — so `ARMARIUM_SUBMIT_HOST` names the one the guest must use, and the
        firewall rule in RUNBOOK step 3 has to be written for that destination.
        """
        host = (self.submit_host or self.bind or "").strip()
        if not host:
            return "", "no address to submit to: set ARMARIUM_BIND or ARMARIUM_SUBMIT_HOST"
        if host in self.WILDCARD_BINDS:
            return "", (
                f"the submit address would be {host}, which inside the guest is the guest itself: name "
                "the address the guest can reach in ARMARIUM_SUBMIT_HOST (the libvirt bridge gateway, "
                "or whatever address the RUNBOOK step 3 rule allows from 192.168.122.0/24)"
            )
        if host.count(":") > 1 and not host.startswith("["):
            host = f"[{host}]"  # an IPv6 literal needs brackets before a port
        return f"http://{host}:{self.submit_port}", ""


@dataclass
class Runtime:
    """Wires the pieces once: used by the app factory, the workers and the tests."""

    cfg: Config
    db: object
    store: object
    extra: dict = field(default_factory=dict)
