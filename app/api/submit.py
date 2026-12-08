"""The internal submit listener (VM -> app).

A second listener on its own port which the Traefik service URL never points at — that is
how the invariant "no router may claim the internal namespace" is upheld, and `make
doctor` fails if a Traefik rule ever does. Authentication is the machine token in both
directions, constant-time, and it grants nothing else: no model access, no panel access,
no UI routes.
"""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app import agent_result, repo, translate_contract
from app.api.security import bearer, token_ok
from app.db import DB
from app.ingest import IngestError, ScrapePayload
from app.ingest import apply as apply_payload
from app.store import Store
from app.translate_contract import Contract


def create_submit_app(db: DB, store: Store, submit_token: str, vm=None) -> FastAPI:
    """`vm` is the scraper VM client, and the adapter pipeline is why it is here.

    A drafted adapter has to be executed by the *guest* as well as by the app before anyone believes
    it, and that decision is made when the answer arrives. A listener built without a client still
    works: the app-side check runs and the missing second opinion is written into the findings.
    """
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, title="armarium-submit")

    def guarded(request: Request) -> JSONResponse | None:
        if not submit_token:
            return JSONResponse(
                {"error": "submit listener disabled (no ARMARIUM_SUBMIT_TOKEN)"}, status_code=403
            )
        if not token_ok(bearer(request.headers.get("authorization")), submit_token):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return None

    @app.get("/machine/healthz")
    async def healthz(request: Request):
        if bad := guarded(request):
            return bad
        return {
            "ok": True,
            "domains": len(repo.allowlist_rows(db)),
            "queue": db.conn.execute("select count(*) n from jobs where state = 'ready'").fetchone()["n"],
        }

    @app.post("/machine/scrape")
    async def scrape(request: Request):
        if bad := guarded(request):
            return bad
        try:
            data = await request.json()
            payload = ScrapePayload.from_json(data)
            summary = apply_payload(db, store, payload)
        except IngestError as e:
            # Rejected payloads get an event row too. The guest only logs a status code, so without
            # this a novel that never fills up has one number and no sentence anywhere in the system.
            db.event("submit", f"rejected: {e}", novel_id=payload.novel_id if "payload" in dir() else None)
            return JSONResponse({"error": str(e)}, status_code=422)
        except Exception as e:  # never a stack trace over the wire, always an event row
            db.event("submit", f"rejected: {type(e).__name__}: {e}")
            return JSONResponse({"error": f"{type(e).__name__}: {e}"}, status_code=500)
        return summary

    # An agent's answer arrives at the same listener as a scrape's, for the same reason: the guest
    # talks to exactly one address, and that address is not routed by Traefik.
    @app.post(translate_contract.SUBMIT_PATH)
    async def translate(request: Request):
        if bad := guarded(request):
            return bad
        try:
            data = await request.json()
        except Exception as e:  # a body that is not JSON is a 422, not a traceback
            return JSONResponse({"error": f"not JSON: {type(e).__name__}"}, status_code=422)
        try:
            out = agent_result.accept(db, store, data, vm=vm)
        except Contract as e:
            return JSONResponse({"error": str(e)}, status_code=422)
        except Exception as e:  # never a stack trace over the wire, always an event row
            db.event("agent", f"result could not be applied: {type(e).__name__}: {e}")
            return JSONResponse({"error": f"{type(e).__name__}: {e}"}, status_code=500)
        return JSONResponse(out, status_code=200 if out.get("ok") else 422)

    @app.post("/machine/events")
    async def events(request: Request):
        if bad := guarded(request):
            return bad
        data = await request.json()
        db.event(
            str(data.get("type") or "guest"),
            str(data.get("message") or ""),
            data.get("novel_id"),
            data.get("chapter_id"),
        )
        return {"ok": True}

    return app
