"""`agent-config/roles.json`, read the same way by the worker, the gate and the doctor."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path

from app import env

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = "agent-config"
ROLES_FILE = f"{CONFIG_DIR}/roles.json"
GUEST_ROOT = env.GUEST_AGENT_CONFIG


class RoleConfig(Exception):
    """The role config is missing or unreadable."""


@dataclass(frozen=True)
class Role:
    name: str
    brief: str
    tools: tuple[str, ...]
    writes: tuple[str, ...]
    model_role: str = ""
    sees: tuple[str, ...] = ()
    extra: dict = field(default_factory=dict)

    def flags(self, *, guest_root: str = GUEST_ROOT) -> list[str]:
        """pi's flags for this role, exactly as `roles.json` describes them."""
        flags = [f for f in self.extra.get("flags") or DEFAULT_FLAGS if f != "--system-prompt"]
        return [*flags, "--system-prompt", f"{guest_root}/{self.brief}", "--tools", ",".join(self.tools)]


DEFAULT_FLAGS = ("--no-session", "--no-extensions", "--no-skills", "--no-context-files")


def load(root: Path | str | None = None) -> dict:
    base = Path(root) if root else ROOT
    path = base / ROLES_FILE
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise RoleConfig(f"{ROLES_FILE} is unreadable: {e}") from e


def roles(root: Path | str | None = None) -> dict[str, Role]:
    data = load(root)
    out: dict[str, Role] = {}
    for name, role in (data.get("roles") or {}).items():
        out[str(name)] = Role(
            name=str(name),
            brief=str(role.get("brief") or ""),
            tools=tuple(str(t) for t in role.get("tools") or ()),
            writes=tuple(str(w) for w in role.get("writes") or ()),
            model_role=str(role.get("model_role") or name),
            sees=tuple(str(s) for s in role.get("sees") or ()),
            extra={
                "flags": data.get("flags") or list(DEFAULT_FLAGS),
                "once_per_chapter": bool(role.get("once_per_chapter")),
            },
        )
    return out


def tools(role: str, root: Path | str | None = None) -> list[str]:
    try:
        return list(roles(root)[role].tools)
    except KeyError:
        raise RoleConfig(f"agent-config has no role {role!r}") from None


def never_allow(root: Path | str | None = None) -> set[str]:
    return {str(t) for t in load(root).get("never_allow") or []}


def digest(root: Path | str | None = None) -> str:
    base = Path(root) if root else ROOT
    return hashlib.sha256((base / ROLES_FILE).read_bytes()).hexdigest()
