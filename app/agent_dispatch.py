"""Run a translation role as an agent in the scraper VM."""

from __future__ import annotations

import json
import socket
import time

from app import jobs, repo, scrape_contract, translate_contract
from app.db import DB
from app.store import Store
from app.translate_contract import Job
from app.vm_client import VMClient, VMError


class NoRouter(Exception):
    """The configured model router has no address, so the guest would have nothing to open."""


class RouterNotInstalled(Exception):
    """The guest accepted the exception and its own firewall has not put it in the kernel."""


ROUTER_SETTLE_S = 20.0
ROUTER_POLL_S = 0.4

ROUTER_RETRY_S = 60.0
BOX_FULL_RETRY_S = 60.0

NO_ROUTER_INSTALLED = ("", "none", "invalid")


def router_verdict(info: object, want: str) -> tuple[str, str]:
    """`("match"|"pending"|"mismatch"|"unknown", what the box said)`, from one `healthz` body."""
    fw = (info or {}).get("firewall") if isinstance(info, dict) else None
    fw = fw if isinstance(fw, dict) else {}
    egress = fw.get("egress") if isinstance(fw.get("egress"), dict) else {}
    seen = str(egress.get("router_sha256") or "").strip().lower()
    if want and seen == want:
        return ("match", seen)
    if not fw.get("active"):
        return ("pending", str(fw.get("reason") or "the guest's firewall has not reported this boot"))
    if "router_sha256" not in egress:
        return ("unknown", "this guest image reports no digest for its own ruleset")
    if seen in NO_ROUTER_INSTALLED:
        return ("pending", "the ruleset holds no router exception")
    return ("mismatch", seen)


def router_exception(provider: dict, *, resolver=socket.getaddrinfo) -> tuple[str, list[str], int]:
    """`(host, addresses, port)` for the router the agents must reach."""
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
    """Send one assembled job to the guest and record that we did."""
    if not submit_url:
        return {"ok": False, "reason": "no submit url: the guest has nowhere to return the result"}
    role = job.role
    payload = translate_contract.dispatch_payload(
        job,
        provider=provider,
        submit_to=submit_url.rstrip("/") + translate_contract.SUBMIT_PATH,
        tools=tools,
    )

    text = json.dumps(payload, ensure_ascii=False, indent=1)
    # The path is known before the file is written, so the slot can be claimed first and the
    # file stored only once the claim exists: a full box must not litter the store on every retry.
    digest = store.digest(text.encode("utf-8"))
    path = str(store.path_for("agent_jobs", int(job.novel_id or 0), digest, "md"))
    try:
        limit = float(provider.get("agent_timeout_s") or 0) or float(translate_contract.DEFAULT_TIMEOUT_S)
    except TypeError, ValueError:
        limit = float(translate_contract.DEFAULT_TIMEOUT_S)
    try:
        room = int(provider.get("agent_concurrency") or 0)
    except TypeError, ValueError:
        room = 0
    if room <= 0:
        room = translate_contract.DEFAULT_CONCURRENCY
    # The count and the record are one transaction, so two loops never both see the last free slot.
    # The drain hold is checked in the same transaction: a loop that claimed just before an update
    # held the queue must not record a run the restart would orphan, so it waits instead.
    with db.write_transaction():
        if jobs.draining(db):
            return {
                "ok": True,
                "wait_s": BOX_FULL_RETRY_S,
                "waiting": "the queue is held by an update's drain",
            }
        busy = len(repo.runs_in_flight(db, limit))
        if busy >= room:
            return {
                "ok": True,
                "wait_s": BOX_FULL_RETRY_S,
                "waiting": f"the box is running {busy} agent run(s) of {room} allowed",
            }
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
        store.put_text("agent_jobs", int(job.novel_id or 0), text)
    except OSError as e:
        repo.finish_agent_run(db, payload["job_id"], state="refused", reason=str(e))
        db.event("agent", f"{role} job file was not stored: {e}", job.novel_id, job.chapter_id)
        return {"ok": False, "park": True, "reason": f"agent job file: {e}"}
    try:
        push_router(db, vm, provider, resolver=resolver)
        out = vm.dispatch_translate(payload)
    except NoRouter as e:
        repo.finish_agent_run(db, payload["job_id"], state="refused", reason=str(e))
        db.event("agent", f"{role}: {e}", job.novel_id, job.chapter_id)
        return {"ok": False, "reason": str(e)}
    except RouterNotInstalled as e:
        repo.finish_agent_run(db, payload["job_id"], state="refused", reason=str(e))
        db.event("agent", f"{role} waits: {e}", job.novel_id, job.chapter_id)
        return {"ok": False, "wait_s": ROUTER_RETRY_S, "reason": str(e)}
    except VMError as e:
        repo.finish_agent_run(db, payload["job_id"], state="refused", reason=e.reason)
        db.event("agent", f"{role} dispatch failed: {e.reason}", job.novel_id, job.chapter_id)
        return {"ok": False, "reason": f"agent dispatch: {e.reason}", "park": e.status == 401}
    db.event(
        "agent",
        f"{role} dispatched to the guest ({payload['job_id'][:12]}): {out.get('status') or 'accepted'}" + (f" — {note}" if note else ""),
        job.novel_id,
        job.chapter_id,
    )
    state = str(out.get("state") or "")
    if state == "refused":
        said = str(out.get("reason") or "the app refused the answer")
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
        "wait_s": BOX_FULL_RETRY_S if silent else None,
        "waiting": f"{role} run {payload['job_id'][:12]} came back {state or 'without a state'}" if silent else None,
        "status": f"{role}: dispatched ({payload['job_id'][:12]})" + (", no answer promised" if silent else ""),
        "job_id": payload["job_id"],
    }


def push_router(db: DB, vm: VMClient, provider: dict, *, resolver=socket.getaddrinfo) -> dict | None:
    """Open (or re-open) the one hole the agents need, and wait for the box to have it open."""
    host, addrs, port = router_exception(provider, resolver=resolver)
    out = vm.push_router(host, addrs, port, note=f"{provider.get('model') or ''} router".strip())
    if out.get("changed"):
        db.event("agent", f"router exception: {host} -> {', '.join(addrs)}", novel_id=None)
    seen = wait_for_router(vm, scrape_contract.router_sha256(host, addrs, port))
    if not seen:
        db.event(
            "agent",
            "the guest reports no digest for its own ruleset, so the exception could not be confirmed: "
            "rebuild it (deploy/guest/build.sh) to get the check back",
            novel_id=None,
        )
    return out


def wait_for_router(
    vm: VMClient,
    want: str,
    *,
    limit_s: float | None = None,
    poll_s: float | None = None,
    sleep=time.sleep,
    clock=time.monotonic,
) -> str:
    """Block until the guest's ruleset reports `want`, or refuse saying which unit to go look at."""
    limit = ROUTER_SETTLE_S if limit_s is None else limit_s
    step = ROUTER_POLL_S if poll_s is None else poll_s
    deadline = clock() + max(0.0, limit)
    detail = ""
    while True:
        try:
            info = vm.healthz()
        except VMError as e:
            raise RouterNotInstalled(f"the guest stopped answering while its firewall was being updated: {e.reason}") from e
        verdict, detail = router_verdict(info, want)
        if verdict == "match":
            return detail
        if verdict == "unknown":
            return ""
        if clock() >= deadline:
            break
        sleep(step)
    raise RouterNotInstalled(
        f"the guest has not installed the router exception for {want[:12]} "
        f"(its ruleset: {detail}) after {limit:.0f}s: "
        "check `systemctl status armarium-nft.path armarium-nft-reload.service` in the guest"
    )
