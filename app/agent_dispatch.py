"""Run a translation role as an agent in the scraper VM.

The worker owns *when*; this module owns *what goes and what comes back*. It is deliberately thin —
assemble, record, push the router exception, dispatch — because everything with a decision in it
belongs in `translate_contract`, where the mock and the real guest share one definition.

Three things here are not obvious and are the reason this file exists rather than ten lines in the
worker:

* **The job directory is stored before it is sent.** A chapter that failed two weeks ago is only
  debuggable if "what was the agent shown" is still on disk. The object store keeps it forever, and
  it costs a few hundred kilobytes.
* **The router exception is pushed as part of the dispatch, not at boot, and the dispatch waits for it.**
  `llm.pietrasik.top` moves and the guest's firewall is made of literal addresses; a box whose agents
  cannot reach the router fails every chapter in the same, uninteresting way. And the push only writes a
  file — a `path` unit installs the rules afterwards — so the code waits for the box's ruleset to agree
  before it spends a run. `in_effect` in the push reply is read before that install and cannot be the check.
* **The job stays claimed.** A `pi` run is minutes long and the worker must not sit idle, but the
  job row goes `done` only when the result is accepted at the submit listener — so a crash mid-run
  puts the job back via `release_stale` instead of losing the chapter. That is why dispatch returns
  `{"ok": True, "requeue": True}`: the *scrape* path has the same shape for the same reason.
"""

from __future__ import annotations

import json
import socket
import time

from app import repo, scrape_contract, translate_contract
from app.db import DB
from app.store import Store
from app.translate_contract import Job
from app.vm_client import VMClient, VMError


class NoRouter(Exception):
    """The configured model router has no address, so the guest would have nothing to open."""


class RouterNotInstalled(Exception):
    """The guest accepted the exception and its own firewall has not put it in the kernel.

    Refusing the dispatch is the point: the alternative is a `pi` run whose every model call times out,
    reported as a model problem, three networks away from the systemd unit that did not fire.
    """


#: How long to wait for the guest's ruleset to agree with an exception just pushed. The write and the
#: install are two processes: the agent writes `/var/lib/armarium/router-exception.json` and leaves a
#: request file, `armarium-nft.path` wakes `armarium-nft-reload.service`, and that installs the rules and
#: records the digest. So the reply to the push is *intent* and the number in `healthz` is the fact, and
#: between them sits a unit start. Short and bounded: this is a worker's thread about to spend a model
#: run, not a health endpoint, and when the unit is broken nothing makes waiting longer succeed.
ROUTER_SETTLE_S = 20.0
ROUTER_POLL_S = 0.4

#: How long to leave the chapter waiting when the box will not install the exception. One refusal a
#: minute rather than one a claim-cycle: the reason is worth reading and a log full of it is worth
#: nothing, and `jobs.wait` puts the sentence where the operations page already looks.
ROUTER_RETRY_S = 60.0

#: What a guest's own report of its ruleset says when it holds no exception. `invalid` is the installer's
#: word for a file it could not parse; both mean "nothing is open", and both are waitable.
NO_ROUTER_INSTALLED = ("", "none", "invalid")


def router_verdict(info: object, want: str) -> tuple[str, str]:
    """`("match"|"pending"|"mismatch"|"unknown", what the box said)`, from one `healthz` body.

    Four answers because the difference between them is the difference between waiting, refusing and
    carrying on: `pending` is a unit start that has not happened yet, `mismatch` is either that or a
    provider the operator moved, `unknown` is an image too old to report a digest (nothing to wait for),
    and only `match` means a dispatched agent can reach the model.
    """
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
    except RouterNotInstalled as e:
        # A wait, not a failure: the box is fixable from its own unit and nothing about the chapter is
        # wrong, so the row goes back with the reason on it and a minute on the clock — the pace ledger's
        # shape for "right work, wrong moment" (rule 28). Refusing every two seconds instead would put a
        # thousand identical lines in the novel's log before anybody read the first one.
        repo.finish_agent_run(db, payload["job_id"], state="refused", reason=str(e)[:400])
        db.event("agent", f"{role} waits: {e}", job.novel_id, job.chapter_id)
        return {"ok": False, "wait_s": ROUTER_RETRY_S, "reason": str(e)[:400]}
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
    """Open (or re-open) the one hole the agents need, and wait for the box to have it open.

    Cheap and idempotent: the guest compares the digest of the decision with the one it has installed and
    does nothing when they match, so this costs one POST and one `healthz` per dispatch.

    The wait is the reason this is not one line. `POST /guest/router` answers as soon as the *file* is
    written; the ruleset is installed afterwards by a root-run unit a `path` unit wakes, and the reply's
    own `in_effect` is read before that happens. So the push can report "none" and be entirely correct,
    and a caller that dispatches on the strength of the 200 sends an agent into a box that cannot reach
    the model. `armarium-nft-reload` is not slow, so this normally costs one request; when it never
    arrives, the answer is a refusal that names the unit rather than a chapter that fails on a timeout.

    This is the opposite of `Worker.guest_is_ready_for`, which learned not to re-read health after a
    push, and the difference is the mechanism: the allowlist POST *is* the apply (one process, one write,
    read back before it answers), so re-reading raced a fight the push had already won. The router POST
    is a request to a unit, so there is a real window to wait for. Do not "unify" the two.
    """
    host, addrs, port = router_exception(provider, resolver=resolver)
    out = vm.push_router(host, addrs, port, note=f"{provider.get('model') or ''} router".strip())
    if out.get("changed"):
        db.event("agent", f"router exception: {host} -> {', '.join(addrs)}", novel_id=None)
    seen = wait_for_router(vm, scrape_contract.router_sha256(host, addrs, port))
    if not seen:
        # A box that cannot tell us anything about its own ruleset. Not a refusal — an old image with a
        # working firewall would stop translating — but said once per dispatch into the event log, because
        # the alternative is an operator reading a connect timeout as a model problem.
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
    """Block until the guest's ruleset reports `want`, or refuse saying which unit to go look at.

    Returns the digest it saw, or `""` when the box cannot say: a guest from before the installer recorded
    a digest reports a sentence about its exception and no number, and blocking a working box on the
    absence of a field it has never had is a self-inflicted outage. The doctor says that rebuild out loud;
    the dispatch says it once into the event log and does not stop the book over it.
    """
    limit = ROUTER_SETTLE_S if limit_s is None else limit_s
    step = ROUTER_POLL_S if poll_s is None else poll_s
    deadline = clock() + max(0.0, limit)
    detail = ""
    while True:
        try:
            info = vm.healthz()
        except VMError as e:
            raise RouterNotInstalled(
                f"the guest stopped answering while its firewall was being updated: {e.reason[:160]}"
            ) from e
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
