#!/usr/bin/env python3
"""The HTTP contract, exported for client codegen (``make openapi``).

Armarium serves no /openapi.json — docs_url, redoc_url and openapi_url are all off —
so the document is built in-process instead: no server, no guest, no .env, no
network. ``create_ui_app`` takes the DB, the store and the guard as arguments and the
routes' shapes come from their annotations alone, so an in-memory DB over a temporary
store is enough to build the app and export the schema.

The exported document describes the JSON exchange: routes, query/path params, request
bodies, the response of every 2xx, and the refusals each route can answer. The
response shapes are ``app.api.models`` — views of the payloads the producers build by
hand, so the diff of this file is the review surface for a change to either half. The
grouping is ``app.api.contract.SURFACES``: one tag per surface, so a generated client
groups by feature rather than by URL prefix.

What the models cannot describe is a stream or a text/plain body: those carry a media
type (``text/event-stream``, the extracted text) and a description of where the bytes
come from, and no schema.

The machine submit listener (``app.api.submit``) is NOT in here. It is the second
port, never routed, gated by a machine token in both directions, and it is the scraper
VM's door — not a client's. Its payload contracts live in ``app.ingest`` and
``app.agent_result``, which is where the guest's own code reads them from.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

# Nothing from a developer's shell: the document must be the same file on every box,
# and a loop count or an adapter directory read from the environment would put a
# hostname in it.
for _name in [k for k in os.environ if k.startswith("ARMARIUM_")]:
    del os.environ[_name]

from app.api.security import EdgeGuard  # noqa: E402
from app.api.ui import create_ui_app  # noqa: E402
from app.db import DB  # noqa: E402
from app.store import Store  # noqa: E402

OUT = REPO / "openapi.json"

with tempfile.TemporaryDirectory() as tmp:
    db = DB.open(":memory:")
    try:
        app = create_ui_app(db, Store.open(Path(tmp) / "store"), EdgeGuard("export"), loop_counts={"scrape": 2, "agent": 2})
        spec = app.openapi()
    finally:
        db.close()

doc = json.dumps(spec, indent=2) + "\n"
if "--check" in sys.argv:
    # the gate `make check` runs: the committed document must be what the routes build
    # today, or the review surface lies
    if not OUT.exists() or OUT.read_text() != doc:
        sys.exit("openapi.json is stale — run make openapi")
    print(f"openapi: up to date ({len(spec['paths'])} paths, {len(spec.get('tags', []))} surfaces)")
else:
    OUT.write_text(doc)
    print(
        f"openapi: {len(spec['paths'])} paths, {len(spec.get('tags', []))} surfaces, "
        f"{len(spec.get('components', {}).get('schemas', {}))} schemas -> {OUT.relative_to(REPO)}"
    )
