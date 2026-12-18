"""What the app does with an adapter draft, and with a review of one."""

from __future__ import annotations

import json
import time

from app import adapter_loop, jobs, repo, translate_contract
from app.db import DB
from app.store import Store
from app.vm_client import VMClient

DRAFT_KIND = adapter_loop.DRAFT_KIND


def apply_draft(
    db: DB,
    store: Store,
    vm: VMClient | None,
    result: dict,
    stored,
    job,
    readback,
    usage: dict,
    events_path: str,
    sleep: object = time.sleep,
) -> dict:
    """A drafted adapter: run it, then route it — to review, back for another attempt, or to a stop."""
    novel_id = int(result["novel_id"] or 0) or 0
    queue_id = int(stored["queue_job_id"] or 0) if stored["queue_job_id"] is not None else 0
    queue = jobs.row(db, queue_id) if queue_id else None
    payload = dict((queue or {}).get("payload") or {})
    site_id = str(payload.get("site_id") or "")
    url = str(payload.get("url") or "")
    round_ = int(payload.get("round") or 1)

    source = str(readback.files.get(translate_contract.ADAPTER_OUT) or "")
    report = str(readback.files.get(translate_contract.ADAPTER_REPORT) or "")
    if not site_id or not url:
        return _refuse(
            db,
            result,
            stored,
            ["the drafting job this answer belongs to has no site or url"],
            events_path,
            usage,
        )

    try:
        evidence = json.loads(store.text_of(str(payload.get("evidence") or "")))
    except (OSError, ValueError) as e:
        return _refuse(
            db,
            result,
            stored,
            [f"the evidence this draft was to be written against is unreadable ({e})"],
            events_path,
            usage,
        )

    checks, evidence_path, graded_evidence = adapter_loop.grade(
        db,
        store,
        vm,
        site_id=site_id,
        source=source,
        url=url,
        novel_id=novel_id,
        evidence=evidence,
        evidence_path=str(payload.get("evidence") or ""),
        sleep=sleep,
    )
    blocking = list(checks.get("blocking") or [])
    _, draft_path = store.put_text(
        DRAFT_KIND,
        novel_id,
        json.dumps(
            {
                "round": round_,
                "site_id": site_id,
                "url": url,
                "source": source,
                "report": report,
                "evidence": evidence_path or str(payload.get("evidence") or ""),
                "check": checks.get("path"),
                "job_id": str(result["job_id"]),
                "model": _model_for(db, "adapter_drafter"),
                "usage": usage,
            },
            ensure_ascii=False,
        ),
        ext="json",
    )

    rounds = adapter_loop.rounds_allowed(db)
    if checks.get("unavailable"):
        # Nobody ran it, so nothing about the draft is known. A redraft would spend a model round
        # answering an infrastructure failure the drafter cannot act on.
        reason = (
            "nothing graded this draft: the guest did not run it, so there is no verdict to answer. "
            "Bring the guest back and add this URL again — the draft is in the store, but a draft nobody "
            "ran is not one this system will activate"
        )
        adapter_loop.park(db, novel_id, rounds=round_, findings=blocking, site_id=site_id, reason=reason)
        nxt = "parked"
    elif not checks.get("graded", True):
        reason = (
            f"stopped on evidence too thin to grade: {checks.get('evidence_pages') or 0} page(s) — "
            "check the site answers, then queue the draft again"
        )
        adapter_loop.park(db, novel_id, rounds=rounds, findings=blocking, site_id=site_id, reason=reason)
        nxt = "parked"
    elif checks.get("ok"):
        adapter_loop.enqueue_review(
            db,
            novel_id=novel_id,
            url=url,
            site_id=site_id,
            draft_path=draft_path,
            check_path=str(checks.get("path") or ""),
            round_=round_,
        )
        nxt = "review"
    elif round_ >= rounds:
        adapter_loop.park(db, novel_id, rounds=round_, findings=blocking, site_id=site_id, reason="rounds exhausted")
        nxt = "parked"
    else:
        queued = adapter_loop.enqueue_draft(
            db,
            novel_id=novel_id,
            url=url,
            site_id=site_id,
            round_=round_ + 1,
            evidence_path=str(evidence_path or payload.get("evidence") or ""),
            findings=blocking,
            prior_draft=draft_path,
            render=adapter_loop.wants_render(blocking, graded_evidence),
        )
        nxt = "redraft" if queued is not None else "no redraft: the site is out of service"

    said = f"round {round_}: " + ("checks passed" if checks.get("ok") else f"{len(blocking)} blocking finding(s)") + f" -> {nxt}"
    _close(db, stored, queue_id, ok=True)
    repo.finish_agent_run(
        db,
        str(result["job_id"]),
        state="done",
        reason=said,
        events_path=events_path,
        files=sorted(readback.files),
        usage=usage,
    )
    db.event(
        "adapter",
        f"{site_id} round {round_}: {said}" + (f" — {blocking[0]['kind']}: {blocking[0]['detail']}" if blocking else ""),
        novel_id=novel_id,
    )
    return {
        "ok": True,
        "job_id": result["job_id"],
        "site_id": site_id,
        "round": round_,
        "check_ok": bool(checks.get("ok")),
        "blocking": len(blocking),
        "findings": [dict(f) for f in (checks.get("findings") or [])],
        "next": nxt,
    }


