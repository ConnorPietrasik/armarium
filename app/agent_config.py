"""`agent-config/roles.json`: the tools one translation role is started with."""

from __future__ import annotations

import json
from pathlib import Path

from app import env

ROOT = Path(__file__).resolve().parent.parent
ROLES_FILE = "agent-config/roles.json"
GUEST_ROOT = env.GUEST_AGENT_CONFIG


class RoleConfig(Exception):
    """The role config is missing or unreadable."""


def _load(root: Path | str | None = None) -> dict:
    base = Path(root) if root else ROOT
    try:
        return json.loads((base / ROLES_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise RoleConfig(f"{ROLES_FILE} is unreadable: {e}") from e


def tools(role: str, root: Path | str | None = None) -> list[str]:
    listed = ((_load(root).get("roles") or {}).get(role) or {}).get("tools") or ()
    if not listed:
        raise RoleConfig(f"agent-config names no tools for role {role!r}")
    return [str(t) for t in listed]
