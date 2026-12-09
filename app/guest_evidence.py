"""Gathering a site's pages, and running a drafted adapter over them — the parts both sides share.

Two functions, both importable by the scraper VM (`deploy/guest/build.sh` lists this file, and
`test/integration/test_guest_modules.py` is what makes that claim true). The *app* calls them too: the
acceptance run happens on this side as well, deliberately, so a draft has to satisfy the same function
in two machines. `run_check` is the one of them that is not pure, and it is honest about it: the thing
it runs is machine-generated source, so it runs it under a time bound and, by default, in a child
process that was handed none of this program's credentials (`_run_in_child`).

Why this is its own module rather than methods on `Guest` or on `VMClient`. The evidence pass is shared
behaviour, so it wants to live in shared code — but the obvious place to put shared code here is
`app/vm_client.py`, and that module imports httpx and opens sockets to the guest. A file the box
imports must not be able to name the way back to the app, and the guest's module list is a boundary
enforced by a test rather than a comment. So the shared half lives where it can be honest about what it
may reach, and each side keeps its own thin wrapper for translating "the site refused" into its own
kind of error.

Nothing in here touches a database, a blob store or a model. The bytes it returns go where the caller
puts them, and the process that runs a draft is not given the way back to them either.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from typing import Any

from adapters.base import Blocked, Fetcher, FetchError
from app import scrape_contract
from app.pacing import Pacer

#: How long a drafted adapter may take to be run over its own evidence before the answer is "it hung".
#: Generous because the run includes fetching a handful of replayed pages and parsing a whole novel's
#: worth of HTML; short because the alternative is a check that never answers.
DEFAULT_CHECK_TIMEOUT_S = 180.0

#: One check at a time, process-wide. A checked draft is allowed to be an infinite loop, and two of
#: them spinning at once in a box with two vCPUs is a guest that answers nothing at all.
_slots = threading.Semaphore(1)

#: What the isolated child is allowed to inherit. Nothing `ARMARIUM_*`, and nothing else by name: a
#: generated adapter is executed with this as its whole world, and the process that spawns it holds the
#: edge credential, the machine token and the model key in its own environment. `PYTHONPATH` is the one
#: value copied from the parent rather than invented, because the child has to import exactly the modules
#: the parent already imported (`app.scrape_contract`, `adapters.*`, `app.text.*`) and a path assembled
#: here would be a second, drift-prone answer to "where does this program live".
_CHILD_ENV_NAMES: tuple[str, ...] = ("PATH", "LANG", "LC_ALL")

#: The child gets this much less time than the caller asked for, so that a draft which loops answers
#: "it hung" from inside the child — with its findings attached — and the parent's own deadline is only
#: ever the thing that catches a child that never started.
_CHILD_MARGIN_S = 15.0


class Refused(Exception):
    """The site answered while evidence was being gathered, and the answer was no.

    Raised only when the *seed* was refused — the page a person pasted. A dead or hostile link three
    pages deep is recorded in the evidence and the pass continues, because a footer link that 403s is
    not a reason to throw away four pages that came back fine. A refused seed is different: the site
    has told us not to draft against it, and the pipeline must stop rather than write a parser for
    pages it never saw.
    """

    def __init__(self, detail: str, *, status: int | None = None) -> None:
        super().__init__(detail)
        self.detail, self.status = detail, status


def gather(
    fetch: Fetcher,
    url: str,
    *,
    pacer: Pacer | None = None,
    limit: int | None = None,
    budget_s: float | None = None,
    sleep: Callable[[float], None] = time.sleep,
    tier: str = "normal",
) -> dict:
    """The pages an adapter is to be written from, fetched politely and bounded.

    `collect_evidence` owns the walk (seed, then the directory it sits in, then same-path links, then
    one level deeper). This wrapper owns the two things the callers must agree on: the politeness
    ledger to pace against, and what a refusal means.

    `tier` is asked for rather than inherited: a `Pacer` defaults to `safe`, which wants two to six
    minutes before its first request to a domain, and an evidence pass that inherits it sits out its
    budget having fetched one page. `normal` is the default here for the same reason the pipeline asks for
    it — a handful of pages, thirty to ninety seconds apart. An unknown tier name is refused rather than
    silently falling back, because a misspelling that changes the pacing of a stranger's web server is a
    bug a log should not have to explain twice.

    The returned pages carry `raw_b64` as well as decoded `text`, and the difference matters
    downstream. The bytes are what the acceptance run replays and what the app stores; the text is all
    a drafting agent is ever shown. An agent that could copy the bytes it was handed into a test of its
    own parser would be much easier to fool than one that has to describe them in code and have that
    code run.
    """
    if str(tier or "").strip().lower() not in scrape_contract.TIERS:
        raise Refused(f"no politeness tier {tier!r}; the tiers are {'/'.join(sorted(scrape_contract.TIERS))}")
    target = str(url or "").strip()
    if not target:
        raise ValueError("evidence request names no url")
    pages = int(limit or scrape_contract.EVIDENCE_PAGES)
    try:
        return scrape_contract.collect_evidence(
            fetch, target, limit=pages, pacer=pacer, budget_s=budget_s, sleep=sleep, tier=tier
        )
    except Blocked as e:
        # The guest already decided between a site that refused us and one that never answered; its
        # sentence is the one a person acts on, so it is passed through rather than re-derived here.
        raise Refused(str(e), status=e.status) from e
    except FetchError as e:
        raise Refused(f"the site could not be reached: {e}", status=e.status) from e


def _verdict_shell(site_id: str, evidence: int, finding: dict) -> dict:
    """A refusal in the exact shape the pipeline reads, for the cases that never got a verdict.

    Two failures reach this: the draft never finished, and the checking machinery itself threw. Both
    have to be a *finding* rather than an exception, because the caller merges this dict with the
    guest's and a pipeline that raises instead of answers parks a novel with nothing attached to it.
    """
    return {
        "ok": False,
        "loaded": False,
        "site_id": str(site_id or ""),
        "findings": [finding],
        "probe": None,
        "samples": [],
        "bulk": "",
        "evidence": evidence,
        "fetched": 0,
    }


def _hang_verdict(site_id: str, evidence: int, timeout_s: float) -> dict:
    return _verdict_shell(
        site_id,
        evidence,
        {
            "kind": "hang",
            "detail": (
                f"the adapter did not finish its check in {timeout_s:.0f}s: an adapter that "
                "loops or blocks forever is not a scraper, it is an outage"
            ),
            "blocking": True,
        },
    )


def _failed_verdict(site_id: str, evidence: int, detail: str) -> dict:
    return _verdict_shell(
        site_id,
        evidence,
        {
            "kind": "check",
            "detail": f"the check itself failed ({detail}) and "
            "could not reach a verdict — which is a refusal, not a pass",
            "blocking": True,
        },
    )


def _child_env() -> dict[str, str]:
    """The environment of a process about to run somebody else's code: see `_CHILD_ENV_NAMES`."""
    env = {k: os.environ[k] for k in _CHILD_ENV_NAMES if k in os.environ}
    env["PYTHONPATH"] = os.pathsep.join(p for p in sys.path if p)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _run_in_child(src: str, pages: list[dict], *, seed: str, site_id: str, timeout_s: float) -> dict:
    """Run the check in a child process that was handed none of this program's secrets.

    This is not a sandbox and does not claim to be one: the child runs as the same user, so anything
    that user can read by absolute path it can still read. What it removes is the *shortest* path from
    "this code runs" to "this deployment is owned" — the environment, which in this program holds
    `ARMARIUM_EDGE_KEY` (the credential that stands in for all authentication, AGENTS rule 1),
    `ARMARIUM_SUBMIT_TOKEN` (the credential that may post chapters into the machine listener) and
    `ARMARIUM_LLM_API_KEY`; and the working directory, which in a checkout sits beside the database and
    the `.env` that names it (AGENTS rule 18's trick, used on purpose this time). `adapters.registry
    .check_source` is the wall; this is the reason a wall that turns out to have a door is a bad night
    instead of a lost server.

    In the guest the same sentence is stronger, because the same file runs there (rule 29: the image
    ships `app/guest_evidence.py`): the process doing the check is the guest agent, whose environment
    comes from `/etc/armarium/guest.env` and carries `ARMARIUM_SUBMIT_TOKEN` — the credential that may
    post chapters into the machine listener. Hence the *allowlist* of three names rather than a subtraction
    list, and `PYTHONDONTWRITEBYTECODE`, because `ProtectSystem=strict` makes everything in the box but
    `/var/lib/armarium` read-only and a child that tries to drop `__pycache__` would fail as a mysterious
    "the check process exited 1".
    """
    child_timeout = max(5.0, float(timeout_s) - _CHILD_MARGIN_S)
    request = json.dumps(
        {
            "source": src,
            "pages": pages,
            "url": seed,
            "site_id": site_id,
            "timeout_s": child_timeout,
        }
    )
    with tempfile.TemporaryDirectory(prefix="armarium-check-") as tmp:
        try:
            proc = subprocess.run(
                [sys.executable, "-B", "-m", "app.guest_evidence"],
                input=request.encode("utf-8"),
                capture_output=True,
                env=_child_env(),
                cwd=tmp,
                timeout=float(timeout_s) + _CHILD_MARGIN_S,
            )
        except subprocess.TimeoutExpired:
            # The child did not answer at its own deadline plus the margin, so it never got that far.
            return _hang_verdict(site_id, len(pages), timeout_s)
    if proc.returncode != 0:
        err = (proc.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        return _failed_verdict(
            site_id,
            len(pages),
            f"the isolated check process exited {proc.returncode}: {(err[-1] if err else 'no output')[:200]}",
        )
    try:
        out = json.loads((proc.stdout or b"").decode("utf-8", "replace"))
    except ValueError as e:
        return _failed_verdict(site_id, len(pages), f"the isolated check printed no verdict ({e})")
    if not isinstance(out, dict):
        return _failed_verdict(
            site_id, len(pages), "the isolated check printed something that is not a verdict"
        )
    return out


def run_check(
    source: str,
    pages: list[dict],
    *,
    url: str = "",
    site_id: str = "",
    timeout_s: float = DEFAULT_CHECK_TIMEOUT_S,
    isolated: bool = True,
) -> dict:
    """Execute a drafted adapter over the pages it was written from, with a bound on the answer.

    The bound is what makes this safe to call on generated code. `accept_adapter` runs the draft —
    `probe()`, a few `chapter()` calls, maybe a bulk parse — and a model can write a `while True` as
    easily as a regex. The guard bounds the *answer*, not the thread: a runaway draft keeps spinning in
    a thread nobody joins, which is survivable in a disposable box with one writable directory and is
    reported rather than hidden. A hang is a blocking finding, because an adapter that loops forever is
    not a scraper, it is an outage.

    `isolated` (the default, and what both real boxes do) runs the draft in a child process with no
    `ARMARIUM_*` in its environment and a working directory outside the checkout — see `_run_in_child`
    for why that is the shape this needs and what it does not buy. `isolated=False` runs it in this
    process, which is what the in-process mock does and what the child itself does one level down; the
    test that both modes agree on the same bytes is what stops that being a mock that forgives the
    thing it is supposed to be proving.
    """
    src = str(source or "")
    pages = list(pages or [])
    if not src.strip():
        raise ValueError("no adapter source to check")
    if not pages:
        raise ValueError("no pages to check the adapter against")
    seed = str(url or (pages[0].get("url") if pages else "") or "")
    if isolated:
        with _slots:
            return _run_in_child(src, pages, seed=seed, site_id=str(site_id or ""), timeout_s=timeout_s)
    with _slots:
        # A daemon thread rather than a ThreadPoolExecutor, because the executor joins its worker when
        # the `with` block ends and at interpreter exit — so a `while True` in a draft would hold the
        # only check slot open forever and hang the process on the way out, which is the opposite of
        # what the bound below is for. `concurrent.futures` cannot be told otherwise (its threads have
        # not been daemons since 3.9), so the bound is a plain `join(timeout)`: the answer arrives when
        # it arrives, and a draft that never answers is abandoned rather than waited for.
        box: list[tuple[str, Any]] = []

        def _work() -> None:
            try:
                box.append(
                    (
                        "ok",
                        scrape_contract.accept_adapter(src, pages, seed_url=seed, site_id=str(site_id or "")),
                    )
                )
            except BaseException as e:
                box.append(("err", e))

        worker = threading.Thread(target=_work, daemon=True, name="armarium-adapter-check")
        worker.start()
        worker.join(timeout_s)
        if not box:
            return _hang_verdict(site_id, len(pages), timeout_s)
        kind, value = box[0]
        if kind == "ok":
            return value
        # `accept_adapter` reports a file that will not load as findings rather than raising, so getting
        # here means something below it threw. Say so, in the shape the caller reads: a draft is allowed
        # to fail, and it is not allowed to take the answering machinery with it.
        return _failed_verdict(site_id, len(pages), f"{type(value).__name__}: {str(value)[:200]}")


def main() -> int:
    """The child side of `isolated=True`: one JSON request on stdin, one JSON verdict on stdout.

    A module run with `-m` is the cheapest way to get a second process that imports exactly what this
    one can import, with no scratch file on disk and no second copy of the verdict logic. Errors are
    not caught here: a nonzero exit and a traceback on stderr are what `_run_in_child` turns into a
    blocking finding, and a child that swallowed its own failure would be the silent verdict again.
    """
    raw = sys.stdin.buffer.read() if hasattr(sys.stdin, "buffer") else b""
    try:
        req = json.loads(raw.decode("utf-8", "replace") or "{}")
    except ValueError as e:
        print(f"guest_evidence: request is not JSON: {e}", file=sys.stderr)
        return 2
    out = run_check(
        str(req.get("source") or ""),
        list(req.get("pages") or []),
        url=str(req.get("url") or ""),
        site_id=str(req.get("site_id") or ""),
        timeout_s=float(req.get("timeout_s") or DEFAULT_CHECK_TIMEOUT_S),
        isolated=False,
    )
    sys.stdout.write(json.dumps(out, ensure_ascii=True, default=str))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


def summary(out: dict) -> dict[str, Any]:
    """The one-paragraph version of a check, for an event row or a log line."""
    blocking = [f for f in (out.get("findings") or []) if f.get("blocking")]
    return {
        "ok": bool(out.get("ok")),
        "site_id": out.get("site_id"),
        "blocking": len(blocking),
        "first": (str(blocking[0]["detail"])[:160] if blocking else ""),
        "evidence": out.get("evidence"),
        "fetched": out.get("fetched"),
    }
