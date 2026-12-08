"""What the app does with an adapter draft, and with a review of one.

The translation path's handlers (`app/agent_result.py`) end by deciding what a chapter becomes. These
two decide what a *site* becomes, and the difference is why they live apart: there is no revision, no
candidate and no pointer to move. There is a piece of code, the pages it was written from, and a
decision about whether that code may talk to a web server on the owner's behalf.

Two rules govern everything here.

**The answer is not believed, it is run.** A draft arrives as text; what decides anything is
`adapter_loop.check`, which loads the module and executes it over the stored evidence, here and in the
guest. A model's confidence is not an input to the decision, and neither is a reviewer's — the
reviewer's findings are added to the blocking list, not substituted for it.

**Every exit is an ending with a sentence attached.** A draft that passes goes to review. A draft that
fails goes back for one more attempt, until `adapter_rounds` runs out, and then the novel is parked
with the findings that killed it. A review that blocks sends the draft back; a clean review activates
the adapter and probes the URL a person pasted. There is no state in which a novel sits in the middle
of this pipeline with nothing said about it, because the failure mode of a pipeline like this one is
not a crash — it is a queue row that looks busy forever.
"""

from __future__ import annotations

import json

from app import adapter_loop, jobs, repo, translate_contract
from app.db import DB
from app.store import Store
from app.vm_client import VMClient

