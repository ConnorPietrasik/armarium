"""UI-facing API (same port as the SPA, :8790)."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException

from adapters.registry import sha256
from app import adapter_loop, adapters_runtime, jobs, metadata, purge, repo, retranslate, scrape_contract
from app import worker as worker_mod
from app.api.bodies import (
    ArchiveBody,
    CastCreateBody,
    CastEditBody,
    CastRenameBody,
    CastTextBody,
    NovelBody,
    QuarantineBody,
    SettingsBody,
)
from app.api.contract import REFUSALS, Contract, json_body, plain, responds, sse, surface_tags
from app.api.models import (
    Adapters,
    Archived,
    CastCreated,
    CastEdited,
    CastEntry,
    CastLibrary,
    CastRebuilt,
    CastRenamed,
    CastText,
    Chapter,
    ChapterRuns,
    Current,
    DoctorReport,
    Event,
    Health,
    MarkedIncomplete,
    Names,
    Note,
    Novel,
    NovelAdded,
    NovelRow,
    Ok,
    Paused,
    Preflight,
    ProbeFailed,
    Purged,
    Quarantined,
    Queue,
    Resumed,
    Retranslated,
    Retried,
    Seen,
    Settings,
    Space,
)
from app.api.security import EdgeGuard, GuardError
from app.db import DB
from app.env import Config
from app.library import entries as cast_entries
from app.library import index as lib_index
from app.library import reconcile as library_reconcile
from app.library import rename as library_rename
from app.library.layout import Library, root_beside
from app.library.layout import at as library_at
from app.llm import Providers, provider_settings_rejected
from app.pipeline import anomaly
from app.quiet import QuietWindow
from app.quiet import rejected as quiet_rejected
from app.store import Store
from app.vm_client import VMClient, VMError

LIBRARY_TEXT_FILES = ("style.md", "open-questions.md")
ARTIFACT_MAX_CHARS = 400_000

#: What the text/plain bodies carry. Every readable byte here leaves as text and no
#: schema says more than that, so the description is where a client learns what it is
#: holding and how much of it there can be.
TRANSLATION_BODY = "The candidate's English text, exactly as stored: the file the reviewer looked at."
CHAPTER_RAW_BODY = (
    "The chapter's own scraped bytes, decoded lossily and served as text: the one screen "
    "that shows what the site sent, never rendered as HTML. A chapter that came out of a "
    "bulk download kept no page of its own, and is a 404."
)
ADAPTER_SOURCE_BODY = (
    "The adapter's stored source, verbatim — Python, read as text. Capped at "
    f"{ARTIFACT_MAX_CHARS} characters, with what was cut named at the end."
)
RUN_ARTIFACT_BODY = (
    "One file a run left in the store, as text: `job.json` (what was dispatched), "
    "`events.jsonl` (the agent's own tool calls, retries and usage), or a file the run "
    f"returned. Capped at the same {ARTIFACT_MAX_CHARS} characters."
)
STREAM_BODY = (
    "Server-sent events: `retry: 3000`, then the 20 newest events, then every newer one "
    "as it is written, until `until_s` seconds have passed (clamped to an hour). Each "
    "frame is `data: ` and one event row as JSON — the same shape `/api/events` returns."
)

#: The two refusals that do not answer `{"error": …}`. The preflight answers the same
#: body it answers on success with its 409, because the reason the model is missing IS
#: the answer; and adding a novel answers the probe's own failure with the id it
#: recorded, because the URL is on the shelf either way.
PREFLIGHT_REFUSAL = "The configured model is not loaded here: the same body, `ok` false, and `reason` naming what is missing."
PROBE_FAILED = {
    502: {"model": ProbeFailed, "description": REFUSALS[502]},
    503: {"model": ProbeFailed, "description": REFUSALS[503]},
}


def _inside_store(root: Path, path: str) -> bool:
    """Is `path` a file inside the store? Symlinks resolved, so `..` and a link out both fail."""
    try:
        resolved = Path(path).resolve()
    except OSError:
        return False
    return resolved.is_file() and root in resolved.parents


def _run_artifacts(run: dict, store_root: Path) -> list[dict]:
    """What one run left in the store, as `{name, path, bytes, present}`."""
    root = store_root.resolve()
    out: list[dict] = []

    def add(name: str, path: str) -> None:
        if not path:
            return
        p = Path(path)
        out.append(
            {
                "name": name,
                "path": path,
                "present": _inside_store(root, path),
                "bytes": p.stat().st_size if p.is_file() else 0,
            }
        )

    add("job.json", str(run.get("job_path") or ""))
    add("events.jsonl", str(run.get("events_path") or ""))
    for entry in run.get("files") or []:
        rel, sep, path = str(entry).rpartition(":")
        if sep and path:
            add(rel or path, path)
        else:
            add(str(entry), "")
    return out


def _json_list(raw) -> list[str]:
    try:
        return [str(x) for x in json.loads(raw or "[]")]
    except ValueError:
        return [f"<unreadable: {raw!r}>"]


def _adapter_digest(store: Store, path: str) -> str:
    """What this adapter would be pushed as: the digest of the source the store holds."""
    if not path or not _inside_store(store.root, path):
        return ""
    try:
        return sha256(store.read_text(path))
    except OSError, ValueError:
        return ""


def _closed_adapter(row) -> JSONResponse:
    return JSONResponse(
        {"error": f"{row['site_id']}'s adapter is {row['state']}: the site stays closed until an adapter is installed for it again"},
        status_code=409,
    )


def _no_cache(inner):
    """Wrap an ASGI app so every response says `cache-control: no-cache`."""

    async def wrapped(scope, receive, send):
        async def send_with_header(message):
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message).setdefault("cache-control", "no-cache")
            await send(message)

        await inner(scope, receive, send_with_header)

    return wrapped


def create_ui_app(
    db: DB,
    store: Store,
    guard: EdgeGuard,
    vm: VMClient | None = None,
    library_root: str = "",
    loop_counts: dict[str, int] | None = None,
) -> FastAPI:
    app = Contract(
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        title="armarium",
        description=(
            "The UI listener. Every route re-checks the edge credential Traefik's middleware injects "
            "(`x-armarium-edge-key`) and that `Remote-Groups` carries an allowed group; there is no "
            "session and no login here, and /healthz is the only route that answers without one. The "
            "machine submit listener is the second port — never routed, a machine token in both "
            "directions — and is not part of this document."
        ),
        openapi_tags=surface_tags(),
    )
    library_base = Path(library_root) if library_root.strip() else root_beside(store.root)
    cfg = Config.from_env()
    expect = loop_counts if loop_counts is not None else cfg.loop_counts(db)

    # Nothing is loaded here: this process never executes an adapter, so there is no registry to keep
    # warm. The table is the app's whole knowledge of an adapter, and the guest holds the code. What is
    # left to do at start-up is put the shelf in step with the table and say so when a row's source will
    # not read.
    def _refresh_shelf(*, write: bool = False) -> None:
        try:
            out = adapters_runtime.materialize(db, store, cfg.adapter_dir, write=write)
        except Exception as e:
            # One unreadable adapter file is the doctor's finding to make, not a reason for the panel
            # not to come up.
            db.event("adapter", f"the adapter shelf could not be refreshed: {type(e).__name__}: {e}")
            return
        for site_id, problems in sorted(out["refused"].items()):
            db.event("adapter", f"{site_id} is installed but its source will not read: {problems[0]}", novel_id=None)

    _refresh_shelf()

    def worker_state() -> dict:
        """How fresh the queue is, how much of it is beating, and how much was asked to beat.

        The age alone cannot say whether the queue is healthy: one loop out of four reporting looks
        exactly like four reporting, and a loop that stopped never appears in the beats at all.
        """
        beats = worker_mod.heartbeats(db)
        ages = [repo.now() - v["at"] for v in beats.values()]
        live = [a for a in ages if a <= worker_mod.HEARTBEAT_KEEP_S]
        want = worker_mod.expected_beats(db, expect)
        return {
            "worker_age_s": round(max(live), 1) if live else None,
            "worker_stale_s": worker_mod.HEARTBEAT_KEEP_S,
            "worker_loops": len(live),
            "worker_expected": len(want),
        }

    def drain_state() -> dict:
        """Is the queue held by an update's drain, and for how much longer?

        A hold stops every loop from claiming while the loops keep beating and the jobs keep waiting,
        so the panel has to be able to say so: without it a drain is indistinguishable from a queue
        that has stopped. The same numbers the doctor reports as `queue_drain`.
        """
        flag = jobs.drain_flag(db)
        if flag is None:
            return {"held": False, "left_s": None, "by": None}
        left = max(0.0, float(flag["until"]) - repo.now())
        return {"held": True, "left_s": round(left, 1), "by": flag.get("by") or None}

    def library_of(novel_id: int) -> Library | None:
        row = repo.get_novel(db, novel_id)
        if row is None:
            return None
        lib = library_at(library_base, novel_id, title=row["title"] or "", recorded=repo.novel_library(db, novel_id))
        lib.ensure()
        if repo.novel_library(db, novel_id) != str(lib.root):
            repo.set_novel_library(db, novel_id, str(lib.root))
        return lib

    @app.middleware("http")
    async def edge_gate(request: Request, call_next):
        if request.url.path == "/healthz":
            return await call_next(request)
        try:
            guard.check(request.headers, request.client.host if request.client else None)
        except GuardError as e:
            return JSONResponse({"error": e.reason}, status_code=e.status)
        return await call_next(request)

    @app.get("/healthz", **responds(Health, gated=False, parses=False))
    async def healthz():
        """Liveness: the store's free gigabytes and how fresh the queue is, for a healthcheck that has no edge credential."""
        return {"ok": True, "store_free_gb": store.free_space_gb(), **worker_state()}

    # --- library ----------------------------------------------------------

    @app.get("/api/novels", **responds(list[NovelRow], parses=False))
    async def novels(
        archived: str = Query("no", description="`1|true|yes|only` lists the shelf that was taken off it; anything else the live one."),
    ):
        """The shelf: every novel, newest first, each with its progress counts and the badge the reader reads."""
        want = str(archived or "").strip().lower() in ("1", "true", "yes", "only")
        rows = db.conn.execute("select * from novels where archived = ? order by id desc", (1 if want else 0,)).fetchall()
        out = []
        for r in rows:
            translated = metadata.stored_novel_metadata(db, r)
            out.append(
                {
                    **dict(r),
                    "title_en": translated.get("title"),
                    "author_en": translated.get("author"),
                    "synopsis_en": translated.get("synopsis"),
                    "progress": repo.novel_progress(db, int(r["id"])),
                    "new_chapters": repo.new_chapters(db, int(r["id"])),
                    "alert": anomaly.classify(r["error"]),
                }
            )
        return out

    @app.get("/api/novels/{novel_id}", **responds(Novel, refuses=(404,)))
    async def novel(novel_id: int):
        """One novel whole: its chapters in reading order and its own recent events."""
        row = repo.get_novel(db, novel_id)
        if row is None:
            return JSONResponse({"error": "no such novel"}, status_code=404)
        translated = metadata.stored_novel_metadata(db, row)
        chapters_in_order = repo.chapters_in_order(db, novel_id)
        chapter_titles = metadata.stored_chapter_metadata(db, novel_id, chapters_in_order)
        chapters = [{**dict(c), "title_en": chapter_titles.get(int(c["id"]))} for c in chapters_in_order]
        return {
            **dict(row),
            "title_en": translated.get("title"),
            "author_en": translated.get("author"),
            "synopsis_en": translated.get("synopsis"),
            "progress": repo.novel_progress(db, novel_id),
            "alert": anomaly.classify(row["error"]),
            "chapters": chapters,
            "events": [dict(e) for e in db.recent_events(50, novel_id)],
        }

    @app.post("/api/novels", openapi_extra=json_body(NovelBody), **responds(NovelAdded, refuses=(409,), also=PROBE_FAILED))
    def add_novel(payload: dict):
        """Record a URL and, when the guest is configured, probe it. A host no adapter claims is queued as a draft, and the novel is on the shelf whichever way the probe goes."""

        url = str(payload.get("url") or "").strip()
        if not url:
            return JSONResponse({"error": "url required"}, status_code=422)
        adapter_id = repo.site_id_of(payload.get("adapter_id"))
        host = (urlparse(url).hostname or "").strip().lower()
        if adapter_id is not None:
            named = repo.adapter_row(db, adapter_id)
            if named is not None and str(named["state"]) != "active":
                return _closed_adapter(named)
        if adapter_id is None:
            row = repo.adapter_for_host(db, host)
            if row is not None and str(row["state"]) != "active":
                return _closed_adapter(row)
            if row is not None:
                adapter_id = str(row["site_id"])
        if adapter_id is None:
            site_id = scrape_contract.site_id_for(url)
            held = repo.adapter_row(db, site_id)
            if held is not None and str(held["state"]) != "active":
                return _closed_adapter(held)
            novel_id = repo.create_novel(db, url, state="drafting", adapter_id=site_id)
            adapter_loop.enqueue_draft(db, novel_id=novel_id, url=url, site_id=site_id)
            db.event(
                "adapter",
                f"no adapter claims {host}: queued a draft as {site_id} (the novel waits for a second model to accept it)",
                novel_id=novel_id,
            )
            return {
                "novel_id": novel_id,
                "probe": None,
                "adapter": {"site_id": site_id, "state": "drafting", "host": host},
            }
        novel_id = repo.create_novel(db, url, state="probing", adapter_id=adapter_id)
        # Before the probe upserts anything: a re-added URL is the same novel, and re-scraping it
        # would re-translate a book that is already done.
        had_chapters = repo.novel_progress(db, novel_id)["total"] > 0
        if vm is not None and payload.get("dispatch", True):
            try:
                probe = vm.probe(url, adapter_id)
            except VMError as e:
                if e.status == 404 and "no adapter matches" in e.reason:
                    repo.set_novel_state(
                        db,
                        novel_id,
                        "queued",
                        error=f"the guest does not have {adapter_id} loaded yet; the worker will push it",
                    )
                    return JSONResponse({"novel_id": novel_id, "probe_error": e.reason}, status_code=503)
                repo.set_novel_state(db, novel_id, "queued", error=f"probe failed: {e.reason}")
                return JSONResponse({"novel_id": novel_id, "probe_error": e.reason}, status_code=502)
            repo.set_novel_meta(
                db,
                novel_id,
                title=probe.get("title"),
                author=probe.get("author"),
                synopsis=probe.get("synopsis"),
                status=probe.get("status"),
                complete=repo.is_completed(probe.get("status"), probe.get("complete")),
            )
            for c in probe.get("chapters") or []:
                repo.upsert_chapter(
                    db,
                    novel_id,
                    number=c.get("number"),
                    title=c.get("title"),
                    url=c.get("url"),
                    kind=c.get("kind") or "chapter",
                )
            metadata.enqueue_metadata(db, novel_id)
            if had_chapters:
                db.event("scrape", f"{url}: already has chapters, so no bulk scrape was queued", novel_id)
            else:
                jobs.enqueue(db, "scrape", novel_id=novel_id, payload={"url": url, "mode": "bulk"})
            repo.set_novel_state(db, novel_id, "queued", progress="probed")
            return {
                "novel_id": novel_id,
                "probe": {
                    "title": probe.get("title"),
                    "author": probe.get("author"),
                    "chapters": len(probe.get("chapters") or []),
                    "bulk_links": list(probe.get("bulk_links") or []),
                    "warnings": list(probe.get("warnings") or []),
                },
            }
        return {"novel_id": novel_id, "probe": None, "note": "no VM configured: recorded, not probed"}

    @app.get("/api/adapters", **responds(Adapters, parses=False))
    def adapters():
        """Every site this system can read: the one adapter it runs for it, and what holds it."""
        # The only answer to "is this running anywhere" comes from the box that runs them.
        held: dict[str, str] | None = None
        if vm is not None:
            try:
                held = {str(k): str(v) for k, v in dict(vm.healthz().get("adapter_digests") or {}).items()}
            except Exception as e:
                db.event("adapter", f"the guest did not answer what it holds: {type(e).__name__}: {e}", novel_id=None)
        out = []
        for row in adapters_runtime.active_rows(db):
            site_id = str(row["site_id"])
            path = str(row["diff_path"] or "")
            digest = _adapter_digest(store, path)
            out.append(
                {
                    "site_id": site_id,
                    "version": str(row["adapter_version"]),
                    "state": str(row["state"]),
                    "hosts": _json_list(row["hosts_json"]),
                    "source": row["source"],
                    "model": row["model"],
                    "run": str(row["pi_session_id"] or "")[:12],
                    "created_at": row["created_at"],
                    "digest": digest,
                    "stored": bool(path),
                    "novels": repo.novels_on_adapter(db, site_id),
                    # None is "the guest could not be asked", which is not the same as "not there".
                    "in_guest": None if held is None else held.get(site_id) == digest,
                }
            )
        return {"adapters": out}

    @app.get(
        "/api/adapters/{site_id}/source", response_class=PlainTextResponse, **plain(ADAPTER_SOURCE_BODY, refuses=(404, 410), parses=False)
    )
    def adapter_source(site_id: str):
        """The adapter's stored source. text/plain, like every other byte this system shows."""
        row = repo.adapter_row(db, site_id)
        if row is None:
            return PlainTextResponse(f"{site_id} has no adapter installed", status_code=404)
        path = str(row["diff_path"] or "")
        if not path or not _inside_store(store.root, path):
            return PlainTextResponse(f"{site_id}@{row['adapter_version']} has no source in the store", status_code=410)
        try:
            text = store.read_text(path)
        except (OSError, ValueError) as e:
            return JSONResponse({"error": f"{path}: {e}"}, status_code=500)
        if len(text) > ARTIFACT_MAX_CHARS:
            text = text[:ARTIFACT_MAX_CHARS] + f"\n\n[... {len(text) - ARTIFACT_MAX_CHARS} characters not shown]"
        return PlainTextResponse(text)

    @app.post(
        "/api/adapters/{site_id}/quarantine",
        openapi_extra=json_body(QuarantineBody, required=False),
        **responds(Quarantined, refuses=(404,)),
    )
    def adapter_quarantine(site_id: str, payload: dict | None = None):
        """Take it out of service. The guest keeps its copy; nothing is dispatched for the site again."""
        if repo.adapter_row(db, site_id) is None:
            return JSONResponse({"error": f"{site_id} has no adapter installed"}, status_code=404)
        out = adapters_runtime.quarantine(db, site_id, str((payload or {}).get("reason") or "").strip() or "no reason given")
        _refresh_shelf(write=True)
        return {
            **out,
            "note": "nothing is dispatched for this site until an adapter is installed for it again",
        }

    # --- chapters / reading ----------------------------------------------

    @app.get("/api/chapters/{chapter_id}", **responds(Chapter, refuses=(404,)))
    async def chapter(chapter_id: int):
        """One chapter with its current source revision and, once there is one, its current translation, the names pinned in it, the findings and every candidate before it."""
        row = repo.get_chapter(db, chapter_id)
        if row is None:
            return JSONResponse({"error": "no such chapter"}, status_code=404)
        rev = repo.get_revision(db, int(row["current_revision"])) if row["current_revision"] else None
        out = dict(row) | {
            "revision": dict(rev) if rev else None,
            "title_en": metadata.stored_chapter_title(db, int(row["novel_id"]), row),
        }
        tid = row["current_translation"]
        if tid:
            t = repo.get_translation(db, int(tid))
            out["translation"] = dict(t) if t else None
            out["annotations"] = [dict(a) for a in repo.annotations_for(db, int(tid))]
            out["findings"] = [dict(f) for f in repo.findings_for(db, int(tid))]
            out["history"] = [
                dict(h)
                for h in db.conn.execute(
                    "select id, created_at, model, status, fix_rounds_used, reviewer_verdict_json from translations "
                    "where chapter_id = ? order by id",
                    (chapter_id,),
                )
            ]
        return out

    @app.get("/api/chapters/{chapter_id}/runs", **responds(ChapterRuns, refuses=(404,)))
    def chapter_runs(chapter_id: int):
        """Every agent run for this chapter, each with the files it left in the store."""
        if repo.get_chapter(db, chapter_id) is None:
            return JSONResponse({"error": "no such chapter"}, status_code=404)
        runs = repo.chapter_agent_runs(db, chapter_id)
        for r in runs:
            r["artifacts"] = _run_artifacts(r, store.root)
        return {"chapter_id": chapter_id, "runs": runs}

    @app.get("/api/agent-runs/{job_id}/artifact", response_class=PlainTextResponse, **plain(RUN_ARTIFACT_BODY, refuses=(404, 410)))
    def agent_run_artifact(job_id: str, name: str = Query(description="job.json, events.jsonl, or a file the run returned")):
        """One file a run left, as text. A run with no such file is a 404; one the store no longer holds is a 410."""
        run = repo.get_agent_run(db, job_id)
        if run is None:
            return PlainTextResponse("no such run", status_code=404)
        wanted = next((a for a in _run_artifacts(run, store.root) if a["name"] == name), None)
        if wanted is None:
            names = ", ".join(a["name"] for a in _run_artifacts(run, store.root)) or "none"
            return PlainTextResponse(f"this run has no artifact {name!r}; it has {names}", status_code=404)
        if not wanted["present"]:
            return PlainTextResponse(
                f"{wanted['path']} is not in the store (purged with the novel, or never written)",
                status_code=410,
            )
        try:
            text = store.read_text(wanted["path"])
        except OSError as e:
            return JSONResponse({"error": f"{wanted['path']}: {e}"}, status_code=500)
        if len(text) > ARTIFACT_MAX_CHARS:
            text = text[:ARTIFACT_MAX_CHARS] + f"\n\n[... {len(text) - ARTIFACT_MAX_CHARS} characters not shown]"
        return PlainTextResponse(text)

    @app.get("/api/translations/{translation_id}/names", **responds(Names, refuses=(404,)))
    def translation_names(translation_id: int):
        """The pinned names in this candidate, so the reading view can mark them up."""
        t = repo.get_translation(db, translation_id)
        if t is None:
            return JSONResponse({"error": "no such translation"}, status_code=404)
        chapter = repo.get_chapter(db, int(t["chapter_id"]))
        if chapter is None or not t["target_path"]:
            return {"names": []}
        novel_id = int(chapter["novel_id"])
        text = store.read_text(str(t["target_path"]))
        return {"names": lib_index.annotations(db, novel_id, text)}

    @app.get("/api/translations/{translation_id}", response_class=PlainTextResponse, **plain(TRANSLATION_BODY, refuses=(404,)))
    async def translation_text(translation_id: int):
        """The candidate's English text, exactly as stored — the file the reviewer looked at."""
        t = repo.get_translation(db, translation_id)
        if t is None:
            return PlainTextResponse("no such translation", status_code=404)
        return PlainTextResponse(store.text_of(t["target_path"]))

    @app.post("/api/translations/{translation_id}/current", **responds(Current, refuses=(404,)))
    async def make_current(translation_id: int):
        """Promote one candidate to the chapter's current translation; `previous` is the id it displaced."""
        t = repo.get_translation(db, translation_id)
        if t is None:
            return JSONResponse({"error": "no such translation"}, status_code=404)
        chapter = repo.get_chapter(db, int(t["chapter_id"]))
        previous = chapter["current_translation"] if chapter else None
        db.write("update chapters set current_translation = ? where id = ?", (translation_id, int(t["chapter_id"])))
        db.event(
            "translation",
            f"#{translation_id} is now current (was #{previous})",
            int(t["chapter_id"]) and chapter["novel_id"],
            int(t["chapter_id"]),
        )
        return {"ok": True, "previous": previous}

    @app.get("/api/chapters/{chapter_id}/raw", response_class=PlainTextResponse, **plain(CHAPTER_RAW_BODY, refuses=(404,)))
    async def chapter_raw(chapter_id: int):
        """The one screen that shows scraped bytes: text/plain, never rendered."""
        row = repo.get_chapter(db, chapter_id)
        if row is None or not row["current_revision"]:
            return PlainTextResponse("no stored revision", status_code=404)
        rev = repo.get_revision(db, int(row["current_revision"]))
        if not rev["raw_html_path"]:
            return PlainTextResponse("revision kept no raw bytes (bulk split)", status_code=404)
        try:
            data = store.read_bytes(rev["raw_html_path"], gzipped=rev["raw_html_path"].endswith(".gz"))
        except OSError as e:
            return JSONResponse({"error": f"unreadable: {e}"}, status_code=500)
        return PlainTextResponse(data.decode("utf-8", "replace"))

    @app.get("/api/novels/{novel_id}/notes", **responds(list[Note]))
    async def cultural_notes(novel_id: int):
        """Every annotation in the novel, in reading order — the cultural-notes screen."""
        rows = db.conn.execute(
            "select a.kind, a.span_start, a.note, c.number chapter, t.id translation_id from annotations a "
            "join translations t on t.id = a.translation_id join chapters c on c.id = t.chapter_id "
            "where c.novel_id = ? order by (c.number is null), c.number, a.span_start",
            (novel_id,),
        )
        return [dict(r) for r in rows]

    # --- operations -------------------------------------------------------

    @app.get("/api/queue", **responds(Queue, parses=False))
    async def queue(state: str | None = Query(None, description="`ready|claimed|done|failed|parked`; nothing narrows it.")):
        """The queue and the site ledger: what is waiting, what was last asked of each site, and how fresh the loops are."""
        return {
            "counts": jobs.counts(db),
            "jobs": [dict(r) for r in jobs.queue(db, 200, state)],
            "sites": repo.site_pace_report(
                db,
                gap_s=int(db.setting("site_request_gap_s") or 0),
                quiet=QuietWindow.from_settings(db.setting("quiet_window")),
            ),
            "drain": drain_state(),
            **worker_state(),
        }

    @app.post("/api/chapters/{chapter_id}/retry", **responds(Retried, refuses=(404,)))
    async def retry(chapter_id: int):
        """Put the chapter back to `extracted` and queue a translate job for it."""
        row = repo.get_chapter(db, chapter_id)
        if row is None:
            return JSONResponse({"error": "no such chapter"}, status_code=404)
        repo.set_chapter_state(db, chapter_id, "extracted")
        jobs.enqueue(
            db, "translate", novel_id=row["novel_id"], chapter_id=chapter_id, payload={"revision": int(row["current_revision"] or 0)}
        )
        return {"ok": True}

    @app.post("/api/novels/{novel_id}/pause", **responds(Paused, refuses=(404, 409)))
    async def pause(novel_id: int):
        """A person's stop: the novel's chapter work and its `scrape`/`metadata` jobs are
        no longer claimed (a held state holds them all; polls finish without probing), so
        in-flight runs drain and nothing new is dispatched. The work is not taken off the
        queue — it waits for the resume. Refuses an archived novel (off the shelf) and a
        `drafting` one, whose adapter pipeline already holds its work and which a resume
        would flip to `scraping`."""
        novel = repo.get_novel(db, novel_id)
        if novel is None:
            return JSONResponse({"error": "no such novel"}, status_code=404)
        if novel["archived"]:
            return JSONResponse({"error": "novel is archived: un-archive it to pause it"}, status_code=409)
        if str(novel["state"]) == "drafting":
            return JSONResponse({"error": "novel is drafting an adapter: drafting already holds its chapter work"}, status_code=409)
        # Flip and count in one transaction: a claim cannot slip between them,
        # and only work that was claimable *now* counts as held — a job waiting
        # out its `not_before` was not claimable either way.
        with db.write_transaction():
            repo.set_novel_state(db, novel_id, "paused")
            held = int(
                db.conn.execute(
                    "select count(*) from jobs where novel_id = ? and state = 'ready'"
                    " and (not_before is null or not_before <= ?)"
                    " and (chapter_id is not null or type in ('scrape', 'metadata'))",
                    (novel_id, repo.now()),
                ).fetchone()[0]
            )
        db.event("pause", f"paused: {held} job(s) held from the queue; in-flight runs still drain", novel_id=novel_id)
        return {"ok": True, "held": held}

    @app.post("/api/novels/{novel_id}/resume", **responds(Resumed, refuses=(404, 409)))
    async def resume(novel_id: int):
        """Re-queue this novel's failed jobs and set it scraping again. Refuses an
        archived novel (off the shelf) and a `drafting` one, which this would flip to
        `scraping` out from under its adapter pipeline."""
        novel = repo.get_novel(db, novel_id)
        if novel is None:
            return JSONResponse({"error": "no such novel"}, status_code=404)
        if novel["archived"]:
            return JSONResponse({"error": "novel is archived: un-archive it to resume it"}, status_code=409)
        if str(novel["state"]) == "drafting":
            return JSONResponse({"error": "novel is drafting an adapter: resume would flip it to scraping"}, status_code=409)
        repo.set_novel_state(db, novel_id, "scraping")
        n = jobs.requeue_failed(db, novel_id=novel_id)
        db.event("resume", f"re-queued {n} job(s)", novel_id=novel_id)
        return {"ok": True, "requeued": n}

    @app.post("/api/novels/{novel_id}/mark-incomplete", **responds(MarkedIncomplete, refuses=(404,)))
    async def mark_incomplete(novel_id: int):
        """The operator's override of a completion verdict: the book polls again. The flag is
        cleared and the last poll forgotten, so the next scrape-loop pass enqueues a poll at
        once instead of waiting out the poll interval. The stored status is left as the site
        wrote it — only the derived verdict is overridden."""
        if not repo.set_novel_complete(db, novel_id, False):
            return JSONResponse({"error": "no such novel"}, status_code=404)
        db.write("update novels set last_poll = null where id = ?", (novel_id,))
        db.event("complete", "marked incomplete by the operator: polling resumes", novel_id=novel_id)
        return {"ok": True, "complete": 0}

    @app.post("/api/novels/{novel_id}/retranslate", **responds(Retranslated, refuses=(404, 409)))
    def retranslate_route(novel_id: int):
        """Retranslate the novel from its scraped source: every translation, finding, run and job
        goes, the library (style.md included) is wiped and re-seeded, and every chapter with
        stored source is re-queued. The raw and extracted bytes are kept: nothing is scraped
        again."""
        try:
            return retranslate.retranslate_novel(db, store, novel_id, library_base=library_base)
        except retranslate.RetranslateError as e:
            return JSONResponse({"error": e.message}, status_code=e.status)

    @app.post("/api/novels/{novel_id}/metadata/redo", **responds(Ok, refuses=(404, 409)))
    async def redo_metadata(novel_id: int):
        """Force a metadata retranslation: every field, stored translations ignored."""
        novel = repo.get_novel(db, novel_id)
        if novel is None:
            return JSONResponse({"error": "no such novel"}, status_code=404)
        if novel["archived"]:
            return JSONResponse({"error": "novel is archived: un-archive it to run work for it"}, status_code=409)
        metadata.enqueue_metadata(db, novel_id, force=True)
        db.event("metadata", "metadata retranslation queued by the operator", novel_id)
        return {"ok": True}

    @app.post(
        "/api/novels/{novel_id}/archive",
        openapi_extra=json_body(ArchiveBody, required=False),
        **responds(Archived, refuses=(404,)),
    )
    async def archive(novel_id: int, payload: dict | None = None):
        """Take it off the shelf. A flag, three consequences, and nothing deleted."""
        want = bool((payload or {}).get("archived", True))
        if not repo.set_novel_archived(db, novel_id, want):
            return JSONResponse({"error": "no such novel"}, status_code=404)
        if want:
            parked = jobs.park_ready_for_novel(
                db,
                novel_id,
                f"{jobs.ARCHIVED_PREFIX} novel {novel_id} is archived: un-archive it to run this",
            )
            db.event("archive", f"archived: {parked} waiting job(s) parked", novel_id=novel_id)
        else:
            parked = jobs.requeue_archived(db, novel_id)
            db.event("archive", f"un-archived: {parked} job(s) re-queued", novel_id=novel_id)
        row = repo.get_novel(db, novel_id)
        return {"ok": True, "archived": int(row["archived"] or 0), "jobs": parked}

    @app.get("/api/novels/{novel_id}/space", **responds(Space, refuses=(404,)))
    def space(novel_id: int):
        """What purging this novel would reclaim, for a confirmation dialog that means something."""
        try:
            return purge.space(db, store, novel_id, library_base=library_base)
        except purge.PurgeError as e:
            return JSONResponse({"error": e.message}, status_code=e.status)

    @app.delete("/api/novels/{novel_id}", **responds(Purged, refuses=(404, 409)))
    def purge_route(novel_id: int):
        """The one route that destroys stored bytes, and the reason `app/purge.py` exists."""
        try:
            out = purge.purge_novel(db, store, novel_id, library_base=library_base)
        except purge.PurgeError as e:
            return JSONResponse({"error": e.message}, status_code=e.status)
        return out.as_dict()

    @app.post("/api/novels/{novel_id}/read/{number}", **responds(Ok, refuses=(404,)))
    async def reading_position(novel_id: int, number: int):
        """Where the reader is, which is what queue priority is read from."""
        if repo.get_novel(db, novel_id) is None:
            return JSONResponse({"error": "no such novel"}, status_code=404)
        db.write("update novels set last_read_number = ? where id = ?", (number, novel_id))
        return {"ok": True}

    @app.post("/api/novels/{novel_id}/seen", **responds(Seen, refuses=(404,)))
    async def seen(novel_id: int):
        """Opening a novel is looking at its shelf: the badge counts what arrived after this."""
        if repo.get_novel(db, novel_id) is None:
            return JSONResponse({"error": "no such novel"}, status_code=404)
        return {"ok": True, "seen_chapter_id": repo.mark_seen(db, novel_id)}

    # --- the markdown library ---------------------------------------------

    @app.get("/api/novels/{novel_id}/library", **responds(CastLibrary, refuses=(404,)))
    def library_view(novel_id: int):
        """The novel's markdown library: every entry, the two files that are not one entry each, and the vocabularies the screens pick from."""
        lib = library_of(novel_id)
        if lib is None:
            return JSONResponse({"error": "no such novel"}, status_code=404)
        rebuilt = lib_index.rebuild(db, novel_id, lib)
        entries = []
        for _path, entry, digest in lib.read_all()[0]:
            row = lib_index.get(db, novel_id, entry.slug)
            entries.append(
                {
                    "slug": entry.slug,
                    "term": entry.term,
                    "target": entry.target,
                    "aliases": list(entry.aliases),
                    "gender": entry.gender,
                    "role": entry.role,
                    "kind": entry.kind,
                    "literal": entry.literal,
                    "locked": list(entry.locked),
                    "words": entry.words,
                    "mentions": int((row and row["mentions"]) or entry.mentions),
                    "first_seen": entry.first_seen,
                    "last_seen": entry.last_seen,
                    "sha256": digest,
                }
            )
        return {
            "path": str(lib.root),
            "kinds": list(cast_entries.KINDS),
            "lockable": list(cast_entries.LOCKABLE),
            "agent_slots": list(cast_entries.AGENT_SLOTS),
            "slot_words": cast_entries.SLOT_WORDS,
            "entries": entries,
            "broken": rebuilt["broken"],
            "style": lib.style_path.read_text(encoding="utf-8") if lib.style_path.exists() else "",
            "open_questions": (lib.questions_path.read_text(encoding="utf-8") if lib.questions_path.exists() else ""),
        }

    @app.post("/api/novels/{novel_id}/library/rebuild", **responds(CastRebuilt, refuses=(404,)))
    def library_rebuild_index(novel_id: int):
        """Rebuild the index from the cast files: what is on disk is what the chapter looks up."""
        lib = library_of(novel_id)
        if lib is None:
            return JSONResponse({"error": "no such novel"}, status_code=404)
        out = library_reconcile.rebuild_novel(db, lib)
        db.event("library", f"index rebuilt: {out['entries']} entries from {out['path']}", novel_id)
        return out

    @app.post("/api/novels/{novel_id}/library/rename", openapi_extra=json_body(CastRenameBody), **responds(CastRenamed, refuses=(404, 409)))
    def library_name_rename(novel_id: int, body: dict):
        """Change the spelling and carry it through the book."""
        lib = library_of(novel_id)
        if lib is None:
            return JSONResponse({"error": "no such novel"}, status_code=404)
        slug, target = str(body.get("slug") or ""), str(body.get("target") or "")
        if not slug or not target:
            return JSONResponse({"error": "slug and target required"}, status_code=422)
        out = library_rename.rename_target(db, store, lib, slug, target, requeue=bool(body.get("requeue", True)))
        if not out.get("ok"):
            return JSONResponse({"error": out.get("reason") or "rename failed"}, status_code=int(out.get("status") or 409))
        return out

    @app.put("/api/novels/{novel_id}/library/text", openapi_extra=json_body(CastTextBody), **responds(CastText, refuses=(400, 404)))
    def library_text_edit(novel_id: int, body: dict):
        """style.md and open-questions.md, the two library files that are not one entry each."""
        lib = library_of(novel_id)
        if lib is None:
            return JSONResponse({"error": "no such novel"}, status_code=404)
        name = body.get("name")
        if name is None:
            return JSONResponse({"error": "a name is required"}, status_code=422)
        name = str(name)
        if name not in LIBRARY_TEXT_FILES:
            return JSONResponse(
                {
                    "error": f"{name or '(no name)'} is not editable here "
                    f"(only {', '.join(LIBRARY_TEXT_FILES)}; entries have their own route)"
                },
                status_code=400,
            )
        try:
            lib.write_text(name, str(body.get("text") or ""))
        except OSError as e:
            return JSONResponse({"error": str(e)}, status_code=500)
        db.event("library", f"{name} edited", novel_id)
        return {"ok": True, "path": name}

    @app.post("/api/novels/{novel_id}/library", openapi_extra=json_body(CastCreateBody), **responds(CastCreated, refuses=(404, 409)))
    def library_create(novel_id: int, body: dict):
        """Add one cast entry. A name another entry already owns is a 409, not a second file."""
        lib = library_of(novel_id)
        if lib is None:
            return JSONResponse({"error": "no such novel"}, status_code=404)
        term = str(body.get("term") or "").strip()
        if not term:
            return JSONResponse({"error": "a new entry needs a term"}, status_code=422)
        try:
            entry = cast_entries.Entry(
                term=term,
                kind=str(body.get("kind") or ""),
                target=str(body.get("target") or ""),
                literal=str(body.get("literal") or ""),
                aliases=tuple(body.get("aliases") or ()),
                gender=str(body.get("gender") or "unknown"),
                role=str(body.get("role") or ""),
                body=str(body.get("body") or ""),
                locked=body.get("locked", cast_entries.DEFAULT_LOCKED),
            )
        except cast_entries.EntryError as e:
            return JSONResponse({"error": str(e)}, status_code=422)
        path = lib.entry_path(entry.slug)
        if path.exists():
            return JSONResponse({"error": f"{entry.slug} already exists: edit it instead of creating it"}, status_code=409)
        lib_index.rebuild(db, novel_id, lib)
        taken = lib_index.claims(db, novel_id, entry.names, except_slug=entry.slug)
        if taken:
            name, slug = sorted(taken.items())[0]
            return JSONResponse(
                {"error": f"{name} is already an entry: {slug}.md — add it there as an alias instead"},
                status_code=409,
            )
        digest = cast_entries.write(path, entry)
        lib_index.sync(db, novel_id, entry, digest=digest, path=path)
        db.event("library", f"entry added: {entry.term} → {entry.target or '?'}", novel_id)
        return {"ok": True, "slug": entry.slug, "sha256": digest}

    @app.get("/api/novels/{novel_id}/library/{slug}", **responds(CastEntry, refuses=(404,)))
    def library_entry_view(novel_id: int, slug: str):
        """One entry whole: its body split by section, the front matter this file does not know, and the vocabulary to edit it."""
        lib = library_of(novel_id)
        if lib is None:
            return JSONResponse({"error": "no such novel"}, status_code=404)
        try:
            path, entry, digest = lib.read(slug)
        except FileNotFoundError as e:
            return JSONResponse({"error": str(e)}, status_code=404)
        except (OSError, ValueError) as e:
            return JSONResponse({"error": f"{slug}: {e}"}, status_code=500)
        row = lib_index.get(db, novel_id, entry.slug)
        return {
            "slug": entry.slug,
            "path": str(path),
            "term": entry.term,
            "target": entry.target,
            "aliases": list(entry.aliases),
            "gender": entry.gender,
            "role": entry.role,
            "kind": entry.kind,
            "kinds": list(cast_entries.KINDS),
            "literal": entry.literal,
            "locked": list(entry.locked),
            "lockable": list(cast_entries.LOCKABLE),
            "sections": dict(cast_entries.body_slots(entry.body)),
            "words": entry.words,
            "over_budget": entry.words > cast_entries.ENTRY_WORDS,
            "entry_words": cast_entries.ENTRY_WORDS,
            "mentions": int((row and row["mentions"]) or entry.mentions),
            "first_seen": entry.first_seen,
            "last_seen": entry.last_seen,
            "body": entry.body,
            "extra": entry.extra,
            "sha256": digest,
        }

    @app.put("/api/novels/{novel_id}/library/{slug}", openapi_extra=json_body(CastEditBody), **responds(CastEdited, refuses=(404, 409)))
    def library_entry_edit(novel_id: int, slug: str, body: dict):
        """Edit one entry, `expect` naming the digest it was written against. A field a human has decided is not overwritten: that is the unlock's business."""
        lib = library_of(novel_id)
        if lib is None:
            return JSONResponse({"error": "no such novel"}, status_code=404)
        try:
            path, current, digest = lib.read(slug)
        except FileNotFoundError as e:
            return JSONResponse({"error": str(e)}, status_code=404)
        except (OSError, ValueError) as e:
            return JSONResponse({"error": f"{slug}: {e}"}, status_code=500)
        changes: dict = {}
        for key in ("target", "literal", "kind", "gender", "role", "body"):
            if key in body:
                changes[key] = str(body[key] or "")
        if "aliases" in body:
            new_aliases = tuple(str(a).strip() for a in (body.get("aliases") or ()) if str(a).strip())
            changes["aliases"] = new_aliases
        stored = db.conn.execute(
            "select count(*) n from translations t join chapters c on c.id = t.chapter_id where c.novel_id = ?",
            (novel_id,),
        ).fetchone()["n"]
        if stored and "target" in changes and changes["target"] and changes["target"] != current.target:
            return JSONResponse(
                {
                    "error": f"renaming {current.target or current.term} to {changes['target']} is a rename, "
                    "not an edit: it re-renders every final chapter that spells this name. "
                    "Use the Rename button (POST …/library/rename)."
                },
                status_code=409,
            )
        lib_index.rebuild(db, novel_id, lib)
        fresh = [a for a in changes.get("aliases", ()) if a not in current.aliases]
        taken = lib_index.claims(db, novel_id, fresh, except_slug=current.slug)
        if taken:
            name, slug = sorted(taken.items())[0]
            return JSONResponse(
                {
                    "error": f"{name} belongs to {slug}.md: an alias has to live on the entry that owns "
                    "that name, or the novel gets two spellings for one thing"
                },
                status_code=409,
            )
        if "kind" in changes:
            changes["kind"] = str(changes["kind"]).strip().lower()
        if "kind" in changes and changes["kind"] not in cast_entries.KINDS:
            return JSONResponse(
                {"error": f"kind {changes['kind']!r} is not a named thing ({', '.join(cast_entries.KINDS)})"}, status_code=422
            )
        if "slots" in body and not isinstance(body["slots"], dict):
            return JSONResponse({"error": "slots must be an object of section: text"}, status_code=422)
        if "locked" in body and not isinstance(body["locked"], list | None):
            return JSONResponse({"error": "locked must be a list of fields, or null"}, status_code=422)
        if "locked" in body:
            changes["locked"] = body["locked"]
        else:
            touched = [k for k in changes if k in cast_entries.LOCKABLE]
            if touched:
                changes["locked"] = tuple(dict.fromkeys(list(current.locked) + touched))
        if changes.get("locked") is not None:
            try:
                changes["locked"] = cast_entries.lock_fields(changes["locked"])
            except cast_entries.EntryError as e:
                return JSONResponse({"error": str(e)}, status_code=422)
        try:
            merged, new_digest = cast_entries.patch(
                path,
                expect=str(body.get("expect") or "") or digest,
                force=True,
                slots=body.get("slots") if isinstance(body.get("slots"), dict) else None,
                **changes,
            )
        except cast_entries.EntryError as e:
            return JSONResponse({"error": str(e)}, status_code=409)
        lib_index.sync(db, novel_id, merged, digest=new_digest, path=path)
        db.event(
            "library",
            f"entry edited: {merged.term} → {merged.target or '?'}" + (f" (decided: {', '.join(merged.locked)})" if merged.locked else ""),
            novel_id,
        )
        return {"ok": True, "slug": merged.slug, "sha256": new_digest, "locked": list(merged.locked)}

    # --- settings / doctor -------------------------------------------------
    _SETTINGS_KEYS = (
        "provider",
        "fix_rounds",
        "site_request_gap_s",
        "scrape_batch",
        "scrape_visit_budget_s",
        "quiet_window",
    )

    @app.get("/api/settings", **responds(Settings, parses=False))
    async def settings():
        """The settings the screen shows, and the last preflight's result."""
        provider = dict(db.setting("provider") or {})
        return {
            "provider": provider,
            "fix_rounds": db.setting("fix_rounds"),
            "site_request_gap_s": db.setting("site_request_gap_s"),
            "scrape_batch": db.setting("scrape_batch"),
            "scrape_visit_budget_s": db.setting("scrape_visit_budget_s"),
            "quiet_window": db.setting("quiet_window"),
            "preflight": db.setting("preflight"),
        }

    @app.put("/api/settings", openapi_extra=json_body(SettingsBody), **responds(Ok, refuses=(400,), parses=False))
    async def put_settings(request: Request):
        """Write back the settings the screen shows. A key this app does not have is ignored; a `quiet_window` it would not use is a 400."""
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return JSONResponse({"error": "the body must be a JSON object"}, status_code=400)
        if body.get("quiet_window") is not None:
            bad = quiet_rejected(body["quiet_window"])
            if bad:
                return JSONResponse({"error": "; ".join(bad)}, status_code=400)
        if body.get("provider") is not None:
            bad = provider_settings_rejected(body["provider"])
            if bad:
                return JSONResponse({"error": "; ".join(bad)}, status_code=400)
        changed = sorted(k for k in body if k in _SETTINGS_KEYS)
        for key in changed:
            db.set_setting(key, body[key])
        if changed:
            db.event("settings", f"updated: {', '.join(changed)}")
        return {"ok": True}

    @app.post(
        "/api/settings/preflight", **responds(Preflight, parses=False, also={409: {"model": Preflight, "description": PREFLIGHT_REFUSAL}})
    )
    def preflight():
        """Ask the configured model for a token: the answer when it is not loaded is the same body, refused with a 409."""
        res = Providers.from_settings(db.setting("provider") or {}).preflight()
        db.set_setting("preflight", res.as_dict())
        db.event("preflight", res.reason)
        return JSONResponse(res.as_dict(), status_code=200 if res.ok else 409)

    @app.get("/api/doctor", **responds(DoctorReport, parses=False))
    def doctor():
        """The doctor, run here: the findings it prints on the command line, for the panel."""
        from app.doctor import run as run_doctor

        return run_doctor(Config.from_env(), local=True, vm=vm, db=db, store=store).as_dict()

    @app.get("/api/events", **responds(list[Event]))
    async def events(
        limit: int = Query(50, description="how many events, newest first"),
        novel_id: int | None = Query(None, description="one novel's events only"),
    ):
        """The event log, newest first — the panel's activity feed and the stream's history in one shape."""
        return [dict(r) for r in db.recent_events(limit, novel_id)]

    @app.get("/api/stream", response_class=StreamingResponse, **sse("text/event-stream", STREAM_BODY))
    async def stream(request: Request, until_s: float = 300.0):
        """The event log as it happens: the newest events, then every newer one as it is written."""
        until_s = max(0.2, min(until_s, 3600.0))

        async def gen():
            last = int(db.conn.execute("select coalesce(max(id), 0) i from events").fetchone()["i"])
            deadline = time.monotonic() + until_s
            yield "retry: 3000\n\n"
            for r in reversed(list(db.conn.execute("select * from events order by id desc limit 20"))):
                yield f"data: {json.dumps(dict(r), ensure_ascii=False)}\n\n"
            while time.monotonic() < deadline:
                if await request.is_disconnected():
                    return
                rows = db.conn.execute("select * from events where id > ? order by id limit 50", (last,)).fetchall()
                for r in rows:
                    last = int(r["id"])
                    yield f"data: {json.dumps(dict(r), ensure_ascii=False)}\n\n"
                await asyncio.sleep(0.5)

        return StreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers={"cache-control": "no-cache", "x-accel-buffering": "no"},
        )

    @app.exception_handler(RequestValidationError)
    async def unusable_request(request: Request, exc: RequestValidationError) -> JSONResponse:
        # FastAPI's own 422 answers `detail`; this app answers one error shape everywhere.
        why = "; ".join(str(e.get("msg") or "unusable") for e in exc.errors()[:3])
        return JSONResponse({"error": f"the request is unusable: {why}"}, status_code=422)

    @app.exception_handler(StarletteHTTPException)
    async def refused(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        # A 405 is answered by the router, before any route or its contract: same body as every other refusal.
        return JSONResponse({"error": str(exc.detail)}, status_code=exc.status_code, headers=getattr(exc, "headers", None))

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception):
        db.event("error", f"{request.method} {request.url.path}: {type(exc).__name__}: {exc}")
        return JSONResponse({"error": type(exc).__name__}, status_code=500)

    # --- the SPA ----------------------------------------------------------
    static_dir = Path(__file__).resolve().parent.parent.parent / "static"
    if static_dir.exists():
        app.mount("/static", _no_cache(StaticFiles(directory=str(static_dir))), name="static")

    @app.get("/{path:path}", include_in_schema=False)
    async def spa(path: str = ""):
        if path.startswith("api/"):
            return JSONResponse({"error": "no such endpoint"}, status_code=404)
        if not static_dir.exists():
            return PlainTextResponse("armarium: static/ missing", status_code=404)
        return FileResponse(str(static_dir / "index.html"))

    return app
