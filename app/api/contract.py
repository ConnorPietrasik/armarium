"""The exported document's scaffolding: what a route says it answers, what it takes, and
which surface it belongs to. `make openapi` writes `openapi.json` at the repo root;
the request bodies come from :mod:`app.api.bodies` and ride in `openapi_extra`, so
FastAPI never sees them as parameters. None of it changes what a route does.
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI
from fastapi.routing import APIRoute
from pydantic import BaseModel

from app.api import bodies
from app.api.models import Error

#: The codes every route carries, because they do not come from the route: the edge
#: gate refuses before it runs, FastAPI's parsing answers through this app's handler,
#: and the catch-all answers what it did not expect.
GATE = 403
VALIDATION = 422
UNEXPECTED = 500

#: What each code means here, in the words a client's error handler needs. Kept next
#: to the codes so two routes cannot describe the same refusal differently.
REFUSALS: dict[int, str] = {
    400: "The body asks for something this route does not do: a library file that is not "
    "editable here, a quiet window with a key or a value it would not use, or a body that is not a JSON object.",
    403: "The edge credential: a missing or wrong `x-armarium-edge-key`, or a "
    "`Remote-Groups` that does not include an allowed group. `/healthz` is the only "
    "route the gate lets through without one.",
    404: "No such row — or, on a byte route, no such artifact under this run.",
    409: "The state refuses this act: a site whose adapter is out of service, a novel "
    "still on the shelf, an edit that would rename a decided name, a name another "
    "entry already owns.",
    410: "The bytes are gone: purged with the novel, or never written.",
    422: "The request is unusable — a key missing, a value out of range, a parameter that is not one.",
    500: "Something broke. The catch-all names the exception type and leaves the reason to the event log; a route that answers the 500 itself names what it could not read.",
    502: "The guest answered and refused: it could not fetch, or the site blocked it.",
    503: "The guest does not have the adapter loaded yet; the worker will push it.",
}


def _codes(refuses: tuple[int, ...], *, gated: bool = True, parses: bool = True, also: dict[int, dict] | None = None) -> dict[int, dict]:
    """The refusals every route carries — the gate in front, the catch-all behind, the
    422 for a request FastAPI cannot parse — plus whatever the route answers itself.
    `parses=False` drops the 422, for the routes no FastAPI parameter can fail."""
    codes = {
        code: {
            "description": REFUSALS[code],
            "content": {"application/json": {"schema": {"$ref": f"#/components/schemas/{Error.__name__}"}}},
        }
        for code in (GATE, VALIDATION, UNEXPECTED)
        if (code != GATE or gated) and (code != VALIDATION or parses)
    }
    for code in refuses:
        codes[code] = {"model": Error, "description": REFUSALS[code]}
    return {**codes, **(also or {})}


def responds(
    model: Any,
    *,
    refuses: tuple[int, ...] = (),
    gated: bool = True,
    parses: bool = True,
    also: dict[int, dict] | None = None,
) -> dict:
    """A route's response contract: `model` DESCRIBES its body and never runs on it —
    it rides in `responses`, never in `response_model`, so FastAPI does not validate
    what leaves. `model` is one response model, not a union: a codegen'd client merges
    a union into one class whose required fields no member satisfies. `refuses` names
    the non-2xx codes that answer :class:`~app.api.models.Error`; `gated=False` is for
    the one route the edge gate lets through; `also` carries a code whose body is NOT
    a refusal."""
    return {"responses": {200: {"model": model}, **_codes(refuses, gated=gated, parses=parses, also=also)}}


def plain(text: str, *, refuses: tuple[int, ...] = (), parses: bool = True) -> dict:
    """A text/plain body: the bytes this system shows, and no schema beyond that. The
    refusals the route answers itself are text; the three it shares with every other
    route are JSON whatever the route's response class says."""
    own = {code: {"description": REFUSALS[code], "content": {"text/plain": {"schema": {"type": "string"}}}} for code in refuses}
    return {
        "responses": {
            200: {"content": {"text/plain": {"schema": {"type": "string"}, "description": text}}},
            **own,
            **_codes((), parses=parses),
        }
    }


def sse(media: str, text: str) -> dict:
    """A stream: a media type and no schema, because a chunk boundary is not a body.
    For `/api/stream` a generated client reads the frames itself: one JSON event per
    `data:` line, the same shape as :class:`~app.api.models.Event`."""
    return {
        "responses": {
            200: {"content": {media: {"schema": {"type": "string"}, "description": text}}},
            **_codes(()),
        }
    }


def json_body(model: type[BaseModel], *, required: bool = True) -> dict:
    """A JSON body, documented by the model in :mod:`app.api.bodies`. The model never
    runs on the request — the route reads a plain `dict` — but a generated client gets
    the types and the required keys."""
    return {
        "requestBody": {
            "required": required,
            "content": {"application/json": {"schema": {"$ref": f"#/components/schemas/{model.__name__}"}}},
        }
    }


def _novel_subtree(*leaves: str) -> tuple[str, ...]:
    """A novel's own sub-trees, spelled the way the routes spell them
    (`{novel_id}` and all): a novel's sub-nouns are its features."""
    return tuple(f"/api/novels/{{novel_id}}/{leaf}" for leaf in leaves)


