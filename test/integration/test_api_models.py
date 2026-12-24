"""The wire: every body a real route answers is the body the document names.

Naming a model beside a producer proves the pair agrees; it says nothing about whether
the ROUTE documents that producer, and nothing about whether the model tells the truth
about what the producer builds. This is where those two halves meet — over the routes
and fixtures the rest of the suite already builds, a real DB over a real store with a
novel, a chapter, its translation and a queued job.

Each response is resolved through the committed document's own `$ref`s: the model is
the one the operation names for its code, so a route whose ``responds()`` names the
wrong shape fails here rather than on a phone. ``extra="forbid"`` in
``app.api.models`` makes the check two-way — a producer that starts emitting a key the
document has not caught up with is a red suite, not a quietly longer body.

What is checked nowhere, and why it is not faked: the bodies only a live guest answers.
The probe's own report — a title, a chapter count, the bulk links — is exact by
inspection, because a mock that invented it would prove the model agrees with the mock.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import BaseModel

from app import jobs, repo
from app.api import models
from app.api.models import Payload

MODELS = {name: getattr(models, name) for name in models.__all__}

#: The committed document — the same file `make openapi` writes.
SPEC = json.loads((Path(__file__).resolve().parent.parent.parent / "openapi.json").read_text(encoding="utf-8"))


def resolve(schema: dict) -> type[Payload] | None:
    """The model a schema names, through a `$ref` or an array's items.

    A schema with no `$ref` (a text/plain body, the stream) has no model to resolve to,
    which is the point of those routes.
    """
    ref = schema.get("$ref") or schema.get("items", {}).get("$ref", "")
    return MODELS[ref.rsplit("/", 1)[-1]] if ref else None


def schema_of(path: str, method: str, code: str) -> dict:
    """The schema the committed document names for one operation's one code."""
    schema = SPEC["paths"][path][method.lower()]["responses"][code]["content"]["application/json"]["schema"]
    assert schema, f"{method.upper()} {path} {code} describes no schema"
    return schema


def template_for(url: str) -> str:
    """The route template a concrete URL answers, so a test can be written with the
    URLs it actually calls and still be checked against the document.

    The most literal template wins: `/novels/1/library/rebuild` is the rebuild route,
    not a cast entry whose slug happens to be `rebuild`.
    """
    parts = url.strip("/").split("/")
    candidates = [
        template
        for template in SPEC["paths"]
        if len(segs := template.strip("/").split("/")) == len(parts)
        and all(seg.startswith("{") or seg == part for seg, part in zip(segs, parts, strict=True))
    ]
    assert candidates, f"nothing in the document answers {url}"
    return max(candidates, key=lambda t: sum(not seg.startswith("{") for seg in t.split("/")))


def check(url: str, method: str, code: str, body) -> None:
    """Validate a real body against the model the document names for that code.

    The document's own shape is honoured: a route that answers a list is checked element
    by element against the item model, because that is what the array's `items` says it
    sends.
    """
    template = template_for(url)
    schema = schema_of(template, method, code)
    model = resolve(schema)
    assert model is not None, f"{method.upper()} {template} {code} names no model"
    for row in body if schema.get("type") == "array" else [body]:
        model.model_validate(row)


#: the fixture's rows, and an id nothing can have — how a refusal is reached without
#: inventing a row first
MISSING = 987654


def url_for(template: str, ids: dict) -> str:
    """A route as this suite spells it: the fixture's own ids, or `missing`."""
    return template.format(
        novel=ids["novel_id"],
        chapter=ids["chapter_id"],
        translation=ids["translation_id"],
        missing=MISSING,
    )


