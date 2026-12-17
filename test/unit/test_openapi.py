"""The exported contract: no route undocumented, no code undescribed, no surface guessed.

``openapi.json`` is committed because a client generator is built from it, so the four
ways it can be wrong are gates here rather than findings on somebody's phone.

**Coverage.** A route added without ``responds()`` answers correctly and appears in
the document with an EMPTY body — a generated client silently learns nothing, which is
the exact failure the models exist to prevent. So every operation must describe a 2xx,
and every route the app serves must be in the document: the one exclusion is the SPA
fallback, which serves a file and says so at its decorator.

**Grouping.** ``app.api.contract.SURFACES`` derives one tag per surface, and a derived
rule is only as good as its totality. Three ways it rots, each red here: an operation
no surface claims (the docs show it Untagged and a generated client's group silently
loses an endpoint), a prefix no route answers (a URL moved and the table never
followed), and a feature pinned below wearing another feature's tag.

**Refusals.** The document promises a body for every code it names, and ``{"error": …}``
is that body everywhere except the two refusals that are not (named in
``NOT_AN_ERROR_BODY``) — so the codes a route can actually answer are read out of its
source with ``ast`` and compared both ways. A refusal added without describing it, and
a code described that nothing answers, are the same bug.
"""

from __future__ import annotations

import ast
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from starlette.routing import Mount

from app.api import bodies, models
from app.api.contract import GATE, REFUSALS, SURFACES, UNEXPECTED, VALIDATION, surface_tag
from app.api.security import EdgeGuard
from app.api.ui import create_ui_app
from app.db import DB
from app.store import Store

ROOT = Path(__file__).resolve().parent.parent.parent
UI_SOURCE = ROOT / "app" / "api" / "ui.py"

#: The route that is not in the document, and why it is allowed out: the SPA fallback
#: serves a file, answers no API, and is excluded at its own decorator.
OUT_OF_THE_DOCUMENT = "/{path:path}"


@pytest.fixture(scope="module")
def app():
    """The app over an in-memory DB. The document comes from the route annotations
    alone, so there is no guest, no state volume and no .env behind it."""
    with TemporaryDirectory() as tmp:
        db = DB.open(":memory:")
        try:
            yield create_ui_app(db, Store.open(Path(tmp) / "store"), EdgeGuard("contract"), loop_counts={"scrape": 2, "agent": 2})
        finally:
            db.close()


@pytest.fixture(scope="module")
def spec(app) -> dict:
    return app.openapi()


@pytest.fixture(scope="module")
def routes(app) -> list:
    return list(app.routes)


def operations(spec: dict) -> list[tuple[str, str, dict]]:
    return [(path, method, op) for path, item in spec["paths"].items() for method, op in item.items()]


# --- coverage -----------------------------------------------------------------


def _ref(schema: dict) -> str:
    """The component a schema names, looking through an array's items."""
    ref = schema.get("$ref", "")
    return ref or schema.get("items", {}).get("$ref", "")


def test_every_operation_describes_a_2xx_body(spec):
    """A route without `responds()` answers exactly as well and documents `{}` — a
    generated client learns nothing, which is the failure the models exist to prevent.
    FastAPI still writes a 200 with a `content` for it, so the check is that the body
    is DESCRIBED: a JSON response names a model in `app.api.models`, and a byte or a
    stream names the media type it actually is.
    """
    declared = set(models.__all__)
    thin = []
    for path, method, op in operations(spec):
        body = next((b for code, b in op["responses"].items() if code.startswith("2")), {})
        content = body.get("content", {})
        if not content:
            thin.append(f"{method.upper()} {path}: no body described")
            continue
        for media, part in content.items():
            schema = part.get("schema") or {}
            if media == "application/json":
                ref = _ref(schema).rsplit("/", 1)[-1]
                if ref not in declared:
                    thin.append(f"{method.upper()} {path}: {media} describes {ref or schema or 'nothing'}")
            elif not schema:
                thin.append(f"{method.upper()} {path}: {media} with no schema")
    assert not thin, f"these bodies are not described: {thin}"


