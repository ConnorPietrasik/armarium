"""Run a translation role as an agent in the scraper VM.

The worker owns *when*; this module owns *what goes and what comes back*. It is deliberately thin —
assemble, record, push the router exception, dispatch — because everything with a decision in it
belongs in `translate_contract`, where the mock and the real guest share one definition.

Three things here are not obvious and are the reason this file exists rather than ten lines in the
worker:

* **The job directory is stored before it is sent.** A chapter that failed two weeks ago is only
  debuggable if "what was the agent shown" is still on disk. The object store keeps it forever, and
  it costs a few hundred kilobytes.
* **The router exception is pushed as part of the dispatch, not at boot.** `llm.pietrasik.top` moves
  and the guest's firewall is made of literal addresses; a box whose agents cannot reach the router
  fails every chapter in the same, uninteresting way.
* **The job stays claimed.** A `pi` run is minutes long and the worker must not sit idle, but the
  job row goes `done` only when the result is accepted at the submit listener — so a crash mid-run
  puts the job back via `release_stale` instead of losing the chapter. That is why dispatch returns
  `{"ok": True, "requeue": True}`: the *scrape* path has the same shape for the same reason.
"""

from __future__ import annotations

import json
import socket

from app import repo, translate_contract
from app.db import DB
from app.store import Store
from app.translate_contract import Job
from app.vm_client import VMClient, VMError


class NoRouter(Exception):
    """The configured model router has no address, so the guest would have nothing to open."""


def router_exception(provider: dict, *, resolver=socket.getaddrinfo) -> tuple[str, list[str], int]:
    """`(host, addresses, port)` for the router the agents must reach.

    The app resolves the name and the guest installs numbers. A firewall that asked a resolver what
    it may reach would not be a firewall — and the guest has no resolver anyway, because its only
    DNS route is the exception this function describes.
    """
    from urllib.parse import urlparse

    base = str((provider or {}).get("base_url") or "")
    parsed = urlparse(base)
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise NoRouter(f"provider base_url {base!r} names no host")
    try:
        resolved = {str(item[4][0]) for item in resolver(host, parsed.port or 443)}
    except OSError as e:
        raise NoRouter(f"{host} does not resolve: {e}") from e
    port = int(parsed.port or 443)
    return host, sorted(resolved), port


def dispatch(
    db: DB,
    store: Store,
    vm: VMClient,
    *,
    job: Job,
    provider: dict,
    submit_url: str,
    tools: list[str],
    note: str = "",
    queue_job_id: int | None = None,
    resolver=socket.getaddrinfo,
) -> dict:
    """Send one assembled job to the guest and record that we did.

    `files`/`job_digest` come from the caller because the caller owns what the agent was shown;
    this function must not re-assemble it, or the stored job and the sent job could disagree and
    the digest check at the submit listener would be verifying nothing.
    """
    if not submit_url:
        return {"ok": False, "reason": "no submit url: the guest has nowhere to return the result"}
    role = job.role
    payload = translate_contract.dispatch_payload(
        job,
        provider=provider,
        submit_to=submit_url.rstrip("/") + translate_contract.SUBMIT_PATH,
        tools=tools,
    )

    # Stored *before* the POST, under the job id: if the guest accepts the job and then dies, the
    # directory the agent was shown is still the only answer to "what did it read".
    _, path = store.put_text(
        "agent_jobs", int(job.novel_id or 0), json.dumps(payload, ensure_ascii=False, indent=1)
    )
    repo.record_agent_dispatch(
        db,
        job_id=payload["job_id"],
        role=role,
        novel_id=job.novel_id,
        chapter_id=job.chapter_id,
        revision_id=job.revision_id,
        library_digest=job.library_digest,
        job_path=path,
        queue_job_id=queue_job_id,
    )
    try:
        push_router(db, vm, provider, resolver=resolver)
        out = vm.dispatch_translate(payload, timeout_s=float(payload["timeout_s"]))
    except NoRouter as e:
        repo.finish_agent_run(db, payload["job_id"], state="refused", reason=str(e))
        db.event("agent", f"{role}: {e}", job.novel_id, job.chapter_id)
        return {"ok": False, "reason": str(e)}
    except VMError as e:
        # The run never happened, so the row says so instead of sitting in `dispatched` forever.
        repo.finish_agent_run(db, payload["job_id"], state="refused", reason=e.reason[:400])
        db.event("agent", f"{role} dispatch failed: {e.reason}", job.novel_id, job.chapter_id)
        return {"ok": False, "reason": f"agent dispatch: {e.reason}", "park": e.status == 401}
    db.event(
        "agent",
        f"{role} dispatched to the guest ({payload['job_id'][:12]}): {out.get('status') or 'accepted'}"
        + (f" — {note}" if note else ""),
        job.novel_id,
        job.chapter_id,
    )
    # The job row is closed by the *answer*, in `agent_result`, which is why a box that says it will
    # answer gets no `requeue`: putting the row back to `ready` here is an invitation to translate the
    # same chapter twice. A box that says it accepted the job and will *not* post anything home is the
    # opposite case — a guest that is about to die — and the row has to be claimable again, with the
    # in-flight run guard in the worker as the thing that stops a second spend.
    #
    # `refused` is a third thing and it must not be folded into "no answer promised". When the box
    # posted home and the app said no, `agent_result` has already closed this queue row on purpose
    # (`_refuse` does it, with the reason: retrying a model that already produced a bad draft is a
    # second spend on the same failure). Re-queueing on the strength of `submitted: false` alone
    # reopened that row, and the in-flight guard could not stop it because the run row is `refused`,
    # not `dispatched` — so the worker claimed it again two seconds later, forever.
    state = str(out.get("state") or "")
    if state == "refused":
        said = str(out.get("reason") or "the app refused the answer")[:400]
        db.event("agent", f"{role} run refused: {said}", job.novel_id, job.chapter_id)
        return {
            "ok": False,
            "closed": True,
            "reason": said,
            "status": f"{role}: refused ({payload['job_id'][:12]}) — {said}",
            "job_id": payload["job_id"],
        }
    silent = state in ("unsubmitted", "failed") or out.get("submitted") is False
    return {
        "ok": True,
        "requeue": silent,
        "waiting": f"{role} run {payload['job_id'][:12]} came back {state or 'without a state'}"
        if silent
        else None,
        "status": f"{role}: dispatched ({payload['job_id'][:12]})"
        + (", no answer promised" if silent else ""),
        "job_id": payload["job_id"],
    }


def push_router(db: DB, vm: VMClient, provider: dict, *, resolver=socket.getaddrinfo) -> dict | None:
    """Open (or re-open) the one hole the agents need, when we are about to use it.

    Cheap and idempotent: the guest compares the digest of the decision with the one it has
    installed and does nothing when they match, so this costs one POST per dispatch.
    """
    host, addrs, port = router_exception(provider, resolver=resolver)
    out = vm.push_router(host, addrs, port, note=f"{provider.get('model') or ''} router".strip())
    if out.get("changed"):
        db.event("agent", f"router exception: {host} -> {', '.join(addrs)}", novel_id=None)
    return out