def test_a_2xx_body_is_the_model_the_document_names(ui_client_with_vm, seeded):
    """Every JSON body this suite can produce, checked against the model the PUBLISHED
    document names for it — not against the model the route happens to import."""
    calls = [
        ("GET", "/healthz", {}),
        ("GET", "/api/novels", {}),
        ("GET", "/api/novels/{novel}", {}),
        ("GET", "/api/adapters", {}),
        ("GET", "/api/chapters/{chapter}", {}),
        ("GET", "/api/chapters/{chapter}/runs", {}),
        ("GET", "/api/translations/{translation}/names", {}),
        ("GET", "/api/novels/{novel}/notes", {}),
        ("GET", "/api/queue", {}),
        ("GET", "/api/settings", {}),
        ("GET", "/api/events", {"params": {"limit": 5}}),
        ("POST", "/api/chapters/{chapter}/retry", {}),
        ("POST", "/api/novels/{novel}/pause", {}),
        ("POST", "/api/novels/{novel}/resume", {}),
        ("POST", "/api/novels/{novel}/read/2", {}),
        ("POST", "/api/novels/{novel}/seen", {}),
        ("GET", "/api/novels/{novel}/space", {}),
        ("GET", "/api/novels/{novel}/library", {}),
        ("POST", "/api/novels/{novel}/library/rebuild", {}),
        ("POST", "/api/novels/{novel}/library", {"json": {"term": "张三", "kind": "person", "target": "Zhang San"}}),
        ("GET", "/api/novels/{novel}/library/张三", {}),
        ("PUT", "/api/novels/{novel}/library/张三", {"json": {"gender": "male"}}),
        ("PUT", "/api/novels/{novel}/library/text", {"json": {"name": "style.md", "text": "# Style"}}),
        ("PUT", "/api/settings", {"json": {"fix_rounds": 3}}),
        ("PUT", "/api/settings", {"json": {"quiet_window": None}}),
        ("POST", "/api/novels/{novel}/archive", {"json": {"archived": True}}),
        ("POST", "/api/novels/{novel}/archive", {"json": {"archived": False}}),  # retranslate refuses an archived novel
        ("POST", "/api/novels/{novel}/retranslate", {}),  # last: the act wipes what the calls above checked
    ]
    for method, template, kw in calls:
        url = url_for(template, seeded)
        response = ui_client_with_vm.request(method, url, **kw)
        assert response.status_code == 200, f"{method} {template}: {response.status_code} {response.text}"
        check(url, method, "200", response.json())


@pytest.mark.parametrize(
    "method,path,code,kw",
    [
        ("GET", "/api/novels/{missing}", "404", {}),
        ("GET", "/api/chapters/{missing}", "404", {}),
        ("GET", "/api/chapters/{missing}/runs", "404", {}),
        ("GET", "/api/translations/{missing}/names", "404", {}),
        ("POST", "/api/chapters/{missing}/retry", "404", {}),
        ("POST", "/api/novels/{missing}/seen", "404", {}),
        ("POST", "/api/novels/{missing}/read/2", "404", {}),
        ("GET", "/api/novels/{missing}/space", "404", {}),
        ("GET", "/api/novels/{missing}/library", "404", {}),
        ("GET", "/api/novels/{novel}/library/no-such-slug", "404", {}),
        ("POST", "/api/adapters/no-such-site/quarantine", "404", {"json": {}}),
        ("POST", "/api/novels", "422", {"json": {}}),
        ("POST", "/api/novels", "422", {}),
        ("GET", "/api/novels/not-a-number", "422", {}),
        ("POST", "/api/novels/{novel}/library", "422", {"json": {}}),
        ("POST", "/api/novels/{novel}/library/rename", "422", {"json": {"slug": "x"}}),
        ("PUT", "/api/novels/{novel}/library/text", "400", {"json": {"name": "nope.md", "text": "x"}}),
        ("PUT", "/api/novels/{novel}/library/text", "422", {"json": {"text": "x"}}),
        ("PUT", "/api/novels/{novel}/library/西稚", "422", {"json": {"locked": True}}),
        ("PUT", "/api/settings", "400", {"json": {"quiet_window": {"start": "noon"}}}),
        ("DELETE", "/api/novels/{novel}", "409", {}),
        ("POST", "/api/novels/{missing}/pause", "404", {}),
        ("POST", "/api/novels/{missing}/resume", "404", {}),
        ("GET", "/api/agent-runs/no-such-run/artifact", "422", {}),
    ],
)
def test_a_refusal_is_the_apps_own_error_body(ui_client_with_vm, seeded, method, path, code, kw):
    """One error shape for the whole API — a client's error handler is one branch — and
    every code the document promises here really arrives with it."""
    url = url_for(path, seeded)
    response = ui_client_with_vm.request(method, url, **kw)
    assert response.status_code == int(code), f"{method} {url}: wanted {code}, got {response.status_code} {response.text}"
    assert list(response.json()) == ["error"], response.text
    check(url, method, code, response.json())


def test_the_gate_answers_before_any_route_runs(ui_client_with_vm):
    """The edge credential is re-checked on every route and its refusal is the same
    body — including on the stream, which a route-level check would miss."""
    for path in ("/api/novels", "/api/stream"):
        response = ui_client_with_vm.get(path, headers={"x-armarium-edge-key": "", "remote-groups": ""})
        assert response.status_code == 403, (path, response.status_code)
        assert list(response.json()) == ["error"]


def test_a_method_the_router_refuses_answers_the_same_body(ui_client_with_vm):
    """A 405 is answered by the router, before any route or its contract runs — so it is
    the one refusal that would carry FastAPI's `detail` if nothing answered for it."""
    response = ui_client_with_vm.put("/api/novels", json={})
    assert response.status_code == 405, response.text
    assert list(response.json()) == ["error"], response.text
    models.Error.model_validate(response.json())