#: The bases. They answer nothing by themselves — FastAPI inlines a subclass's fields
#: rather than referencing the parent — so a document with no component for them is right.
NOT_A_RESPONSE = {"Payload", "WorkerState"}


def test_the_models_are_the_document_s_vocabulary(spec):
    """Every component the document names is a model this repo wrote — no schema
    sneaks in from somewhere else, and no model is orphaned: one that answers nothing
    is a shape somebody deleted a route for and left behind. This is also the gate on
    FastAPI's own `HTTPValidationError`: a route that documents a 422 it cannot answer
    gets FastAPI's substitute, and this file names it."""
    named = set(spec["components"]["schemas"])
    declared = (set(models.__all__) | set(bodies.__all__)) - NOT_A_RESPONSE
    assert named <= declared, f"the document names schemas no model declares: {sorted(named - declared)}"
    orphaned = sorted(declared - named)
    assert not orphaned, f"models nothing answers with: {orphaned}"


def test_every_request_body_names_a_model(spec):
    """The other direction: a route whose body is only an open object hands a generated
    client a `Record<string, unknown>` and a sentence. Every body this app takes is a
    model in :mod:`app.api.bodies`, named by `json_body()` and never enforced.
    """
    described = set(bodies.__all__)
    unnamed = []
    for path, method, op in operations(spec):
        content = (op.get("requestBody") or {}).get("content", {}).get("application/json", {})
        if not content:
            continue
        if _ref(content.get("schema") or {}).rsplit("/", 1)[-1] not in described:
            unnamed.append(f"{method.upper()} {path}")
    assert not unnamed, f"these bodies are an open object, not a model: {unnamed}"


def test_every_route_the_app_serves_is_in_the_document(spec, routes):
    """The converse of the check above: a route that never REACHES the document is
    invisible to it, so the app's own routes are counted against the paths in it."""
    declared = set(spec["paths"])
    missing = [
        route.path
        for route in routes
        if not isinstance(route, Mount)
        and getattr(route, "path", None)
        and route.path not in declared
        and route.path != OUT_OF_THE_DOCUMENT
    ]
    assert not missing, f"routes the document has never heard of: {missing}"


def test_the_machine_submit_listener_is_not_in_here(spec):
    """The second port is the scraper VM's door: never routed, a machine token in both
    directions, and its payload contracts live in app.ingest / app.agent_result. A
    phone app cannot reach it, so describing it here would be an invitation."""
    from app.api.submit import create_submit_app

    with TemporaryDirectory() as tmp:
        db = DB.open(":memory:")
        try:
            submit = create_submit_app(db, Store.open(Path(tmp) / "store"), "machine-token")
        finally:
            db.close()
    machine = {route.path for route in submit.routes if getattr(route, "path", None)}
    leaked = sorted(path for path in spec["paths"] if path in machine)
    assert not leaked, f"the submit listener leaked into the client contract: {leaked}"


# --- grouping -----------------------------------------------------------------


def test_every_operation_wears_its_surfaces_tag(spec):
    untagged = [f"{method.upper()} {path}" for path, method, op in operations(spec) if len(op.get("tags", [])) != 1]
    assert not untagged, f"these are on no surface, or two: {untagged}"


def test_the_document_declares_the_surfaces_it_uses(spec):
    """The top-level table is the same table the routes are tagged from, in the order
    the docs page groups them: it cannot name a surface no route carries, and a route
    cannot wear one it never declared."""
    named = [tag["name"] for tag in spec["tags"]]
    used = {tag for _path, _method, op in operations(spec) for tag in op["tags"]}
    assert set(named) == used, "the table and the routes disagree about which surfaces exist"
    assert named == [tag for tag, _prefixes, _blurb in SURFACES]


