"""UI-facing API (same port as the SPA, :8790).

Every route here re-verifies the edge key and the admins group — including the SSE
stream. /healthz is the one documented exception (it answers nothing but "alive") because
panel-do and the container healthcheck have to reach it without an edge credential.

Nothing here returns scraped HTML as HTML: scraped text is data, and the raw view is
served text/plain for exactly that reason.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from adapters import REGISTRY
from app import adapter_loop, adapters_runtime, jobs, repo
from app.api.security import EdgeGuard, GuardError
from app.db import DB
from app.library import entries as cast_entries
from app.library import export as library_export
from app.library import index as lib_index
from app.library.layout import Library, LibraryPath, root_beside
from app.library.layout import at as library_at
from app.llm import LLM, RUNTIMES, Provider
from app.pipeline import glossary
from app.store import Store
from app.vm_client import VMClient, VMError

CHUNK = 4096
# The two library files that are not one-entry-per-file, and so are edited as plain text.
LIBRARY_TEXT_FILES = ("style.md", "open-questions.md")


def create_ui_app(
    db: DB,
    store: Store,
    guard: EdgeGuard,
    vm: VMClient | None = None,
    library_root: str = "",
) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, title="armarium")
    library_base = Path(library_root) if library_root.strip() else root_beside(store.root)

    def library_of(novel_id: int) -> Library | None:
        (
            """The novel's library, created on first touch. These handlers are plain `def` because
        they read and write files: FastAPI runs them in a thread instead of blocking the loop."""
            ""
        )
        row = repo.get_novel(db, novel_id)
        if row is None:
            return None
        lib = library_at(
            library_base, novel_id, title=row["title"] or "", recorded=repo.novel_library(db, novel_id)
        )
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
        return {"ok": True, "store_free_gb": store.free_space_gb()}

    # --- library ----------------------------------------------------------

    @app.get("/api/novels")
    async def novels():
        rows = db.conn.execute("select * from novels order by id desc").fetchall()
        return [dict(r) | {"progress": repo.novel_progress(db, int(r["id"]))} for r in rows]

    @app.get("/api/novels/{novel_id}")
    async def novel(novel_id: int):
        row = repo.get_novel(db, novel_id)
        if row is None:
            return JSONResponse({"error": "no such novel"}, status_code=404)
        chapters = [dict(c) for c in repo.chapters_in_order(db, novel_id)]
        return {
            **dict(row),
            "progress": repo.novel_progress(db, novel_id),
            "chapters": chapters,
            "glossary": [dict(g) for g in repo.glossary_rows(db, novel_id)],
            "pronouns": [dict(p) for p in repo.pronoun_index(db, novel_id)],
            "events": [dict(e) for e in db.recent_events(50, novel_id)],
        }

    @app.post("/api/novels")
    def add_novel(payload: dict):
        # deliberately NOT `async def`: this asks the VM to probe a site, which takes as
        # long as the site takes. A slow `await`-free call inside an async handler blocks
        # the event loop, and the whole UI — the reading view, the queue, the SSE ticker —
        # stops for the duration. FastAPI runs a plain `def` handler in a thread.

        body = payload if isinstance(payload, dict) else {}
        url = str(body.get("url") or "").strip()
        if not url:
            return JSONResponse({"error": "url required"}, status_code=422)
        # The adapter can be named. Normally it is not needed — a site's adapter is chosen
        # by host — but the guest refuses to guess which adapter owns a URL, so a URL whose
        # host is not the production one (a fixture served on a lab network, a site reached
        # through a mirror) needs the name to be carried across the wire. It is also stored,
        # so every later dispatch names the same adapter instead of re-guessing.
        adapter_id = str(body.get("adapter_id") or "").strip() or None
        host = (urlparse(url).hostname or "").strip().lower()
        if adapter_id is None:
            known = REGISTRY.for_host(host)
            adapter_id = known.site_id if known is not None else None
        if adapter_id is None:
            # Nothing on this system can read that host. The answer is not an error message telling the
            # operator to write an adapter: the pipeline builds one (`app/adapter_loop.py`) — evidence,
            # a draft, the draft executed over its own evidence, a second model's review — and this
            # request queues that and returns now. It must not *do* it: the first step is a paced walk
            # over somebody's web server and this handler answers a browser.
            site_id = adapter_loop.site_id_for(url)
            novel_id = repo.create_novel(db, url, state="drafting", adapter_id=site_id)
            adapter_loop.enqueue_draft(db, novel_id=novel_id, url=url, site_id=site_id)
            db.event(
                "adapter",
                f"no adapter claims {host}: queued a draft as {site_id} "
                "(the novel waits for a second model to accept it)",
                novel_id=novel_id,
            )
            return {
                "novel_id": novel_id,
                "probe": None,
                "adapter": {"site_id": site_id, "state": "drafting", "host": host},
            }
        novel_id = repo.create_novel(db, url, state="probing", adapter_id=adapter_id)
        if vm is not None and body.get("dispatch", True):
            try:
                probe = vm.probe(url, adapter_id)
            except VMError as e:
                if e.status == 404 and "no adapter matches" in e.reason:
                    # The registry said yes and the guest said no: an adapter that claims the host is
                    # not loaded in the box. Reconciling that here would be a second owner of the
                    # sync, so the honest answer is "not yet" — the worker pushes adapters every pass.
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
            jobs.enqueue(db, "scrape", novel_id=novel_id, payload={"url": url, "mode": "bulk"})
            repo.set_novel_state(db, novel_id, "queued", progress="probed")
            return {
                "novel_id": novel_id,
                "probe": {k: probe.get(k) for k in ("title", "author", "chapters", "bulk_links", "warnings")},
            }
        return {"novel_id": novel_id, "probe": None, "note": "no VM configured: recorded, not probed"}

    @app.get("/api/adapters")
    def adapters():
        """What this system knows how to read, and how it learned.

        Read-only and unglamorous, but it is the page that answers the two questions the drafting
        pipeline makes live: does a site have an adapter yet, and was the one it has written by a
        model? `source` and `model` are the difference between an adapter somebody read and one that
        passed a battery, and the digests are what the guest's health is compared against.
        """
        rows = [dict(r) for r in adapters_runtime.active_rows(db)]
        loaded = {k: str(v)[:12] for k, v in REGISTRY.digests().items()}
        out = []
        for r in rows:
            site_id = str(r.get("site_id") or "")
            try:
                hosts = json.loads(r.get("hosts_json") or "[]")
            except ValueError:
                # A row whose hosts list is not JSON is worth showing rather than dropping: this page
                # is where an operator goes to find out why a site is not being read.
                hosts = [f"<unreadable: {r.get('hosts_json')!r}>"]
            out.append(
                {
                    "site_id": site_id,
                    "version": r.get("adapter_version"),
                    "state": r.get("state"),
                    "hosts": hosts,
                    "source": r.get("source"),
                    "model": r.get("model"),
                    "run": str(r.get("pi_session_id") or "")[:12],
                    "stored": bool(r.get("diff_path")),
                    "digest": loaded.get(site_id, ""),
                    "loaded_in_app": site_id in loaded,
                }
            )
        return {"adapters": out, "loaded": sorted(loaded)}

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

    @app.get("/api/translations/{translation_id}/names")
    def translation_names(translation_id: int):
        """The pinned names in this candidate, so the reading view can mark them up.

        A reader who wants to know what a sect's name *means* should not have to leave the page and
        hunt the library: the other form of the name is one click away, and this never touches the
        stored translation — the reader's choice of form is a view, not a new candidate.
        """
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
        """Point the chapter at another candidate. Nothing is ever deleted: the corrections
        story is 'move the pointer', so a bad fix round can be stepped back from."""
        t = repo.get_translation(db, translation_id)
        if t is None:
            return JSONResponse({"error": "no such translation"}, status_code=404)
        chapter = repo.get_chapter(db, int(t["chapter_id"]))
        previous = chapter["current_translation"] if chapter else None
        db.write(
            "update chapters set current_translation = ? where id = ?", (translation_id, int(t["chapter_id"]))
        )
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
        return {"counts": jobs.counts(db), "jobs": [dict(r) for r in jobs.queue(db, 200, state)]}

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

    @app.post("/api/novels/{novel_id}/read/{number}")
    async def reading_position(novel_id: int, number: int):
        # Drives queue priority: the novel you are reading keeps its boost.
        db.write("update novels set last_read_number = ? where id = ?", (number, novel_id))
        return {"ok": True}

    # --- the markdown library ---------------------------------------------
    # The cast as files a human can read and edit (DESIGN-LIBRARY.md). Every route here is human
    # authority — the caller is behind the edge key and the admins group — so writes pass
    # `force=True` and may touch a decided field. What a human *changes* becomes decided, so
    # touching a name locks that name rather than the whole file.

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
            "open_questions": (
                lib.questions_path.read_text(encoding="utf-8") if lib.questions_path.exists() else ""
            ),
        }

    @app.post("/api/novels/{novel_id}/library/export")
    def library_export_from_table(novel_id: int):
        lib = library_of(novel_id)
        if lib is None:
            return JSONResponse({"error": "no such novel"}, status_code=404)
        out = library_export.export_novel(db, lib)
        db.event(
            "library", f"exported {out['created']} + {out['updated']} entries to {out['path']}", novel_id
        )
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
                # a name written down by hand is a decision, so it starts decided
                locked=body.get("locked", cast_entries.DEFAULT_LOCKED),
            )
        except cast_entries.EntryError as e:
            return JSONResponse({"error": str(e)}, status_code=422)
        path = lib.entry_path(entry.slug)
        if path.exists():
            return JSONResponse(
                {"error": f"{entry.slug} already exists: edit it instead of creating it"}, status_code=409
            )
        # 青云门 and 青云宗 are one sect with two surface forms, not two entries: a second file
        # means two mention counts and, in the book itself, two English names for one thing — which
        # is the exact complaint this whole subsystem exists to answer.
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

    # Registered after the literal /library/export and /library/text routes on purpose: Starlette
    # matches in registration order, so a literal that comes second would be swallowed by {slug}.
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
        """A human edit. It locks what it touches unless the caller says otherwise, because the
        whole point of the file is that a decision outranks the next model's opinion. `expect` is
        the digest the caller read: if the librarian changed the file in between, this is a 409
        rather than a quiet overwrite."""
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
            # What you change becomes decided, and nothing else does: editing a gender settles the
            # gender, not the aliases nobody argued about.
            touched = [k for k in changes if k in cast_entries.LOCKABLE]
            if touched:
                changes["locked"] = tuple(dict.fromkeys(list(current.locked) + touched))
        if changes.get("locked") is not None:
            try:
                changes["locked"] = cast_entries.lock_fields(changes["locked"])
            except cast_entries.EntryError as e:
                return JSONResponse({"error": str(e)}, status_code=422)
        try:
            # force: this route is reachable only behind the edge key and the admins group, so the
            # caller is the owner, and the owner outranks a lock the owner set. Agents never get
            # here — they run in the VM and return a patch this app applies or refuses. Sections go
            # through the same replacement an agent's write does, so both mean "replace this
            # heading", never "append another paragraph".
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
            f"entry edited: {merged.term} → {merged.target or '?'}"
            + (f" (decided: {', '.join(merged.locked)})" if merged.locked else ""),
            novel_id,
        )
        return {"ok": True, "slug": merged.slug, "sha256": new_digest, "locked": list(merged.locked)}

    # --- glossary ---------------------------------------------------------

    @app.post("/api/novels/{novel_id}/glossary")
    async def edit_glossary(novel_id: int, request: Request):
        body = await request.json()
        term = str(body.get("term") or "")
        if not term:
            return JSONResponse({"error": "term required"}, status_code=422)
        gid = repo.upsert_glossary(
            db,
            novel_id,
            term,
            target=body.get("target"),
            aliases=body.get("aliases"),
            gender=body.get("gender"),
            role=body.get("role"),
            notes=body.get("notes"),
            source="user",
            locked=body.get("locked"),
        )
        return {"ok": True, "glossary_id": gid}

    @app.post("/api/novels/{novel_id}/glossary/rename")
    async def rename(novel_id: int, request: Request):
        body = await request.json()
        term, new = str(body.get("term") or ""), str(body.get("target") or "")
        if not term or not new:
            return JSONResponse({"error": "term and target required"}, status_code=422)
        return glossary.rename_everywhere(
            db, store, novel_id, term, new, requeue=bool(body.get("requeue", True))
        )

    # --- settings / allowlist / doctor ------------------------------------
    _SETTINGS_KEYS = (
        "provider",
        "fix_rounds",
        "politeness_tier",
        "context_chars",
        "translate_chunk_words",
        "site_request_gap_s",
        "scrape_batch",
        "scrape_visit_budget_s",
    )

    @app.get("/api/settings")
    async def settings():
        provider = dict(db.setting("provider") or {})
        # The value never lives in the DB; report which env var holds it.
        return {
            "provider": provider,
            "fix_rounds": db.setting("fix_rounds"),
            "politeness_tier": db.setting("politeness_tier"),
            "site_request_gap_s": db.setting("site_request_gap_s"),
            "scrape_batch": db.setting("scrape_batch"),
            # A visit's wall-clock share: the guest stops at this, so a bounded book arrives as a queue
            # of polite visits rather than one call the app stops believing in.
            "scrape_visit_budget_s": db.setting("scrape_visit_budget_s"),
            "context_chars": db.setting("context_chars"),
            "translate_chunk_words": db.setting("translate_chunk_words"),
            "preflight": db.setting("preflight"),
        }

    @app.put("/api/settings")
    async def put_settings(request: Request):
        body = await request.json()
        if "provider" in body:
            # The runtime is the one provider field with a consequence outside the router: `pi`
            # means the roles run in the scraper VM, so an empty string or "agent" in the box must
            # not silently mean "chat" and leave the operator believing agents are translating.
            want = str((body["provider"] or {}).get("runtime") or "").strip().lower()
            if want and want not in RUNTIMES:
                return JSONResponse(
                    {"error": f"runtime must be one of {', '.join(RUNTIMES)}"}, status_code=422
                )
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

    @app.get("/api/allowlist")
    async def allowlist():
        return [dict(r) for r in repo.allowlist_rows(db)]

    @app.post("/api/allowlist")
    def allowlist_add(payload: dict):
        body = payload if isinstance(payload, dict) else {}
        domain = str(body.get("domain") or "")
        if not domain:
            return JSONResponse({"error": "domain required"}, status_code=422)
        added = repo.allowlist_add(db, domain, str(body.get("note") or ""))
        pushed = None
        if vm is not None:
            try:
                pushed = vm.push_allowlist(
                    [str(r["domain"]) for r in repo.allowlist_rows(db)], note=f"ui add {domain}"
                )
            except VMError as e:
                return JSONResponse({"added": added, "push_error": e.reason}, status_code=502)
        return {"added": added, "pushed": pushed}

    @app.delete("/api/allowlist")
    def allowlist_remove(domain: str):
        removed = repo.allowlist_remove(db, domain)
        pushed = None
        if vm is not None:
            try:
                pushed = vm.push_allowlist(
                    [str(r["domain"]) for r in repo.allowlist_rows(db)], note=f"ui remove {domain}"
                )
            except VMError as e:
                return JSONResponse({"removed": removed, "push_error": e.reason}, status_code=502)
        return {"removed": removed, "pushed": pushed}

    @app.get("/api/doctor")
    def doctor():
        # sync for the same reason as add_novel: the doctor reaches the VM, the model
        # router and the filesystem, and it is the slowest thing in the app
        from app.doctor import run as run_doctor
        from app.env import Config

        return run_doctor(Config.from_env(), local=True, vm=vm, db=db, store=store).as_dict()

    @app.get("/api/events")
    async def events(limit: int = 50, novel_id: int | None = None):
        return [dict(r) for r in db.recent_events(limit, novel_id)]

    @app.get("/api/stream")
    async def stream(request: Request, until_s: float = 300.0):
        """SSE progress. The guard runs on this route too — an SSE stream that skipped it
        would be an unauthenticated live view of the whole system. Traefik needs
        flushInterval and no response timeout for this route.

        The stream ends on its own after `until_s` (default 5 min): clients reconnect on
        the `retry:` interval, and a bounded stream is the only way this terminates
        cleanly when a proxy or a test client goes quiet.
        """
        until_s = max(0.2, min(until_s, 3600.0))

        async def gen():
            last = int(db.conn.execute("select coalesce(max(id), 0) i from events").fetchone()["i"])
            deadline = time.monotonic() + until_s
            yield "retry: 3000\n\n"
            # Replay what just happened first: a reconnecting reader sees the progress it
            # missed instead of a blank panel until the next event lands.
            for r in reversed(list(db.conn.execute("select * from events order by id desc limit 20"))):
                yield f"data: {json.dumps(dict(r), ensure_ascii=False)}\n\n"
            while time.monotonic() < deadline:
                if await request.is_disconnected():
                    return
                rows = db.conn.execute(
                    "select * from events where id > ? order by id limit 50", (last,)
                ).fetchall()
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
    # Same origin as the API, so the guard above covers the shell too, and there is no
    # second host name to route. Client-side routes live in the hash, so the only file
    # the server ever sends here is index.html.
    static_dir = Path(__file__).resolve().parent.parent.parent / "static"
    if static_dir.exists():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    @app.get("/{path:path}", include_in_schema=False)
    async def spa(path: str = ""):
        if path.startswith("api/"):
            return JSONResponse({"error": "no such endpoint"}, status_code=404)
        if not static_dir.exists():
            return PlainTextResponse("armarium: static/ missing", status_code=404)
        return FileResponse(str(static_dir / "index.html"))

    return app