def test_the_text_bodies_are_text_and_claim_no_model(ui_client_with_vm, seeded):
    """The bytes leave as text/plain: no schema is claimed for them, and the document
    says so rather than passing them off as JSON. A refusal the route answers itself
    is text too, except its 500; the gate's and the catch-all's are JSON."""
    translation_id = seeded["translation_id"]
    response = ui_client_with_vm.get(f"/api/translations/{translation_id}")
    assert response.headers["content-type"].startswith("text/plain")
    assert response.text
    refusal = ui_client_with_vm.get(f"/api/translations/{MISSING}")
    assert refusal.status_code == 404 and refusal.headers["content-type"].startswith("text/plain")
    for url in (f"/api/translations/{translation_id}", "/api/chapters/1/raw", "/api/agent-runs/x/artifact"):
        content = SPEC["paths"][template_for(url)]["get"]["responses"]["200"]["content"]
        assert "text/plain" in content and "application/json" not in content, url
    refusal_doc = SPEC["paths"][template_for(f"/api/translations/{MISSING}")]["get"]["responses"]["404"]["content"]
    assert "text/plain" in refusal_doc and "application/json" not in refusal_doc


def test_a_run_answers_with_its_artifacts(ui_client_with_vm, seeded, store, db):
    """The one body no listing fixture produces: a dispatched run, its JSON columns
    parsed, and the artifacts projection the route adds on top."""
    novel_id, chapter_id = seeded["novel_id"], seeded["chapter_id"]
    revision = int(repo.get_chapter(db, chapter_id)["current_revision"])
    job_dir = store.root / "raw" / str(novel_id)
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / "job.json").write_text('{"chapter": 1}')
    repo.record_agent_dispatch(
        db,
        job_id="a" * 12,
        role="translate",
        novel_id=novel_id,
        chapter_id=chapter_id,
        revision_id=revision,
        library_digest="b" * 64,
        job_path=str(job_dir / "job.json"),
        queue_job_id=int(jobs.queue(db, 1)[0]["id"]),
    )
    body = ui_client_with_vm.get(f"/api/chapters/{chapter_id}/runs").json()
    models.ChapterRuns.model_validate(body)
    assert body["runs"][0]["artifacts"][0]["present"] is True

    artifact = ui_client_with_vm.get("/api/agent-runs/aaaaaaaaaaaa/artifact", params={"name": "job.json"})
    assert artifact.status_code == 200 and artifact.text == '{"chapter": 1}'
    (job_dir / "job.json").unlink()
    gone = ui_client_with_vm.get("/api/agent-runs/aaaaaaaaaaaa/artifact", params={"name": "job.json"})
    assert gone.status_code == 410, "a path the store no longer holds is a 410, not an empty body"


def test_every_model_forbids_the_key_it_has_not_caught_up_with():
    """The rule the contract rests on: a model describes and never validates, so it has
    to refuse a key it has not caught up with rather than drop it silently."""
    for name in models.__all__:
        model = MODELS[name]
        assert issubclass(model, BaseModel), name
        wants = "allow" if name == "Progress" else "forbid"
        assert model.model_config.get("extra") == wants, f"{name}: extra={model.model_config.get('extra')}"


def test_a_shelf_row_is_a_row_plus_the_two_numbers(db, store):
    """Producer truth for the shelf: `dict(row)` over the novels table with the progress
    counts and the badge the route adds. A column renamed in the schema is a red suite,
    not a client reading `undefined`."""
    novel_id = repo.create_novel(db, "https://shape-a.example/read/1/", title="例书")
    # A stored translation the route would surface; the expected values below are
    # literals, not read back through the helper the route uses.
    repo.set_metadata_translation(db, novel_id, 0, "title", target_text="Example Book")
    body = models.NovelRow.model_validate(
        {
            **dict(repo.get_novel(db, novel_id)),
            "title_en": "Example Book",
            "author_en": None,
            "synopsis_en": None,
            "progress": repo.novel_progress(db, novel_id),
            "new_chapters": repo.new_chapters(db, novel_id),
            "alert": None,
        }
    )
    assert (body.id, body.title, body.progress.total) == (novel_id, "例书", 0)
    assert (body.title_en, body.author_en, body.synopsis_en) == ("Example Book", None, None)


def test_a_queued_job_is_a_job_plus_the_joined_chapter(db, store, seeded):
    """And for the queue: `jobs.queue` parses the payload column and joins the chapter's
    number and state, which is what lets a client read the queue in reading order."""
    row = next(j for j in jobs.queue(db, 200) if j["type"] == "translate")
    job = models.Job.model_validate(row)
    assert job.chapter_id == seeded["chapter_id"]
    assert job.payload == {}