def _chapter_subtree(*leaves: str) -> tuple[str, ...]:
    return tuple(f"/api/chapters/{{chapter_id}}/{leaf}" for leaf in leaves)


#: One OpenAPI tag per surface: `(tag, the URL prefixes that carry it, what the
#: surface is)`. The LONGEST prefix claims a route, so a novel's sub-tree belongs to
#: its feature (`/novels/{id}/library` is the cast, everything else on that URL is
#: the shelf). Derived here rather than written at every decorator; `test_openapi`
#: fails on a route no row claims.
SURFACES: tuple[tuple[str, tuple[str, ...], str], ...] = (
    (
        "shelf",
        ("/api/novels",) + _novel_subtree("archive", "pause", "resume", "retranslate", "space", "read", "seen"),
        "The shelf: what is being translated, what arrived, what to do about it — "
        "list, add, inspect, archive, pause, resume, retranslate from source, delete, and where the reader is",
    ),
    (
        "cast",
        _novel_subtree("library"),
        "A novel's markdown library: the decided names, style.md, open-questions.md, and the rename that carries one through the book",
    ),
    (
        "reading",
        ("/api/chapters/{chapter_id}", "/api/translations/{translation_id}", "/api/novels/{novel_id}/notes"),
        "What a reader is shown: a chapter with its source revision and current "
        "translation, the English text itself, the names pinned in it, the notes",
    ),
    (
        "agents",
        _chapter_subtree("runs", "retry") + ("/api/agent-runs/{job_id}/artifact",),
        "The run behind a chapter: what was dispatched, what came back, the evidence it left, and the act that dispatches another",
    ),
    (
        "adapters",
        ("/api/adapters",),
        "Which site this system can read: the one adapter it runs for it, its stored source, and taking it out of service",
    ),
    (
        "operations",
        ("/api/queue", "/api/doctor", "/api/settings"),
        "The operator's view: the queue and the site ledger, the doctor, the settings and the model preflight",
    ),
    (
        "activity",
        ("/api/events", "/api/stream"),
        "What has been happening: the event log, and the same thing as a stream",
    ),
    ("public", ("/healthz",), "Liveness: no session, no state, no edge credential"),
)


def surface_tag(path: str) -> str | None:
    """The tag a URL belongs to — the longest prefix that claims it — or None for a
    route outside every surface. A route this table does not know about yet, which
    the suite reports rather than groups by guess."""
    claimed = [
        (len(prefix), tag) for tag, prefixes, _blurb in SURFACES for prefix in prefixes if path == prefix or path.startswith(f"{prefix}/")
    ]
    return max(claimed)[1] if claimed else None


def surface_tags() -> list[dict[str, str]]:
    """The document's top-level tags, in the order the docs page groups them — the
    same table in its plain form, so it cannot name a surface no route carries."""
    return [{"name": tag, "description": blurb} for tag, _prefixes, blurb in SURFACES]


class ContractRoute(APIRoute):
    """A route wears its surface's tag, and the first line of its docstring is the
    document's summary."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        surface = surface_tag(self.path)
        if surface and not self.tags:
            self.tags = [surface]
        if self.description and not self.summary:
            self.summary = self.description.splitlines()[0].strip()


class Contract(FastAPI):
    """The listener: tagged routes, and the request bodies merged into the components
    here — the only place a `$ref` into them resolves."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.router.route_class = ContractRoute

    def openapi(self) -> dict[str, Any]:
        spec = super().openapi()
        schemas = spec.setdefault("components", {}).setdefault("schemas", {})
        for model in bodies.BODIES.values():
            schema = model.model_json_schema(ref_template="#/components/schemas/{model}")
            for name, nested in schema.pop("$defs", {}).items():
                schemas.setdefault(name, nested)
            schemas[model.__name__] = schema
        return _drop_fastapi_422(_one_schema_per_body(spec))


def _one_schema_per_body(spec: dict[str, Any]) -> dict[str, Any]:
    """A `$ref` is the whole schema. FastAPI merges `openapi_extra` into the body it built
    from a `dict` parameter, and a generator that reads the merged siblings
    (`type: object, additionalProperties: true`) never follows the reference at all."""
    for operation in (item for path in spec["paths"].values() for item in path.values()):
        content = ((operation.get("requestBody") or {}).get("content") or {}).get("application/json") or {}
        schema = content.get("schema") or {}
        if len(schema) > 1 and "$ref" in schema:
            content["schema"] = {"$ref": schema["$ref"]}
    return spec


def _drop_fastapi_422(spec: dict[str, Any]) -> dict[str, Any]:
    """FastAPI writes its own 422 — `HTTPValidationError`, a `detail` shape this app
    never answers — unless the route's responses already name a 422. Drop it (and the
    components it came with) where it would stand in for a route that documents none."""
    for operation in (item for path in spec["paths"].values() for item in path.values()):
        responses = operation.get("responses") or {}
        schema = (((responses.get("422") or {}).get("content") or {}).get("application/json") or {}).get("schema") or {}
        if schema.get("$ref", "").endswith("/HTTPValidationError"):
            del responses["422"]
    schemas = spec.get("components", {}).get("schemas", {})
    for name in ("HTTPValidationError", "ValidationError"):
        schemas.pop(name, None)
    return spec