def apply_review(
    db: DB,
    store: Store,
    vm: VMClient | None,
    result: dict,
    stored,
    job,
    readback,
    usage: dict,
    events_path: str,
) -> dict:
    """A review of a draft: block it back to the drafter, or accept it and put it to work."""
    novel_id = int(result["novel_id"] or 0) or 0
    queue_id = int(stored["queue_job_id"] or 0) if stored["queue_job_id"] is not None else 0
    queue = jobs.row(db, queue_id) if queue_id else None
    payload = dict((queue or {}).get("payload") or {})
    site_id = str(payload.get("site_id") or "")
    url = str(payload.get("url") or "")
    round_ = int(payload.get("round") or 1)

    text = str(readback.files.get("findings.md") or "")
    parsed = translate_contract.parse_findings(text)
    blocking = [f for f in parsed if f["severity"] == "blocking"]
    draft = _draft_of(db, store, payload)
    if not draft.get("source"):
        return _refuse(
            db,
            result,
            stored,
            ["the review answers a draft that is no longer in the store"],
            events_path,
            usage,
        )
    checks = _read(store, str(payload.get("check") or ""))

    added = [
        {
            "kind": str(f.get("unknown_kind") or f.get("kind") or "other"),
            "detail": f"[reviewer] {f.get('detail')}" + (f" ({f.get('paragraph')})" if f.get("paragraph") else ""),
            "blocking": True,
        }
        for f in blocking
    ]
    all_blocking = list(checks.get("blocking") or []) + added
    rounds = adapter_loop.rounds_allowed(db)

    if not all_blocking and not checks.get("graded", True):
        reason = (
            f"stopped on evidence too thin to grade: {checks.get('evidence_pages') or 0} page(s); "
            "a clean review of an ungraded draft is not evidence that this adapter works"
        )
        adapter_loop.park(db, novel_id, rounds=rounds, findings=all_blocking, site_id=site_id, reason=reason)
        nxt = "parked"
    elif not all_blocking:
        out = adapter_loop.activate(
            db,
            store,
            vm,
            novel_id=novel_id,
            url=url,
            site_id=site_id,
            source=str(draft["source"]),
            checks=checks or {},
            drafted_by=str(draft.get("job_id") or ""),
            drafted_model=str(draft.get("model") or ""),
        )
        nxt = "active" if out.get("ok") else "failed"
    elif round_ >= rounds:
        adapter_loop.park(db, novel_id, rounds=round_, findings=all_blocking, site_id=site_id)
        nxt = "parked"
    else:
        queued = adapter_loop.enqueue_draft(
            db,
            novel_id=novel_id,
            url=url,
            site_id=site_id,
            round_=round_ + 1,
            evidence_path=str(draft.get("evidence") or ""),
            findings=all_blocking,
            prior_draft=str(payload.get("draft") or ""),
            render=adapter_loop.wants_render(all_blocking, _evidence_of(store, draft)),
        )
        nxt = "redraft" if queued is not None else "no redraft: the site is out of service"

    said = (
        f"review of {site_id} round {round_}: {len(blocking)} blocking reviewer finding(s)"
        + (f", {len(checks.get('blocking') or [])} still from the checks" if checks else "")
        + f" -> {nxt}"
    )
    _close(db, stored, queue_id, ok=True)
    repo.finish_agent_run(
        db,
        str(result["job_id"]),
        state="done",
        reason=said,
        events_path=events_path,
        files=sorted(readback.files),
        usage=usage,
    )
    db.event("adapter", said + (f" — {added[0]['detail']}" if added else ""), novel_id=novel_id)
    return {
        "ok": True,
        "job_id": result["job_id"],
        "site_id": site_id,
        "blocking": len(blocking),
        "findings": added,
        "next": nxt,
    }


# --- plumbing -------------------------------------------------------------


def _model_for(db: DB, role: str) -> str:
    """The model configured for a role, or the default. Read from settings, not through `Provider`."""
    settings = dict(db.setting("provider") or {})
    roles = dict(settings.get("roles") or {})
    role_cfg = dict(roles.get(role) or {})
    return str(role_cfg.get("model") or settings.get("model") or "")


def _draft_of(db: DB, store: Store, payload: dict) -> dict:
    return _read(store, str(payload.get("draft") or ""))


def _evidence_of(store: Store, draft: dict) -> dict:
    """The pages the draft was written from, so a redraft knows whether it has already seen them rendered."""
    return _read(store, str(draft.get("evidence") or ""))


def _read(store: Store, path: str) -> dict:
    if not path:
        return {}
    try:
        return json.loads(store.text_of(path))
    except OSError, ValueError:
        return {}


def _close(db: DB, stored, queue_id: int, *, ok: bool) -> None:
    """Close the queue row the answer belongs to."""
    if queue_id:
        jobs.finish(db, queue_id, ok=ok)


def _refuse(
    db: DB,
    result: dict,
    stored,
    problems: list[str],
    events_path: str,
    usage: dict,
) -> dict:
    """Refuse an answer the pipeline cannot use, and stop rather than re-ask."""
    novel_id = int(result["novel_id"] or 0) or 0
    queue_id = int(stored["queue_job_id"] or 0) if stored["queue_job_id"] is not None else 0
    detail = "; ".join(problems)
    _close(db, stored, queue_id, ok=False)
    repo.finish_agent_run(
        db,
        str(result["job_id"]),
        state="refused",
        reason=detail,
        events_path=events_path,
        usage=usage,
    )
    if novel_id:
        repo.set_novel_state(db, novel_id, "failed", error=f"adapter pipeline: {detail}")
    db.event("adapter", f"refused {result.get('role')} answer: {detail}", novel_id=novel_id)
    return {"ok": False, "error": detail, "problems": [{"kind": "refused", "detail": p} for p in problems]}
