"""Request gates.

No authentication (Authelia does that) is not the same as no credentials: any container
on the edge segment can address this port, so every request must carry the edge
credential Traefik injects (clients cannot spoof it — Traefik overwrites the header) and
the admins group header Authelia sets. Both are re-verified in the app, on every route,
including SSE streams.

With no edge key configured the app is in dev mode and refuses to bind anything but
loopback — the same convention Servitor and panel-api use, so "it worked in dev" never
means "it worked unkeyed".
"""

from __future__ import annotations

import hmac
import ipaddress
from collections.abc import Mapping

LOOPBACK = {"127.0.0.1", "::1", "localhost"}
EDGE_HEADER = "x-armarium-edge-key"
GROUPS_HEADER = "remote-groups"
USER_HEADER = "remote-user"
ADMIN_GROUP = "admins"


def is_loopback(host: str | None) -> bool:
    if not host:
        return False
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host in LOOPBACK


def bind_allowed(bind: str, edge_key: str | None) -> bool:
    """Dev mode (no key) may only ever bind loopback."""
    if edge_key:
        return True
    try:
        return ipaddress.ip_address(bind).is_loopback
    except ValueError:
        return bind in LOOPBACK


class GuardError(PermissionError):
    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status, self.reason = status, reason


class EdgeGuard:
    def __init__(
        self,
        edge_key: str | None,
        *,
        require_admin: bool = True,
        allowed_groups: frozenset[str] = frozenset({ADMIN_GROUP}),
    ) -> None:
        self.edge_key = edge_key or ""
        self.require_admin = require_admin
        self.allowed_groups = allowed_groups

    @property
    def enabled(self) -> bool:
        return bool(self.edge_key)

    def check(self, headers: Mapping[str, str], client: str | None = None) -> None:
        """Headers must be a case-insensitive mapping (fastapi's Headers works)."""
        if not self.enabled:
            return  # dev mode: startup already refused a non-loopback bind
        got = headers.get(EDGE_HEADER, "")
        if not got or not hmac.compare_digest(str(got), self.edge_key):
            raise GuardError(403, "missing or wrong edge key")
        if not self.require_admin:
            return
        groups = {g.strip().lower() for g in str(headers.get(GROUPS_HEADER, "")).replace(";", ",").split(",")}
        if not groups & self.allowed_groups:
            raise GuardError(403, "Remote-Groups does not include an allowed group")


def token_ok(presented: str | None, expected: str | None) -> bool:
    """Machine token check (both directions use it). Constant time, no bearer prefix games:
    callers pass the bare token they extracted."""
    if not expected:
        return False
    return bool(presented) and hmac.compare_digest(str(presented), expected)


def bearer(header_value: str | None) -> str:
    v = (header_value or "").strip()
    return v[7:].strip() if v.lower().startswith("bearer ") else v