#: `app/adapter_loop.py` owns the store kinds; named here rather than duplicated.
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
) -> dict:
    """A drafted adapter: run it, then route it — to review, back for another attempt, or to a stop.

    The evidence path comes from the queue row rather than the answer, and that ordering is the point:
    the bytes the check replays are the ones the *worker* fetched before the model was ever asked, not
    ones the answer could have chosen. A guest that returned its own pages to check against would be
    grading the draft with material it had picked, which is how a subtly wrong adapter gets a pass.
    """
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

    checks = adapter_loop.check(
        db, store, vm, site_id=site_id, source=source, evidence=evidence, novel_id=novel_id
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
                "evidence": str(payload.get("evidence") or ""),
                "check": checks.get("path"),
                "job_id": str(result["job_id"]),
                # Which model wrote this adapter, from today's settings rather than from the answer:
                # the envelope reports what the run did, not what it was configured to be, and the
                # provenance that matters on the adapter row is the model a person chose.
                "model": _model_for(db, "adapter_drafter"),
                "usage": usage,
            },
            ensure_ascii=False,
        ),
        ext="json",
    )

    rounds = adapter_loop.rounds_allowed(db)
    if not checks.get("graded", True):
        # Not a redraft. A thin sample is a fact about the site and the tier, not about the draft, and
        # asking the same model for the same adapter against the same page spends money to learn nothing.
        reason = (
            f"stopped on evidence too thin to grade: {checks.get('evidence_pages') or 0} page(s) "
            f"on the {checks.get('evidence_tier') or 'named'} tier — check the site answers, or set a "
            "faster `adapter_evidence_tier`, then queue the draft again"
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
        adapter_loop.park(
            db, novel_id, rounds=round_, findings=blocking, site_id=site_id, reason="rounds exhausted"
        )
        nxt = "parked"
    else:
        adapter_loop.enqueue_draft(
            db,
            novel_id=novel_id,
            url=url,
            site_id=site_id,
            round_=round_ + 1,
            evidence_path=str(payload.get("evidence") or ""),
            findings=blocking,
            prior_draft=draft_path,
        )
        nxt = "redraft"

    said = (
        f"round {round_}: "
        + ("checks passed" if checks.get("ok") else f"{len(blocking)} blocking finding(s)")
        + f" -> {nxt}"
    )
    _close(db, stored, queue_id, ok=True)
    repo.finish_agent_run(
        db,
        str(result["job_id"]),
        state="done",
        reason=said[:400],
        events_path=events_path,
        files=sorted(readback.files),
        usage=usage,
    )
    db.event(
        "adapter",
        f"{site_id} round {round_}: {said}"
        + (f" — {blocking[0]['kind']}: {blocking[0]['detail']}" if blocking else ""),
        novel_id=novel_id,
    )
    return {
        "ok": True,
        "job_id": result["job_id"],
        "site_id": site_id,
        "round": round_,
        "check_ok": bool(checks.get("ok")),
        "blocking": len(blocking),
        "findings": [dict(f) for f in (checks.get("findings") or [])][:40],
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
    """A review of a draft: block it back to the drafter, or accept it and put it to work.

    The reviewer's findings are *added* to the automated ones rather than replacing them. A reviewer
    can clear a draft into a redraft but cannot clear a check that failed — if it could, the whole
    point of running the code would be defeatable by writing persuasive prose in `findings.md`.
    """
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

    # The reviewer's lines become findings in the same shape the checks produce, so one list drives
    # the next step and one list is what the operator sees. `source` says which side raised it: after
    # one confusing afternoon in the logs, "the guest said this" and "the model said this" must not
    # read the same.
    added = [
        {
            "kind": str(f.get("unknown_kind") or f.get("kind") or "other"),
            "detail": f"[reviewer] {f.get('detail')}"
            + (f" ({f.get('paragraph')})" if f.get("paragraph") else ""),
            "blocking": True,
        }
        for f in blocking
    ]
    all_blocking = list(checks.get("blocking") or []) + added
    rounds = adapter_loop.rounds_allowed(db)

    if not all_blocking and not checks.get("graded", True):
        # A clean review of a draft that was never graded is not a licence to install. The reviewer was
        # shown one page and had no complaint about it; that answers the question it was asked and not
        # the question that matters, and the check is the only thing holding the two apart.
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
        adapter_loop.enqueue_draft(
            db,
            novel_id=novel_id,
            url=url,
            site_id=site_id,
            round_=round_ + 1,
            evidence_path=str(draft.get("evidence") or ""),
            findings=all_blocking,
            prior_draft=str(payload.get("draft") or ""),
        )
        nxt = "redraft"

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
        reason=said[:400],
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
        "findings": added[:40],
        "next": nxt,
    }


# --- plumbing -------------------------------------------------------------


def _model_for(db: DB, role: str) -> str:
    """The model configured for a role, or the default. Read from settings, not through `Provider`.

    `Provider.from_settings` wants a usable API key and validates the endpoint; this runs in the submit
    listener on the way to writing one provenance field, and a half-configured provider must not be able
    to lose an answer that is otherwise fine.
    """
    settings = dict(db.setting("provider") or {})
    roles = dict(settings.get("roles") or {})
    role_cfg = dict(roles.get(role) or {})
    return str(role_cfg.get("model") or settings.get("model") or "")


def _draft_of(db: DB, store: Store, payload: dict) -> dict:
    return _read(store, str(payload.get("draft") or ""))


def _read(store: Store, path: str) -> dict:
    if not path:
        return {}
    try:
        return json.loads(store.text_of(path))
    except OSError, ValueError:
        # A stored object that cannot be read is reported by the caller as "the draft is not there",
        # which is true from here and does not take the submit listener down over one bad path.
        return {}


def _close(db: DB, stored, queue_id: int, *, ok: bool) -> None:
    """Close the queue row the answer belongs to.

    The dispatch left it claimed on purpose — the run is not finished when the guest accepts it, it is
    finished when the answer lands — and this is the only place that closes it for the adapter roles.
    """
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
    """Refuse an answer the pipeline cannot use, and stop rather than re-ask.

    Same rule as the translation path: an agent that produced a draft the app cannot use has been paid
    for, and re-dispatching it buys the same answer twice. The novel is parked with the reason, because
    "the reviewer answered about a draft we no longer have" is a fact about the world, not a retryable
    fault.
    """
    novel_id = int(result["novel_id"] or 0) or 0
    queue_id = int(stored["queue_job_id"] or 0) if stored["queue_job_id"] is not None else 0
    detail = "; ".join(problems)[:400]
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
        repo.set_novel_state(db, novel_id, "failed", error=f"adapter pipeline: {detail}"[:400])
    db.event("adapter", f"refused {result.get('role')} answer: {detail}", novel_id=novel_id)
    return {"ok": False, "error": detail, "problems": [{"kind": "refused", "detail": p} for p in problems]}
