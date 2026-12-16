"""UI-facing API (same port as the SPA, :8790)."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders

from adapters import REGISTRY
from adapters.registry import sha256
from app import adapter_loop, adapters_runtime, jobs, purge, repo, scrape_contract
from app import worker as worker_mod
from app.api.security import EdgeGuard, GuardError
from app.db import DB
from app.env import Config
from app.library import entries as cast_entries
from app.library import index as lib_index
from app.library import reconcile as library_reconcile
from app.library import rename as library_rename
from app.library.layout import Library, LibraryPath, root_beside
from app.library.layout import at as library_at
from app.llm import LLM, Provider
from app.pipeline import anomaly
from app.quiet import QuietWindow
from app.quiet import rejected as quiet_rejected
from app.store import Store
from app.vm_client import VMClient, VMError

LIBRARY_TEXT_FILES = ("style.md", "open-questions.md")
ARTIFACT_MAX_CHARS = 400_000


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
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, title="armarium")
    library_base = Path(library_root) if library_root.strip() else root_beside(store.root)
    cfg = Config.from_env()
    expect = loop_counts if loop_counts is not None else cfg.loop_counts()

    # This process's registry starts empty, so load what the table says is active: a novel added
    # after a UI restart must find the installed adapter, not queue a second model round.
    def _reload_adapters() -> None:
        try:
            adapters_runtime.materialize(db, store, cfg.adapter_dir, REGISTRY, write=False)
        except Exception as e:
            # One unreadable adapter file is the doctor's finding to make, not a reason for the panel
            # not to come up.
            db.event("adapter", f"the installed adapters could not be loaded here: {type(e).__name__}: {e}")

    _reload_adapters()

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

    @app.get("/healthz")
    async def healthz():
        return {"ok": True, "store_free_gb": store.free_space_gb(), **worker_state()}

    # --- library ----------------------------------------------------------

    @app.get("/api/novels")
    async def novels(archived: str = "no"):
        want = str(archived or "").strip().lower() in ("1", "true", "yes", "only")
        rows = db.conn.execute("select * from novels where archived = ? order by id desc", (1 if want else 0,)).fetchall()
        return [
            {
                **dict(r),
                "progress": repo.novel_progress(db, int(r["id"])),
                "new_chapters": repo.new_chapters(db, int(r["id"])),
                "alert": anomaly.classify(r["error"]),
            }
            for r in rows
        ]

    @app.get("/api/novels/{novel_id}")
    async def novel(novel_id: int):
        row = repo.get_novel(db, novel_id)
        if row is None:
            return JSONResponse({"error": "no such novel"}, status_code=404)
        chapters = [dict(c) for c in repo.chapters_in_order(db, novel_id)]
        return {
            **dict(row),
            "progress": repo.novel_progress(db, novel_id),
            "alert": anomaly.classify(row["error"]),
            "chapters": chapters,
            "events": [dict(e) for e in db.recent_events(50, novel_id)],
        }

    @app.post("/api/novels")
    def add_novel(payload: dict):

        body = payload if isinstance(payload, dict) else {}
        url = str(body.get("url") or "").strip()
        if not url:
            return JSONResponse({"error": "url required"}, status_code=422)
        adapter_id = str(body.get("adapter_id") or "").strip() or None
        host = (urlparse(url).hostname or "").strip().lower()
        if adapter_id is not None:
            named = repo.adapter_row(db, adapter_id)
            if named is not None and str(named["state"]) != "active":
                return _closed_adapter(named)
        if adapter_id is None:
            known = REGISTRY.for_host(host)
            row = repo.adapter_row(db, known.site_id) if known is not None else repo.adapter_for_host(db, host)
            if row is not None and str(row["state"]) != "active":
                return _closed_adapter(row)
            if row is not None:
                adapter_id = str(row["site_id"])
            elif known is not None:
                adapter_id = known.site_id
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
        if vm is not None and body.get("dispatch", True):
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

    @app.get("/api/adapters")
    def adapters():
        """Every site this system can read: the one adapter it runs for it, and what holds it."""
        loaded = {str(k): str(v) for k, v in REGISTRY.digests().items()}
        out = []
        for row in adapters_runtime.active_rows(db):
            site_id = str(row["site_id"])
            path = str(row["diff_path"] or "")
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
                    "digest": _adapter_digest(store, path),
                    "stored": bool(path),
                    "novels": repo.novels_on_adapter(db, site_id),
                    "loaded_in_app": site_id in loaded,
                }
            )
        return {"adapters": out, "loaded": sorted(loaded)}

    @app.get("/api/adapters/{site_id}/source", response_class=PlainTextResponse)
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
            return PlainTextResponse(f"{path}: {e}", status_code=500)
        if len(text) > ARTIFACT_MAX_CHARS:
            text = text[:ARTIFACT_MAX_CHARS] + f"\n\n[... {len(text) - ARTIFACT_MAX_CHARS} characters not shown]"
        return PlainTextResponse(text)

    @app.post("/api/adapters/{site_id}/quarantine")
    def adapter_quarantine(site_id: str, payload: dict | None = None):
        """Take it out of service. The guest keeps its copy; nothing is dispatched for the site again."""
        body = payload if isinstance(payload, dict) else {}
        if repo.adapter_row(db, site_id) is None:
            return JSONResponse({"error": f"{site_id} has no adapter installed"}, status_code=404)
        out = adapters_runtime.quarantine(db, site_id, str(body.get("reason") or "").strip() or "no reason given")
        _reload_adapters()
        return {
            **out,
            "note": "nothing is dispatched for this site until an adapter is installed for it again",
        }

    # --- chapters / reading ----------------------------------------------

    @app.get("/api/chapters/{chapter_id}")
    async def chapter(chapter_id: int):
        row = repo.get_chapter(db, chapter_id)
        if row is None:
            return JSONResponse({"error": "no such chapter"}, status_code=404)
        rev = repo.get_revision(db, int(row["current_revision"])) if row["current_revision"] else None
        out = dict(row) | {"revision": dict(rev) if rev else None}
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

    @app.get("/api/chapters/{chapter_id}/runs")
    def chapter_runs(chapter_id: int):
        if repo.get_chapter(db, chapter_id) is None:
            return JSONResponse({"error": "no such chapter"}, status_code=404)
        runs = repo.chapter_agent_runs(db, chapter_id)
        for r in runs:
            r["artifacts"] = _run_artifacts(r, store.root)
        return {"chapter_id": chapter_id, "runs": runs}

    @app.get("/api/agent-runs/{job_id}/artifact", response_class=PlainTextResponse)
    def agent_run_artifact(job_id: str, name: str):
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
            return PlainTextResponse(f"{wanted['path']}: {e}", status_code=500)
        if len(text) > ARTIFACT_MAX_CHARS:
            text = text[:ARTIFACT_MAX_CHARS] + f"\n\n[... {len(text) - ARTIFACT_MAX_CHARS} characters not shown]"
        return PlainTextResponse(text)

    @app.get("/api/translations/{translation_id}/names")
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

    @app.get("/api/translations/{translation_id}", response_class=PlainTextResponse)
    async def translation_text(translation_id: int):
        t = repo.get_translation(db, translation_id)
        if t is None:
            return PlainTextResponse("no such translation", status_code=404)
        return PlainTextResponse(store.text_of(t["target_path"]))

    @app.post("/api/translations/{translation_id}/current")
    async def make_current(translation_id: int):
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

    @app.get("/api/chapters/{chapter_id}/raw", response_class=PlainTextResponse)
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
            return PlainTextResponse(f"unreadable: {e}", status_code=500)
        return PlainTextResponse(data.decode("utf-8", "replace"))

    @app.get("/api/novels/{novel_id}/notes")
    async def cultural_notes(novel_id: int):
        rows = db.conn.execute(
            "select a.kind, a.span_start, a.note, c.number chapter, t.id translation_id from annotations a "
            "join translations t on t.id = a.translation_id join chapters c on c.id = t.chapter_id "
            "where c.novel_id = ? order by (c.number is null), c.number, a.span_start",
            (novel_id,),
        )
        return [dict(r) for r in rows]

    # --- operations -------------------------------------------------------

    @app.get("/api/queue")
    async def queue(state: str | None = None):
        return {
            "counts": jobs.counts(db),
            "jobs": [dict(r) for r in jobs.queue(db, 200, state)],
            "sites": repo.site_pace_report(
                db,
                gap_s=int(db.setting("site_request_gap_s") or 0),
                quiet=QuietWindow.from_settings(db.setting("quiet_window")),
            ),
            **worker_state(),
        }

    @app.post("/api/chapters/{chapter_id}/retry")
    async def retry(chapter_id: int):
        row = repo.get_chapter(db, chapter_id)
        if row is None:
            return JSONResponse({"error": "no such chapter"}, status_code=404)
        repo.set_chapter_state(db, chapter_id, "extracted")
        jobs.enqueue(db, "translate", novel_id=row["novel_id"], chapter_id=chapter_id)
        return {"ok": True}

    @app.post("/api/novels/{novel_id}/resume")
    async def resume(novel_id: int):
        repo.set_novel_state(db, novel_id, "scraping")
        n = jobs.requeue_failed(db, novel_id=novel_id)
        db.event("resume", f"re-queued {n} job(s)", novel_id=novel_id)
        return {"ok": True, "requeued": n}

    @app.post("/api/novels/{novel_id}/archive")
    async def archive(novel_id: int, payload: dict | None = None):
        """Take it off the shelf. A flag, three consequences, and nothing deleted."""
        body = payload if isinstance(payload, dict) else {}
        want = bool(body.get("archived", True))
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

    @app.get("/api/novels/{novel_id}/space")
    def space(novel_id: int):
        try:
            return purge.space(db, store, novel_id, library_base=library_base)
        except purge.PurgeError as e:
            return JSONResponse({"error": e.message}, status_code=e.status)

    @app.delete("/api/novels/{novel_id}")
    def purge_route(novel_id: int):
        """The one route that destroys stored bytes, and the reason `app/purge.py` exists."""
        try:
            out = purge.purge_novel(db, store, novel_id, library_base=library_base)
        except purge.PurgeError as e:
            return JSONResponse({"error": e.message}, status_code=e.status)
        return out.as_dict()

    @app.post("/api/novels/{novel_id}/read/{number}")
    async def reading_position(novel_id: int, number: int):
        db.write("update novels set last_read_number = ? where id = ?", (number, novel_id))
        return {"ok": True}

    @app.post("/api/novels/{novel_id}/seen")
    async def seen(novel_id: int):
        """Opening a novel is looking at its shelf: the badge counts what arrived after this."""
        if repo.get_novel(db, novel_id) is None:
            return JSONResponse({"error": "no such novel"}, status_code=404)
        return {"ok": True, "seen_chapter_id": repo.mark_seen(db, novel_id)}

    # --- the markdown library ---------------------------------------------

    @app.get("/api/novels/{novel_id}/library")
    def library_view(novel_id: int):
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

    @app.post("/api/novels/{novel_id}/library/rebuild")
    def library_rebuild_index(novel_id: int):
        lib = library_of(novel_id)
        if lib is None:
            return JSONResponse({"error": "no such novel"}, status_code=404)
        out = library_reconcile.rebuild_novel(db, lib)
        db.event("library", f"index rebuilt: {out['entries']} entries from {out['path']}", novel_id)
        return out

    @app.post("/api/novels/{novel_id}/library/rename")
    def library_name_rename(novel_id: int, body: dict):
        """ "I hate this name": change the spelling and carry it through the book."""
        lib = library_of(novel_id)
        if lib is None:
            return JSONResponse({"error": "no such novel"}, status_code=404)
        slug, target = str(body.get("slug") or ""), str(body.get("target") or "")
        if not slug or not target:
            return JSONResponse({"error": "slug and target required"}, status_code=422)
        out = library_rename.rename_target(db, store, lib, slug, target, requeue=bool(body.get("requeue", True)))
        if not out.get("ok"):
            return JSONResponse({"error": out.get("reason") or "rename failed"}, status_code=409)
        return out

    @app.put("/api/novels/{novel_id}/library/text")
    def library_text_edit(novel_id: int, body: dict):
        """style.md and open-questions.md, the two library files that are not one entry each."""
        lib = library_of(novel_id)
        if lib is None:
            return JSONResponse({"error": "no such novel"}, status_code=404)
        name = str(body.get("name") or "")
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
        except LibraryPath as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        except OSError as e:
            return JSONResponse({"error": str(e)}, status_code=500)
        db.event("library", f"{name} edited", novel_id)
        return {"ok": True, "path": name}

    @app.post("/api/novels/{novel_id}/library")
    def library_create(novel_id: int, body: dict):
        lib = library_of(novel_id)
        if lib is None:
            return JSONResponse({"error": "no such novel"}, status_code=404)
        term = str(body.get("term") or "").strip()
        if not term:
            return JSONResponse({"error": "a new entry needs a term"}, status_code=422)
        try:
            entry = cast_entries.Entry(
                term=term,
                kind=str(body.get("kind") or cast_entries.DEFAULT_KIND),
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

    @app.get("/api/novels/{novel_id}/library/{slug}")
    def library_entry_view(novel_id: int, slug: str):
        lib = library_of(novel_id)
        if lib is None:
            return JSONResponse({"error": "no such novel"}, status_code=404)
        try:
            path, entry, digest = lib.read(slug)
        except FileNotFoundError as e:
            return JSONResponse({"error": str(e)}, status_code=404)
        except (OSError, ValueError) as e:
            return JSONResponse({"error": f"{slug}: {e}"}, status_code=422)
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

    @app.put("/api/novels/{novel_id}/library/{slug}")
    def library_entry_edit(novel_id: int, slug: str, body: dict):
        lib = library_of(novel_id)
        if lib is None:
            return JSONResponse({"error": "no such novel"}, status_code=404)
        try:
            path, current, digest = lib.read(slug)
        except FileNotFoundError as e:
            return JSONResponse({"error": str(e)}, status_code=404)
        except (OSError, ValueError) as e:
            return JSONResponse({"error": f"{slug}: {e}"}, status_code=422)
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
        if "slots" in body and not isinstance(body["slots"], dict):
            return JSONResponse({"error": "slots must be an object of section: text"}, status_code=422)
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

    @app.get("/api/settings")
    async def settings():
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

    @app.put("/api/settings")
    async def put_settings(request: Request):
        body = await request.json()
        if "quiet_window" in body:
            bad = quiet_rejected(body["quiet_window"])
            if bad:
                return JSONResponse({"error": "; ".join(bad)}, status_code=400)
        for key in _SETTINGS_KEYS:
            if key in body:
                db.set_setting(key, body[key])
        db.event(
            "settings",
            f"updated: {', '.join(sorted(k for k in body if k in _SETTINGS_KEYS))}",
        )
        return {"ok": True}

    @app.post("/api/settings/preflight")
    def preflight():
        provider = Provider.from_settings(db.setting("provider") or {})
        llm = LLM(provider)
        res = llm.preflight()
        db.set_setting("preflight", res.as_dict())
        db.event("preflight", res.reason)
        return JSONResponse(res.as_dict(), status_code=200 if res.ok else 409)

    @app.get("/api/doctor")
    def doctor():
        from app.doctor import run as run_doctor

        return run_doctor(Config.from_env(), local=True, vm=vm, db=db, store=store).as_dict()

    @app.get("/api/events")
    async def events(limit: int = 50, novel_id: int | None = None):
        return [dict(r) for r in db.recent_events(limit, novel_id)]

    @app.get("/api/stream")
    async def stream(request: Request, until_s: float = 300.0):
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