@pytest.mark.parametrize("tag", [row[0] for row in SURFACES])
def test_every_surface_answers_at_least_one_route(spec, tag):
    """A prefix no route answers means a URL moved and the table never followed — the
    surface is now a name for nothing."""
    carried = {op["tags"][0] for _path, _method, op in operations(spec) if op.get("tags")}
    assert tag in carried, f"surface {tag!r} is declared but no route wears it"


def test_a_new_leaf_is_a_surface_decision(routes):
    """Every API route's URL is claimed by name. A leaf nobody claimed would join the
    nearest prefix silently, which is how a phone screen ends up with half its
    endpoints in the wrong group."""
    unclaimed = [
        route.path
        for route in routes
        if not isinstance(route, Mount)
        and getattr(route, "path", None)
        and route.path != OUT_OF_THE_DOCUMENT
        and surface_tag(route.path) is None
    ]
    assert not unclaimed, f"no surface claims these: {unclaimed}"


#: The grouping judgements worth a name: one route per feature a novel's or a
#: chapter's sub-tree could plausibly have joined, plus the folds that are not obvious
#: from a URL — a novel's `read/{number}` is where the reader is (the shelf, not the
#: reading view), and a chapter's `retry` is the agent pipeline, not reading.
PINNED = {
    ("get", "/api/novels"): "shelf",
    ("delete", "/api/novels/{novel_id}"): "shelf",
    ("post", "/api/novels/{novel_id}/read/{number}"): "shelf",
    ("post", "/api/novels/{novel_id}/archive"): "shelf",
    ("get", "/api/novels/{novel_id}/library"): "cast",
    ("put", "/api/novels/{novel_id}/library/{slug}"): "cast",
    ("post", "/api/novels/{novel_id}/library/rename"): "cast",
    ("get", "/api/novels/{novel_id}/notes"): "reading",
    ("get", "/api/chapters/{chapter_id}"): "reading",
    ("get", "/api/translations/{translation_id}"): "reading",
    ("post", "/api/translations/{translation_id}/current"): "reading",
    ("get", "/api/chapters/{chapter_id}/runs"): "agents",
    ("post", "/api/chapters/{chapter_id}/retry"): "agents",
    ("get", "/api/agent-runs/{job_id}/artifact"): "agents",
    ("get", "/api/adapters/{site_id}/source"): "adapters",
    ("get", "/api/queue"): "operations",
    ("put", "/api/settings"): "operations",
    ("post", "/api/settings/preflight"): "operations",
    ("get", "/api/stream"): "activity",
    ("get", "/healthz"): "public",
}


@pytest.mark.parametrize("method,path", sorted(PINNED))
def test_a_pinned_route_stays_on_its_surface(spec, method, path):
    op = spec["paths"][path][method]
    assert op["tags"] == [PINNED[(method, path)]], f"{method.upper()} {path} moved surface"


# --- refusals -----------------------------------------------------------------


def _codes_in(node) -> set[int]:
    """Every literal `status_code=` in a subtree."""
    return {
        kw.value.value
        for kw in ast.walk(node)
        if isinstance(kw, ast.keyword)
        and kw.arg == "status_code"
        and isinstance(kw.value, ast.Constant)
        and isinstance(kw.value.value, int)
    }


