"""Gathering a site's pages, and running a drafted adapter over them — the parts both sides share.

Two functions, both pure, both importable by the scraper VM (`deploy/guest/build.sh` lists this file,
and `test/integration/test_guest_modules.py` is what makes that claim true). The *app* calls them too:
the acceptance run happens on this side as well, deliberately, so a draft has to satisfy the same
function in two machines.

Why this is its own module rather than methods on `Guest` or on `VMClient`. The evidence pass is shared
behaviour, so it wants to live in shared code — but the obvious place to put shared code here is
`app/vm_client.py`, and that module imports httpx and opens sockets to the guest. A file the box
imports must not be able to name the way back to the app, and the guest's module list is a boundary
enforced by a test rather than a comment. So the shared half lives where it can be honest about what it
may reach, and each side keeps its own thin wrapper for translating "the site refused" into its own
kind of error.

Nothing in here touches a database, a blob store or a model. The bytes it returns go where the caller
puts them.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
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


def run_check(
    source: str,
    pages: list[dict],
    *,
    url: str = "",
    site_id: str = "",
    timeout_s: float = DEFAULT_CHECK_TIMEOUT_S,
) -> dict:
    """Execute a drafted adapter over the pages it was written from, with a bound on the answer.

    The bound is what makes this safe to call on generated code. `accept_adapter` runs the draft —
    `probe()`, a few `chapter()` calls, maybe a bulk parse — and a model can write a `while True` as
    easily as a regex. The guard bounds the *answer*, not the thread: a runaway draft keeps spinning in
    a thread nobody joins, which is survivable in a disposable box with one writable directory and is
    reported rather than hidden. A hang is a blocking finding, because an adapter that loops forever is
    not a scraper, it is an outage.
    """
    src = str(source or "")
    pages = list(pages or [])
    if not src.strip():
        raise ValueError("no adapter source to check")
    if not pages:
        raise ValueError("no pages to check the adapter against")
    seed = str(url or (pages[0].get("url") if pages else "") or "")
    with _slots, ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            scrape_contract.accept_adapter, src, pages, seed_url=seed, site_id=str(site_id or "")
        )
        try:
            return future.result(timeout=timeout_s)
        except FuturesTimeout:
            return {
                "ok": False,
                "loaded": False,
                "site_id": str(site_id or ""),
                "findings": [
                    {
                        "kind": "hang",
                        "detail": (
                            f"the adapter did not finish its check in {timeout_s:.0f}s: an adapter that "
                            "loops or blocks forever is not a scraper, it is an outage"
                        ),
                        "blocking": True,
                    }
                ],
                "probe": None,
                "samples": [],
                "bulk": "",
                "evidence": len(pages),
                "fetched": 0,
            }
        except Exception as e:
            # `accept_adapter` reports a file that will not load as findings rather than raising, so
            # getting here means something below it threw. Say so, in the shape the caller reads: a
            # draft is allowed to fail, and it is not allowed to take the answering machinery with it.
            return {
                "ok": False,
                "loaded": False,
                "site_id": str(site_id or ""),
                "findings": [
                    {
                        "kind": "check",
                        "detail": f"the check itself failed ({type(e).__name__}: {str(e)[:200]}) and "
                        "could not reach a verdict — which is a refusal, not a pass",
                        "blocking": True,
                    }
                ],
                "probe": None,
                "samples": [],
                "bulk": "",
                "evidence": len(pages),
                "fetched": 0,
            }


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
