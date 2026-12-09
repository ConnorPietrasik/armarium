"""Where the live suite gets its router and its models: the deployment's own settings, first.

The app keeps its provider in the **database** (`Settings` -> `provider`, read by `app.llm.Provider`), not
in the environment. A live suite that reads only `ARMARIUM_*` environment names therefore has two bad
defaults available and both of them have already happened here:

* it **skips** on a fully configured box, because `ARMARIUM_ROUTER_BASE_URL` ships empty in `.env.example`
  and the operator has never needed to set it — which is rule 56, "the suite reported nothing for months",
  one level down: `make test-live` prints `3 passed, 2 skipped` on a host that could have run the chapter;
* or it **silently tests the endpoint the code ships with**. `test_real_model.py` used to fall back to
  `https://llm.pietrasik.top/v1` and the model `default`, so on a box configured for
  `https://tp2.pietrasik.top/v1` and `Qwen4-35B` it certified a router nobody is going to use and passed.

So the order is explicit, and each caller puts `source` in its skip reason so `-rs` output says which one
answered:

1. `ARMARIUM_LIVE_BASE_URL` / `ARMARIUM_ROUTER_BASE_URL`, plus any `ARMARIUM_LIVE_<ROLE>_MODEL` names;
2. the `provider` row of the database `ARMARIUM_DB` names — the row the app itself uses, read **read-only**
   (`mode=ro`), because rule 50: SQLite creates what it opens and a test suite must not leave a root-owned
   or half-migrated database where the service keeps its queue;
3. nothing — the caller skips, and says what to set.

No model is ever invented here. A model name this cannot find is a skip naming the two places to look,
never a guess that costs a 404 and reads as a model problem (rule 55).
"""

from __future__ import annotations

import json
import os
import sqlite3
from typing import NamedTuple

from app.llm import ROLES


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
    except (TypeError, ValueError):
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
    # Only the roles this app can dispatch: a row written by an older release may still name `synopsis`,
    # and shipping it into a live provider is how a deleted role comes back to life in a test (rule 19).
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
        # The default model is what a role with no override gets, so the translator's own model is the
        # next honest answer — and never a name this file invented.
        or roles.get("translator", "")
    )
    return LiveProvider(base_url=base, model=model, roles=roles, source=source)
