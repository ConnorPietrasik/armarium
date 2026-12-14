"""Where the live suite gets its router and its models: the deployment's own settings, first."""

from __future__ import annotations

import json
import os
import sqlite3
from typing import NamedTuple

from app.llm import ROLES
from app.translate_contract import DEFAULT_TIMEOUT_S

# How long a live test will wait on the guest for one call. The guest bounds its own work, so this
# is that bound plus slack: a test that cuts a real run off measures the test, not the pipeline. The
# live suite ran with 8s here and failed a chapter that had finished four minutes later.
VM_READ_S = DEFAULT_TIMEOUT_S + 300.0


class LiveProvider(NamedTuple):
    """What `Provider.from_settings` will be pointed at, and the name of what answered."""

    base_url: str
    model: str
    roles: dict[str, str]
    source: str


def _db_provider() -> dict | None:
    """The `provider` row of the database under test, or None. Read-only, never created."""
    path = (os.environ.get("ARMARIUM_DB") or "").strip()
    if not path:
        from app.env import Config

        path = str(Config().db_path)
    if not os.path.exists(path):
        return None
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            row = con.execute("select value_json from settings where key = 'provider'").fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    if not row:
        return None
    try:
        value = json.loads(row[0])
    except TypeError, ValueError:
        return None
    return value if isinstance(value, dict) else None


def live_provider() -> LiveProvider | None:
    """The router and models a live run should use, or None when neither the env nor the database says."""
    env_base = (os.environ.get("ARMARIUM_LIVE_BASE_URL") or os.environ.get("ARMARIUM_ROUTER_BASE_URL") or "").strip()
    row = _db_provider() or {}
    row_roles = {
        role: str((over or {}).get("model") or "").strip()
        for role, over in (row.get("roles") or {}).items()
        if isinstance(over, dict) and (over.get("model") or "").strip()
    }
    row_roles = {r: m for r, m in row_roles.items() if r in ROLES}
    env_roles = {
        role: os.environ[f"ARMARIUM_LIVE_{role.upper()}_MODEL"].strip()
        for role in ROLES
        if (os.environ.get(f"ARMARIUM_LIVE_{role.upper()}_MODEL") or "").strip()
    }
    roles = {**row_roles, **env_roles}

    if env_base:
        base, source = env_base, "ARMARIUM_LIVE_BASE_URL/ARMARIUM_ROUTER_BASE_URL"
        if row_roles:
            source += f", role models from the provider row of {os.environ.get('ARMARIUM_DB') or 'the app database'}"
        elif roles:
            source += ", role models from ARMARIUM_LIVE_<ROLE>_MODEL"
    elif (row.get("base_url") or "").strip():
        base = str(row["base_url"]).strip()
        source = f"the provider row of {os.environ.get('ARMARIUM_DB') or 'the app database'}"
    else:
        return None

    model = (
        (os.environ.get("ARMARIUM_PI_MODEL") or "").strip()
        or (os.environ.get("ARMARIUM_LIVE_MODEL") or "").strip()
        or str(row.get("model") or "").strip()
        or roles.get("translator", "")
    )
    return LiveProvider(base_url=base, model=model, roles=roles, source=source)