def route_status_codes() -> dict[tuple[str, str], set[int]]:
    """Every status code a route in app/api/ui.py can answer, by (method, path).

    Read out of the source rather than driven, because most refusals need a state a
    test would have to build to reach (a quarantined site, a novel still on the shelf)
    and a code that only exists in a failure path is exactly the one a client never
    sees coming. A refusal this module builds in a helper — `_closed_adapter`'s 409 for
    a quarantined site — is attributed to every route that calls it, so the scan
    follows those calls rather than stopping at the route's own body.

    What it cannot see is a code that arrives as a VALUE: the purge routes answer
    `PurgeError.status`, decided in `app/purge.py`. Those are documented by hand and
    the wire test drives the ones a test can reach.
    """
    tree = ast.parse(UI_SOURCE.read_text(encoding="utf-8"))
    helpers = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
    out: dict[tuple[str, str], set[int]] = {}
    for node in ast.walk(tree):
        # `async def` is its own node type, and half these routes are async
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        for dec in node.decorator_list:
            declared = (
                isinstance(dec, ast.Call)
                and isinstance(dec.func, ast.Attribute)
                and isinstance(dec.func.value, ast.Name)
                and dec.func.value.id == "app"
                and dec.args
                and isinstance(dec.args[0], ast.Constant)
            )
            if not declared:
                continue
            codes = _codes_in(node)
            reached, pending = set(), [node]
            while pending:
                for call in (n.func.id for n in ast.walk(pending.pop()) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)):
                    helper = helpers.get(call)
                    if helper is not None and call not in reached:
                        reached.add(call)
                        pending.append(helper)
                        codes |= _codes_in(helper)
            out.setdefault((dec.func.attr, dec.args[0].value), set()).update(codes)
    return out


def test_every_code_a_route_can_answer_is_described(spec):
    """A refusal the document has not heard of is a client's unhandled branch."""
    raised = route_status_codes()
    described = {
        (path, method): {int(code) for code in op["responses"]} for path, item in spec["paths"].items() for method, op in item.items()
    }
    missing = sorted(
        f"{method.upper()} {path}: {sorted(codes - described[(path, method)])}"
        for (method, path), codes in raised.items()
        if (path, method) in described and codes - described[(path, method)]
    )
    assert not missing, f"these codes are answered but not described: {missing}"


def test_every_described_code_is_one_this_app_invents(spec):
    """The other half of the refusal contract, at the reach of the source: a code the
    document promises has to be one of the ones described in `contract.REFUSALS`, so a
    typo cannot become a refusal a client writes a branch for. Which ROUTE answers a
    given code is not knowable from its own body — the purge answers `PurgeError`'s —
    so that half is the wire test's, over the routes a test can drive."""
    invented = [
        f"{method.upper()} {path} {code}"
        for path, method, op in operations(spec)
        for code in op["responses"]
        if not code.startswith("2") and int(code) not in REFUSALS
    ]
    assert not invented, f"these codes are described but this app never described them: {invented}"


#: The refusals that do not answer `{"error": …}`, and why each is allowed to: the
#: preflight answers the same body it answers on success with its 409, because the
#: reason the model is missing IS the answer; and adding a novel answers the probe's
#: own failure with the id it recorded, because the URL is on the shelf either way.
NOT_AN_ERROR_BODY = {
    ("post", "/api/settings/preflight", "409"),
    ("post", "/api/novels", "502"),
    ("post", "/api/novels", "503"),
}


def test_the_refusal_body_is_the_apps_own_everywhere_it_says_so(spec):
    """`{"error": …}`, never FastAPI's `detail` — a client's one error handler can be
    one shape. The gate, the 422 and the catch-all answer JSON on every route, text
    routes included; the exceptions are the two bodies that are not the app's error."""
    for path, method, op in operations(spec):
        for code in (str(GATE), str(VALIDATION), str(UNEXPECTED)):
            body = op["responses"].get(code)
            if body:
                media = set(body.get("content", {}))
                assert media == {"application/json"}, f"{method.upper()} {path} {code} answers {media or 'nothing'}"
    wrong = []
    for path, method, op in operations(spec):
        for code, body in op["responses"].items():
            if code.startswith("2"):
                continue
            if (method, path, code) in NOT_AN_ERROR_BODY:
                continue
            ref = body.get("content", {}).get("application/json", {}).get("schema", {}).get("$ref", "")
            if ref and ref.rsplit("/", 1)[-1] != "Error":
                wrong.append(f"{method.upper()} {path} {code}: {ref}")
    assert not wrong, f"these refusals answer a body other than Error: {wrong}"
    assert list(spec["components"]["schemas"]["Error"]["properties"]) == ["error"]
