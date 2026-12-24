"""Configuration from the environment (never from code defaults for addresses)."""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

LINE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")

DEFAULT_UI_PORT = 8790
DEFAULT_SUBMIT_PORT = 8791
DEFAULT_GUEST_PORT = 8790

GUEST_REPO = "/opt/armarium"
GUEST_AGENT_CONFIG = GUEST_REPO + "/agent-config"
# The hosts this box refuses, read by armarium-proxy.
GUEST_BLOCKLIST = GUEST_REPO + "/blocklist.json"
BLOCKLIST_ENV = "ARMARIUM_BLOCKLIST"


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
    """Load .env into os.environ without overriding what is already set."""
    p = Path(path)
    try:
        values = parse_env_file(p)
    except PermissionError as exc:
        print(  # noqa: T201
            f"warning: {p} exists but this process may not read it ({exc.strerror}), so it was skipped. "
            "Fine if the configuration came from the environment; if a setting is missing after this "
            "line, make the file readable by this user or move it out of the checkout.",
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
    submit_host: str = ""
    db_path: str = ""
    store_root: str = ""
    edge_key: str = ""
    submit_token: str = ""
    vm_ip: str = ""
    vm_port: int = DEFAULT_GUEST_PORT
    edge_subnet: str = "172.17.0.0/16"
    ops_subnet: str = ""
    store_prefix: str = "/models"
    panel_env: str = "/opt/panel/.env"
    repo_env: str = "/opt/armarium-repo/.env"
    repo_dir: str = ""
    traefik_dynamic: str = "/opt/panel/traefik/dynamic"
    library_root: str = ""
    adapter_dir: str = ""
    min_free_gb: int = 20
    # How many scrape loops run. Agent loops are derived from the `agent_concurrency`
    # setting (one loop per run the box may hold), read at worker start.
    scrape_loops: int = 2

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
            vm_port=num("ARMARIUM_GUEST_PORT", DEFAULT_GUEST_PORT),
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
            scrape_loops=max(1, num("ARMARIUM_SCRAPE_LOOPS", 2)),
        )

    def loop_counts(self, db=None) -> dict[str, int]:
        """Loops per purpose, as `--role worker` would run them: scrape from the environment,
        agent from the box's `agent_concurrency` (the default when no database says otherwise)."""
        from app import jobs

        return {"scrape": self.scrape_loops, "agent": jobs.agent_loop_count(db) if db is not None else jobs.DEFAULT_AGENT_CONCURRENCY}

    def missing_for_run(self) -> list[str]:
        out = []
        if not self.db_path:
            out.append("ARMARIUM_DB")
        if not self.store_root:
            out.append("ARMARIUM_STORE")
        return out

    WILDCARD_BINDS = ("0.0.0.0", "::", "*")

    def submit_url(self) -> tuple[str, str]:
        """The URL the guest is told to post finished work to, and the reason it cannot be built."""
        host = (self.submit_host or self.bind or "").strip()
        if not host:
            return "", "no address to submit to: set ARMARIUM_BIND or ARMARIUM_SUBMIT_HOST"
        if host in self.WILDCARD_BINDS:
            return "", (
                f"the submit address would be {host}, which inside the guest is the guest itself: name "
                "the address the guest can reach in ARMARIUM_SUBMIT_HOST (the libvirt bridge gateway, "
                "or whatever address the host's guest-egress rule allows from 192.168.122.0/24)"
            )
        if host.count(":") > 1 and not host.startswith("["):
            host = f"[{host}]"
        return f"http://{host}:{self.submit_port}", ""
