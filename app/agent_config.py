"""`agent-config/roles.json`, read the same way by the worker, the gate and the doctor.

Three things need this file and none of them should re-derive it: the worker needs a role's tools
before it dispatches, `test/check_contract.py` needs it to refuse a role that could run a shell, and
the doctor needs it to answer "is the box you are about to trust built with the config you have?"
A fourth reader is the guest image build, which copies the file verbatim — so the digests computed
here are the ones the doctor compares against the box.

The one real risk in a file like this is that it stops matching the code that reads it. `writes` is
already compared against `translate_contract.ROLE_OUTPUTS` by the gate, and the tool names against
what `translate_contract.PI_TOOLS` says pi declares; the rest of what this module exposes is
deliberately plain data, because a role config that needs a loader with opinions is a second place
where a role is defined.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path

from app import env

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = "agent-config"
ROLES_FILE = f"{CONFIG_DIR}/roles.json"
# The image installs the config here, and `dispatch_payload` names the brief under it. Owned by
# `env.GUEST_AGENT_CONFIG` with this module as the single reader: the app sends a *path inside the
# guest*, and a second copy of that string in another file is how an agent gets started with a system
# prompt that does not exist there.
GUEST_ROOT = env.GUEST_AGENT_CONFIG


class RoleConfig(Exception):
    """The role config is missing or unreadable. `tools()` cannot guess: a role with invented tools
    would be dispatched and then fail inside the guest, where the error is nobody's."""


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
        """pi's flags for this role, exactly as `roles.json` describes them.

        `--system-prompt` expands to the brief rather than being passed as a bare flag: without it
        the agent's system prompt is pi's own "you are a coding assistant" plus a tool list, and the
        role's instructions arrive as a user message — which is how a translator ends up explaining
        that it is not able to translate a novel.
        """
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
        # Raising, not returning []: an empty tool list is refused by the contract at dispatch, and
        # the operator would then read "role translator has no tools" as a bug in the config file
        # they just checked, instead of "agent-config has no role called translator".
        raise RoleConfig(f"agent-config has no role {role!r}") from None


def never_allow(root: Path | str | None = None) -> set[str]:
    return {str(t) for t in load(root).get("never_allow") or []}


def digest(root: Path | str | None = None) -> str:
    """sha256 of `roles.json` as shipped. The image manifest records it and the doctor compares it,
    so "the box is behind your checkout" is a fact and not a guess from a build date."""
    base = Path(root) if root else ROOT
    return hashlib.sha256((base / ROLES_FILE).read_bytes()).hexdigest()
