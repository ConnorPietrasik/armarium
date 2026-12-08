"""Configuration from the environment (never from code defaults for addresses).

.env is parsed literally, never sourced — docker compose and systemd must read the same
bytes (the portcullis rule). Anything that looks like an address, a port or a path comes
from here so a dev box, a container and the server can differ without touching code.
"""

from __future__ import annotations

import os
import re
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
    """Load .env into os.environ without overriding what is already set."""
    for k, v in parse_env_file(path).items():
        os.environ.setdefault(k, v)


@dataclass(frozen=True)
class Config:
    bind: str = "127.0.0.1"
    port: int = 8790
    submit_port: int = 8791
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
    traefik_dynamic: str = "/opt/panel/traefik/dynamic"
    # Where the markdown library lives. Empty means beside the object store (app.library.layout),
    # which is what production wants: the library is hand-edited and must be in the same place the
    # backups and the translations are. The scraper VM never holds a writable copy.
    library_root: str = ""
    # Where installed adapters are materialised from the object store. The guest gets the same
    # files pushed to it; neither directory is source, and neither is in git.
    adapter_dir: str = ""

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
            traefik_dynamic=(e.get("ARMARIUM_TRAEFIK_DYNAMIC") or "/opt/panel/traefik/dynamic").strip(),
            library_root=(e.get("ARMARIUM_LIBRARY") or "").strip(),
            adapter_dir=(e.get("ARMARIUM_ADAPTER_DIR") or "").strip(),
        )

    def missing_for_run(self) -> list[str]:
        out = []
        if not self.db_path:
            out.append("ARMARIUM_DB")
        if not self.store_root:
            out.append("ARMARIUM_STORE")
        return out


@dataclass
class Runtime:
    """Wires the pieces once: used by the app factory, the workers and the tests."""

    cfg: Config
    db: object
    store: object
    extra: dict = field(default_factory=dict)
