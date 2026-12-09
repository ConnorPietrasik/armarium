"""The scrape contract, shared by the mock VM and the real guest agent.

`test/mocks/vm_stub.py` is the executable definition of what the scraper VM does, and the
app is written against it. If the guest implemented this flow a second time it could drift
from what the tests prove — silently, in the one direction nothing checks. So both the mock
and `app/guest/agent.py` call the code here: one definition of "probe, then bulk if the site
offers it, otherwise the missing chapters, then the submit body".

Runs *in the guest*: this module is allowed to reach a novel site, via the injected
Fetcher, and nothing else.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from adapters.base import TIERS, Adapter, Blocked, Fetched, Fetcher, FetchError, Politeness, cross_check
from adapters.registry import Registry, check_source, sha256
from app.pacing import Pacer
from app.text.encoding import decode_bytes

# No cap on chapters per dispatch: the app asks for what it needs and the guest fetches
# all of it, at the politeness tier's pace. (`limit` exists for the operator who wants a
# small first run, not as a ceiling.)
DEFAULT_LIMIT = 10_000

#: How much a single page fetch is assumed to cost when a visit is being cut to its budget. It is
#: not a timeout (the fetcher has that) but the slack the arithmetic leaves so a visit that decides
#: to fit does not overshoot by one slow page.
FETCH_GRACE_S = 30.0


#: How long the guest's own probe of the model router waits.
#:
#: Measured on the box this project is developed against, 2026-12-09, twice from two different places, and
#: the difference is the whole reason the number is written down: the *app's* own `model_router` check took
#: **16.9 s** and then **27.4 s** to get `/models` back from the configured router, while the same request
#: from inside the guest — which reaches it through the nftables exception, to the address the app pinned
#: for it — came back in **0.1 s**. A five-second probe would have called a working router unreachable, and
#: a sixty-second one would have made the doctor wait for a box that is plainly not slow. This is the
#: guest's timeout, so it is sized to the guest, with room for a router that is busy rather than far away.
MODEL_PROBE_TIMEOUT_S = 30.0


def key_sha256(key: object) -> str:
    """The digest of a model key, and never the key.

    The same secret lives in two places by design (AGENTS rule 43): the app's environment, and the copy
    `build.sh` bakes into the guest image. Rotate it on the panel and the two drift apart until someone
    rebuilds the disk, and the symptom is every agent run coming back 401 while the app's own
    `model_router` check stays green, because that one asks with the *new* key. A digest is enough to
    answer "are these the same key?" across a wire, and it is the only form that travels.
    """
    raw = str(key or "").strip().encode("utf-8")
    return hashlib.sha256(raw).hexdigest() if raw else ""


def model_probe(
    models_url: str, api_key: object, *, timeout_s: float = MODEL_PROBE_TIMEOUT_S, blocked: str = ""
) -> dict:
    """Ask the model router, from inside this box, with this box's own key.

    Runs in the guest, and answers a question no app-side check can. `model_router` proves the *app* can
    call the router; `vm_agent_router` proves the guest's firewall has a hole in it towards it. Neither
    proves that the credential the agents actually present is accepted, so a guest carrying a stale key —
    the normal state one panel rotation and one forgotten rebuild later — reports itself healthy while
    every chapter fails with a 401 that reads like a model problem. This is the one request that tells
    the two apart, and it is a `GET /models`: no completion, no tokens, no site contacted.

    Reports the status, the digest of the key it used, and a sentence. Never the key.

    `blocked` is for the case where the box already knows the request cannot leave: the guest's egress is
    output-policy-drop with one exception per decision, so with no router exception installed there is
    nothing to measure and no reason to spend 30 s proving it. The key facts are still reported, because
    the digest comparison that finds a stale key needs no network at all.
    """
    out: dict[str, Any] = {
        "ok": False,
        "url": str(models_url or ""),
        "status": None,
        "models": 0,
        "key": bool(str(api_key or "").strip()),
        "key_sha256": key_sha256(api_key),
        "reason": "",
    }
    if blocked:
        out["reason"] = blocked
        return out
    if not out["key"]:
        out["reason"] = (
            "this box has no model key (ARMARIUM_LLM_API_KEY is empty in /etc/armarium/guest.env), so no "
            "agent it spawns can call the router"
        )
        return out
    if not out["url"]:
        out["reason"] = "no models URL was given to probe"
        return out
    try:
        r = httpx.get(
            out["url"],
            headers={"Authorization": f"Bearer {str(api_key).strip()}"},
            timeout=timeout_s,
            # The agent's route to the router is the nftables exception, not the egress proxy. A probe
            # that picked HTTP(S)_PROXY out of the environment would measure the path *scrapes* take,
            # which is not the one the agents take.
            trust_env=False,
        )
    except httpx.HTTPError as e:
        out["reason"] = (
            f"{type(e).__name__}: the guest could not reach {out['url']} at all — the router exception in "
            "its firewall is not the one the router lives behind"
        )
        return out
    out["status"] = r.status_code
    if r.status_code in (401, 403):
        out["reason"] = (
            f"the router refused this box's key ({r.status_code}): the key baked into the image is not the "
            "key the fleet uses now. Copy the new value into .env and rebuild the guest (rule 43) — "
            "`make update` cannot deliver it, because it lives on the disk"
        )
        return out
    if r.status_code >= 400:
        out["reason"] = f"{out['url']} -> {r.status_code} from inside the guest"
        return out
    try:
        data = r.json()
    except ValueError:
        out["reason"] = f"{out['url']} -> {r.status_code}, but not JSON"
        return out
    items = data.get("data") if isinstance(data, dict) else None
    out["models"] = len(items) if isinstance(items, list) else 0
    out["ok"] = True
    return out


def allowlist_sha256(domains: object) -> str:
    """The one definition of "which allowlist is applied right now".

    The app compares the domains in its database against what the guest reports having
    loaded, and that comparison only means anything if both sides compute the digest the
    same way. They had drifted: the agent hashed a newline-joined list to 16 hex digits,
    the app hashed a JSON list to 64, so `make doctor` would have reported permanent drift
    against a real guest while every offline test stayed green — because the mock used the
    app's formula. One function, three callers.
    """
    cleaned = sorted({str(d).strip().lower() for d in list(domains) if str(d).strip()})
    return hashlib.sha256(json.dumps(cleaned).encode()).hexdigest()


def router_sha256(host: str, addrs: object, port: int) -> str:
    """The one definition of "which router exception is installed right now".

    Same trap `allowlist_sha256` exists for: the app asks the guest what it can reach and
    compares that against its own provider settings, so both sides have to mean the same thing.
    The guest also uses it as the name of the reload request it leaves for the firewall unit,
    which is what makes "the provider moved" a different event from "the app pushed the same
    numbers again with a different note".

    So: not a hash of the file (it carries `pushed_utc`, which changes every push), and not a
    hash of the list in whatever order the resolver returned it. Host lower-cased because DNS
    names are case-insensitive and `TP2.example` is the same router; addresses sorted and
    de-duplicated because a set has no order; port as a number.

    This lives here rather than in a module named for scraping because this module is the
    app<->guest contract, and what a box is allowed to reach is squarely part of it.
    """
    cleaned = sorted({str(a).strip() for a in list(addrs) if str(a).strip()})
    return hashlib.sha256(
        json.dumps({"host": str(host or "").strip().lower(), "addrs": cleaned, "port": int(port)}).encode()
    ).hexdigest()


def installed_router_sha(healthz: object) -> str:
    """The digest of the router exception this guest's **ruleset** holds, from a `/guest/healthz` body.

    Not `agents.router_sha256`, which is the digest of the *file the app pushed*: that is intent, and it
    is written by the same request that asks a `path` unit to reinstall the rules. The number here is
    written by the root-run installer out of what `nft` accepted, so it is the only field on that page
    that can answer "is the hole actually open yet" — which is the question a dispatch is about to bet a
    model run on, and the question `vm_agent_router` is supposed to answer.

    Empty means the box does not report it: an image built before the installer recorded a digest. An
    empty string is deliberately distinguishable from a mismatch, because "this guest is old" and "this
    guest is lying" want different sentences, and the first is a rebuild while the second is a bug.
    """
    if not isinstance(healthz, dict):
        return ""
    egress = (healthz.get("firewall") or {}).get("egress") or {}
    return str(egress.get("router_sha256") or "").strip().lower()


def host_of(url: str) -> str:
    return (urlparse(url or "").hostname or "").lower()


def chapter_json(ch: Any, *, raw: bool = False) -> dict:
    """One chapter as the submit listener wants it. `raw` carries the bytes exactly as
    received (base64), which is what makes a later re-extract possible at all."""
    out: dict[str, Any] = {
        "number": ch.number,
        "title": ch.title,
        "kind": ch.kind,
        "url": ch.url,
        "text": ch.text,
        "metadata": ch.metadata,
    }
    if raw:
        out["raw_b64"] = base64.b64encode(ch.raw).decode()
    elif ch.metadata.get("raw_ref"):
        out["raw_ref"] = True
    return out


def probe_summary(pr: Any, adapter: Adapter) -> dict:
    """What a probe answers: enough for the app to create the novel row and show the
    chapter list without ever fetching a page itself."""
    return {
        "site_id": adapter.site_id,
        "adapter": f"{adapter.site_id}@{adapter.adapter_version}",
        "title": pr.meta.title,
        "author": pr.meta.author,
        "status": pr.meta.status,
        "complete": pr.meta.complete,
        "synopsis": pr.meta.synopsis,
        "chapters": [
            {"number": c.number, "title": c.title, "kind": c.kind, "url": c.url} for c in pr.chapters
        ],
        "bulk_links": [link.url for link in pr.bulk_links],
        "warnings": list(pr.warnings),
    }


def run_scrape(
    adapter: Adapter,
    fetch: Fetcher,
    payload: dict,
    *,
    pacer: Pacer | None = None,
    politeness: Politeness | None = None,
    limit: int | None = None,
    budget_s: float | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict:
    """One scrape operation, returned as the submit-listener body.

    Bulk first when the site offers a whole-novel download: one polite request instead of
    one per chapter. Otherwise the chapters the app asked for (or all of them), each paced
    against the adapter's own politeness tier.

    Raises `adapters.base.Blocked` when the site refuses us: that is an answer, and the
    caller turns it into a 409 for the app rather than a crash.

    `budget_s` is the second bound on a visit, and it exists because the first one is not enough on
    its own. Pages per visit × the politeness interval is how long this call blocks, and on a
    page-per-chapter site at the `safe` tier that is 25 × ~170 s: seventy minutes of a synchronous
    call, on an app that stops believing it at its own HTTP timeout and reports a scrape that is still
    happening as a failure - and then, an hour later, sends a second visit while the first is still
    running. Two visits on one host is exactly the thing the pacer exists to prevent. So the guest
    stops itself, short of the app's deadline, with what it has: `budget_s` is the visit's share of
    the wall clock and the queue row this function's output provokes carries the rest.
    """
    url = str(payload.get("url") or "")
    cap = int(payload.get("limit") or limit or DEFAULT_LIMIT)
    budget = float(payload.get("budget_s") or budget_s or 0) or None
    # The tier is named by the job (the novel's own `politeness_tier`, put on the dispatch by the worker)
    # and is a floor on whatever pace the box already had for this host — see `Pacer.floor`.
    asked_tier = str(payload.get("politeness") or "") or getattr(politeness, "tier", "") or None
    if asked_tier is not None and asked_tier not in TIERS:
        raise ValueError(f"no politeness tier {asked_tier!r}; the tiers are {'/'.join(sorted(TIERS))}")
    walked: set[str] = set()
    started = time.monotonic()
    pr = adapter.probe(fetch, url)
    body: dict[str, Any] = {
        "novel_id": payload.get("novel_id"),
        "source_url": pr.meta.source_url,
        "adapter": f"{adapter.site_id}@{adapter.adapter_version}",
        "session_id": payload.get("session_id"),
        "meta": {
            "title": pr.meta.title,
            "author": pr.meta.author,
            "synopsis": pr.meta.synopsis,
            "status": pr.meta.status,
            "complete": pr.meta.complete,
            "chapters_list": [{"number": c.number, "title": c.title, "kind": c.kind} for c in pr.chapters],
        },
        "chapters": [],
    }
    pace = pacer or Pacer(politeness or TIERS[asked_tier or "safe"])

    def polite(host: str) -> None:
        """Wait the tier's interval, then count the request. See `polite_request` for the promise
        politeness tier exists for: the owner's home IP must not look like a bot, so a
        chapter-by-chapter scrape crawls at 60-180 s per page and a second bulk download
        waits out the hour since the last. `sleep` is injectable because a test that
        really waited four minutes to prove a sleep is a bad test.

        A domain never asked waits for nothing — there is no schedule to honour yet. A
        domain the pacer has given up on stops us cold: that is the app's `blocked` state,
        not something to sleep through.
        """
        pace.floor(host, asked_tier)
        walked.add(host)
        polite_request(pace, host, sleep)

    if pr.bulk_links and str(payload.get("mode", "bulk")) == "bulk":
        body["mode"] = "bulk"
        for host in sorted({host_of(link.url) for link in pr.bulk_links}):
            polite(host)
        bulk = adapter.bulk(fetch, pr.meta)
        body["bulk_b64"] = base64.b64encode(bulk.raw).decode()
        # No `[:cap]` here on purpose. The cap bounds *requests*, and the one request this branch
        # makes has already happened: slicing the chapters of a file that is sitting in memory would
        # lose the end of the book and then re-download the whole file on every later visit, forever.
        for ch in adapter.bulk_chapters(bulk):
            body["chapters"].append(chapter_json(ch))
    else:
        body["mode"] = "chapters"
        wanted = payload.get("chapters")
        refs = [r for r in pr.numbered if wanted is None or r.number in wanted]
        for ref in refs[:cap]:
            host = host_of(ref.url)
            # `wait_seconds` is `inf` when the pacer has given up on the domain, and that is not a
            # budget question: let `polite` raise `Blocked` so the app marks the novel and parks the
            # job, rather than submitting a partial visit that looks like success.
            pace.floor(host, asked_tier)
            walked.add(host)
            wait = pace.wait_seconds(host)
            if (
                budget is not None
                and body["chapters"]
                and wait != float("inf")
                and time.monotonic() - started + wait + FETCH_GRACE_S > budget
            ):
                body["meta"]["visit_stopped"] = (
                    f"time budget {budget:.0f}s: fetched {len(body['chapters'])} "
                    f"of {min(cap, len(refs))} pages this visit"
                )
                break
            polite(host)
            body["chapters"].append(chapter_json(adapter.chapter(fetch, ref), raw=True))
    body["pacing"] = pacing_for(pace, url, walked)
    return body


# --- evidence, and the acceptance of a drafted adapter -----------------------
#
# Everything below runs *in the guest*, and it exists because an adapter is now written by a model
# rather than committed by a person. Two consequences: somebody has to decide which pages the model
# gets to read (it has no network tool, and giving a hostile-text-reading agent one is not confined in
# any way that matters), and somebody has to check the code before it is believed. The "somebody" is
# this module, because it is the file the mock VM and the real guest already share - a second
# implementation in `app/guest/agent.py` would drift in the one direction no offline test looks at.

#: How many pages an evidence pass may fetch, the seed included. Enough to see an index, a chapter and
#: a download page; small enough that drafting an adapter cannot look like a scrape.
EVIDENCE_PAGES = 8
#: A page bigger than this is truncated and the manifest says so. A drafter that is not told its page
#: was cut will write a selector for the end of a document it never saw.
EVIDENCE_PAGE_BYTES = 400_000
#: How many of the adapter's own chapter fetches `accept_adapter` executes, and how many of those
#: answers are handed back as samples for the reviewer to read.
SAMPLE_CHAPTERS = 3
#: Slots kept back for same-host pages that live *outside* the seed's directory. On a site with a
#: whole-novel download that is where the landing page is, and a drafter that never saw it writes a
#: bulk path out of its imagination - which the checker would then rightly refuse.
RESERVED_OTHER = 2
#: and the character ceiling on each sample, because the reviewer's job is to spot chrome, not to read
#: a novel, and a job directory is tmpfs in a 4 GB box.
SAMPLE_CHARS = 4_000
#: Replay is a closed world: an adapter that asks for more URLs than it was given is fetching the site
#: during a *check*, which is a scrape wearing a lab coat. The allowance above the evidence count is
#: for a download link on a page the checker has already handed over.
REPLAY_SLACK = 6

_HREF = re.compile(r"""<a\b[^>]*?href\s*=\s*["']([^"']+)["\']""", re.I)
_SKIP_EXT = (
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".webp",
    ".bmp",
    ".ico",
    ".svg",
    ".css",
    ".js",
    ".mjs",
    ".woff",
    ".woff2",
    ".ttf",
    ".mp3",
    ".mp4",
    ".m3u8",
    ".zip",
)


def polite_request(pace: Pacer, host: str, sleep: Callable[[float], None] = time.sleep) -> None:
    """Wait the tier's interval, then count the request.

    This is the promise the whole politeness tier exists for: the owner's home IP must not look like a
    bot, so a chapter-by-chapter scrape crawls at 60-180 s per page and a second bulk download waits
    out the hour since the last. `sleep` is injectable because a test that really waited four minutes
    to prove a sleep is a bad test.

    A domain never asked waits for nothing - there is no schedule to honour yet. A domain the pacer has
    given up on stops us cold: that is the app's `blocked` state, not something to sleep through.

    Shared by `run_scrape` and `collect_evidence` deliberately. Evidence is the one thing a drafting
    round fetches, and "we were polite about the chapters but hammered the site while choosing
    selectors" would be a hole wide enough to walk a ban through.
    """
    if pace.domain(host).seen_before:
        wait = pace.wait_seconds(host)
        if wait == float("inf"):
            raise Blocked(f"https://{host}/", None, f"{host} is paced out (blocked tier)")
        if wait > 0:
            sleep(wait)
    pace.record_request(host)


def page_links(html: str, base: str) -> list[str]:
    """Same-host links in document order, deduplicated, junk extensions dropped.

    Deliberately a regex over `href` rather than a parse: this is a *shortlist for a human-shaped
    agent to read*, not a crawler, and it runs on pages whose structure nobody has told it about. The
    adapters do the careful parsing; this only decides what they get offered.
    """
    seed_host = host_of(base)
    out: list[str] = []
    seen: set[str] = set()
    for raw in _HREF.findall(html or ""):
        href = raw.strip()
        if not href or href.startswith(("#", "mailto:", "javascript:", "tel:", "data:")):
            continue
        url = urljoin(base, href).split("#", 1)[0]
        if not url.startswith(("http://", "https://")):
            continue
        if host_of(url) != seed_host:
            continue
        low = url.lower()
        if any(low.endswith(ext) for ext in _SKIP_EXT):
            continue
        if url in seen:
            continue
        seen.add(url)
        out.append(url)
    return out


def _same_prefix(url: str, seed: str) -> bool:
    """Is `url` in the seed's directory, or in the directory above it?

    The shape this is for: a novel's pages live under one directory (`/read/27965/2.html`) and its
    list lives at the directory itself. A page from another part of the site is a different book, and
    a drafter given two books writes an adapter for neither.
    """
    base = seed.rsplit("/", 1)[0]
    return url.startswith(base + "/")


def _name_for(url: str, index: int) -> str:
    tail = url.split("://", 1)[-1]
    keep = "".join(ch if (ch.isalnum() or ch in ".-_") else "-" for ch in tail)
    while "--" in keep:
        keep = keep.replace("--", "-")
    return f"pages/{index:02d}-{keep.strip('-')[:80]}"


def collect_evidence(
    fetch: Fetcher,
    seed_url: str,
    *,
    limit: int = EVIDENCE_PAGES,
    pacer: Pacer | None = None,
    politeness: Politeness | None = None,
    tier: str | None = None,
    budget_s: float | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict:
    """Fetch the handful of pages an adapter has to be written against, without an adapter.

    The seed is the URL the operator pasted. From it: the directory it sits in (that is where a
    chapter list lives, when the site has one), then same-directory links in document order, then one
    level deeper if there is room. `limit` bounds the *requests*, which is what the site feels.

    The result carries both views of every page: `text` for the agent (decoded, truncated when it was
    huge, and saying so) and `raw_b64` for the app to keep, because the acceptance checks re-run the
    adapter over those exact bytes and a re-encoded page is a check against something nobody published.
    """
    if not seed_url:
        raise ValueError("collect_evidence needs a url")
    # The tier is *named* by the caller rather than inherited from the pacer's default, because the
    # default is `safe` — two to six minutes before the first request to a domain and one to three after
    # that — and an evidence pass that inherits it spends its whole budget waiting and brings back one
    # page. `normal` (30-90 s) is what the pipeline asks for: eight pages of one book, five minutes apart
    # from each other, which is a person clicking through a chapter list. Only a domain the pacer has
    # never met is retuned; a domain that has already learned a tier keeps it, so this cannot quietly
    # loosen a site the scraper has already had words with.
    wanted = str(tier or "").strip().lower() or None
    if wanted and wanted not in TIERS:
        raise ValueError(f"no politeness tier {wanted!r}; the tiers are {'/'.join(sorted(TIERS))}")
    pace = pacer or Pacer(politeness or TIERS[wanted or "safe"])
    started = time.monotonic()
    prefix_q: list[tuple[str, int]] = []
    other_q: list[tuple[str, int]] = []
    prefix_q.append((seed_url, 0))
    if seed_url.endswith(".html") or "." in seed_url.rsplit("/", 1)[-1]:
        prefix_q.append((seed_url.rsplit("/", 1)[0] + "/", 0))
    tried: set[str] = set()
    pages: list[dict[str, Any]] = []
    stopped = ""
    # `limit` counts pages *kept*, because that is what the drafter is measured in. Requests are
    # bounded beside it, so a page whose links are all dead ends cannot turn an evidence pass into a
    # crawl - and cannot crowd the good pages out of the budget, which is what it used to do: a site
    # with three tag links in its footer used to buy three 404s and deliver two chapters.
    attempts = 0
    max_requests = limit + 4
    while (
        (prefix_q or other_q) and len([p for p in pages if p.get("text")]) < limit and attempts < max_requests
    ):
        reserve = RESERVED_OTHER if limit >= 5 else 0
        if prefix_q and (len(pages) < limit - reserve or not other_q):
            url, depth = prefix_q.pop(0)
        elif other_q:
            url, depth = other_q.pop(0)
        else:
            break
        outside = url not in {seed_url, seed_url.rsplit("/", 1)[0] + "/"} and not _same_prefix(url, seed_url)
        if url in tried:
            continue
        tried.add(url)
        attempts += 1
        host = host_of(url)
        if wanted and host not in pace.state:
            pace.domain(host, wanted)
        if pace.domain(host).blocked:
            # Every page in this walk is on the same host, so a paced-out domain ends the walk rather
            # than filling the evidence with the same refusal eight times.
            stopped = f"{host} is paced out (blocked tier): fetched {len(pages)} page(s)"
            break
        # What the *next* request will actually wait for. `wait_seconds` answers a different question —
        # it returns the tier's interval even for a domain never contacted — while `polite_request`
        # sleeps for nothing the first time, because there is no schedule to honour yet. Budgeting
        # against the prediction rather than the sleep stopped a six-page pass after its first page: the
        # tier's interval, plus the fetch grace, did not fit in a budget that was never going to be spent.
        wait = pace.wait_seconds(host)
        owed = 0.0 if not pace.domain(host).seen_before else wait
        if (
            budget_s
            and pages
            and wait != float("inf")
            and time.monotonic() - started + owed + FETCH_GRACE_S > budget_s
        ):
            stopped = f"time budget {budget_s:.0f}s: fetched {len(pages)} page(s)"
            break
        polite_request(pace, host, sleep)
        try:
            got = fetch.fetch(url)
        except Blocked as e:
            # A refusal is the site answering. If it answered the *seed*, there is nothing to draft
            # against and the pipeline must stop here. If it refused one link three pages deep, the
            # rest of the evidence is still evidence, and a drafter with four pages is better off than
            # a pipeline that quit for a footer link.
            if not [p for p in pages if p.get("text")]:
                raise
            pages.append(
                {
                    "name": _name_for(url, len(pages) + 1),
                    "url": url,
                    "outside": outside,
                    "status": e.status or 0,
                    "error": str(e),
                    "depth": depth,
                }
            )
            continue
        except FetchError as e:
            # A link that 404s is a fact about the site, and the drafter is better told than spared:
            # an adapter author who cannot see why a page is missing invents a reason for it.
            pages.append(
                {
                    "name": _name_for(url, len(pages) + 1),
                    "url": url,
                    "status": e.status or 0,
                    "error": str(e),
                    "depth": depth,
                }
            )
            continue
        decoded = decode_bytes(got.body)
        text = decoded.text
        truncated = len(got.body) > EVIDENCE_PAGE_BYTES
        if truncated:
            text = text[: EVIDENCE_PAGE_BYTES // 3]
        pages.append(
            {
                "name": _name_for(url, len(pages) + 1),
                "url": url,
                "outside": outside,
                "status": got.status,
                "encoding": decoded.encoding,
                "bytes": len(got.body),
                "chars": len(text),
                "truncated": truncated,
                "depth": depth,
                "text": text,
                "raw_b64": base64.b64encode(got.body).decode(),
            }
        )
        if depth < 2:
            for link in page_links(text, url):
                if _same_prefix(link, seed_url):
                    prefix_q.append((link, depth + 1))
                elif link.lower().rstrip("/").endswith((".html", ".htm", ".shtml", "/")):
                    # Off-prefix pages are kept for the things a book points at and still needs -
                    # a download landing page, a mirror. A tag or author page is a different
                    # document about a different subject, and the two are told apart here by the
                    # cheapest thing that works: pages are files, taxonomies are not.
                    other_q.append((link, depth + 1))
    good = [p for p in pages if p.get("text")]
    return {
        "seed": seed_url,
        "pages": good,
        "failures": [p for p in pages if not p.get("text")],
        "meta": {
            "stopped": stopped,
            "asked": len(pages),
            "limit": limit,
            "collected_utc": time.time(),
        },
        "pacing": pacing_for(pace, url, {host_of(str(p.get("url") or "")) for p in pages if p.get("url")}),
        "tier": wanted or pace.politeness.tier,
        "pacing_all": pace.to_dict(),
    }


def pacing_for(pace: Pacer, url: str, walked: set[str]) -> dict:
    """The pace report for the host this operation actually asked, not whichever entry the box has first.

    `Pacer` state is kept per domain and survives the job (in the guest it is a file in tmpfs, which
    outlives the database that asked for the scrape), so a dict-wide "first entry" is a report about some
    unrelated site. A scrape that fetched six pages and then reported a domain it never contacted —
    wrong tier, wrong interval, plausible numbers — is worse than no report, because the operator reads
    it as the reason the visit was slow.
    """
    seen = pace.to_dict()
    primary = host_of(url) or ""
    if primary in seen:
        state = seen[primary]
    elif len(seen) == 1:
        state = next(iter(seen.values()))
    else:
        states = [seen[h] for h in walked if h in seen]
        state = max(states, key=lambda d: int(d.get("requests") or 0)) if states else {}
    return {**state, "asked_hosts": sorted(walked)} if state else {"asked_hosts": sorted(walked)}


class ReplayFetcher:
    """A Fetcher over pages somebody already fetched.

    The acceptance checks run adapter code, and adapter code fetches. Handing it the network would turn
    a check into a scrape and give generated code an egress route; handing it the captured bytes keeps
    the check a pure function of (source, evidence), which is also what makes a rejected draft
    re-checkable after a fix without asking the site again an hour later.
    """

    def __init__(self, pages: list[dict], *, cap: int | None = None) -> None:
        self.by_url: dict[str, bytes] = {}
        for page in pages:
            raw = base64.b64decode(str(page.get("raw_b64") or "")) if page.get("raw_b64") else b""
            if not raw and page.get("text"):
                raw = str(page["text"]).encode("utf-8")
            if raw:
                self.by_url[str(page["url"])] = raw
        self.cap = int(cap) if cap else len(self.by_url) + REPLAY_SLACK
        self.asked: list[str] = []
        self.missing: list[str] = []

    def fetch(self, url: str, *, headers: dict | None = None, browser: bool = False) -> Fetched:
        self.asked.append(url)
        if len(self.asked) > self.cap:
            raise FetchError(url, None, f"replay budget ({self.cap} fetches) exhausted")
        raw = self.by_url.get(url)
        if raw is None:
            # A URL the adapter invented is the single most useful thing this class can report: it is
            # how "works on the four pages we looked at" gets caught before it is a live scrape.
            self.missing.append(url)
            raise FetchError(url, None, "not in the evidence set")
        return Fetched(url=url, status=200, body=raw, headers={"content-type": "text/html; charset=utf-8"})


def _finding(kind: str, detail: str, *, blocking: bool = True) -> dict:
    return {"kind": kind, "detail": detail[:500], "blocking": blocking}


def accept_adapter(
    source: str,
    pages: list[dict],
    *,
    seed_url: str,
    site_id: str = "",
    max_chapters: int = SAMPLE_CHAPTERS,
) -> dict:
    """Execute a drafted adapter over the pages it was written from, and report what came out.

    This is the half of the pipeline that an agent cannot talk past. `check_source` refuses a module
    that wants its own egress; this refuses one that *does not read the site*. It matters more than it
    sounds, because a bad adapter is not usually an exception - it is an adapter that returns a
    plausible paragraph, keeps the page furniture, and lets the whole pipeline translate the furniture
    for six hundred chapters. Every check below is something the code has to answer for by running.

    The answers are `findings` in the reviewer's shape: `blocking` ones go back to the drafter, and
    the ones that are only worth a human's eye travel to the reviewer as context instead of pretending
    to be verdicts.
    """
    from adapters.registry import AdapterRejected

    findings: list[dict] = []
    problems = check_source(source)
    if problems:
        return {"ok": False, "findings": [_finding("unsafe", p) for p in problems], "loaded": False}

    registry = Registry()
    try:
        probe_fetch = ReplayFetcher(pages)
        adapter = registry.load_text(site_id, source)
    except AdapterRejected as e:
        return {
            "ok": False,
            "loaded": False,
            "findings": [_finding("contract", f"{e.site_id}: {p}") for p in e.problems],
        }

    seed_host = host_of(seed_url)
    if not adapter.matches(seed_url):
        findings.append(_finding("routing", f"matches({seed_url!r}) is false, so no job would ever reach it"))
    hosts = [str(h).lower() for h in adapter.hosts]
    if seed_host and not any(seed_host == h or seed_host.endswith("." + h.lstrip(".")) for h in hosts):
        findings.append(
            _finding("routing", f"hosts {hosts} do not cover the seed host {seed_host!r}", blocking=False)
        )
    if adapter.needs_browser:
        findings.append(
            _finding(
                "browser",
                "needs_browser is set: this build fetches with plain http only, so every chapter "
                "would come back empty. Say so in the report instead of setting the flag.",
            )
        )

    tier = str(getattr(adapter.politeness, "tier", "") or "")
    if tier not in TIERS:
        findings.append(_finding("politeness", f"tier {tier!r} is not one of {sorted(TIERS)}"))
    if int(adapter.politeness.min_interval_s or 0) < 5:
        findings.append(
            _finding(
                "politeness", f"min_interval_s={adapter.politeness.min_interval_s} is a hammer, not a pace"
            )
        )
    if int(adapter.politeness.in_flight or 1) != 1:
        findings.append(_finding("politeness", "in_flight must be 1: one request per site, always"))

    pr = None
    try:
        pr = adapter.probe(probe_fetch, seed_url)
    except Exception as e:
        # answer must be a finding that names the exception, not a 500 that names this file
        findings.append(_finding("probe", f"probe() raised {type(e).__name__}: {e}"))
    if pr is not None:
        if not str(pr.meta.title or "").strip():
            findings.append(_finding("identity", "probe() found no title: that is not a novel page"))
        if not pr.chapters:
            findings.append(_finding("identity", "probe() found no chapter links or pages"))
        numbers = [c.number for c in pr.chapters if c.number is not None]
        if numbers != sorted(numbers):
            findings.append(_finding("ordering", "chapter numbers come out of probe() out of order"))
        if len(numbers) != len(set(numbers)):
            findings.append(_finding("ordering", "probe() lists the same chapter number twice"))

    samples: list[dict] = []
    refs = (pr.numbered if pr is not None else []) or []
    if pr is not None and not refs:
        findings.append(_finding("identity", "probe() returned only unnumbered references", blocking=False))
    for ref in refs[:max_chapters]:
        if ref.url not in probe_fetch.by_url:
            # Do not even run it. The adapter would raise, and a raised exception is a worse report
            # than this sentence: the evidence ran out, which is a fact about the sample and not a
            # verdict on the code.
            findings.append(
                _finding(
                    "coverage",
                    f"chapter {ref.number} ({ref.url}) is outside the evidence set",
                    blocking=False,
                )
            )
            continue
        wanted_before = len(probe_fetch.missing)
        try:
            ch = adapter.chapter(probe_fetch, ref)
        except Exception as e:
            # Two very different failures look the same from here, and only one of them is a verdict.
            # If the call failed *while asking for a page the evidence never contained*, the check ran
            # out of material: reported, not blocked, because rejecting a correct adapter for having
            # been shown six pages of a 291-page book is how a gate becomes a wall. A call that raised
            # without reaching for anything new is the adapter's own bug. Which class it raised is not
            # the test - adapters wrap fetch failures in their own exceptions, and they are right to.
            if len(probe_fetch.missing) > wanted_before:
                findings.append(
                    _finding(
                        "coverage",
                        f"chapter {ref.number} needed a page outside the evidence set: {e}",
                        blocking=False,
                    )
                )
            else:
                findings.append(_finding("extract", f"chapter({ref.url}) raised {type(e).__name__}: {e}"))
            continue
        text = ch.text or ""
        stripped = text.strip()
        if len(stripped) < 80:
            findings.append(
                _finding("extract", f"chapter {ref.number} came back with {len(stripped)} characters")
            )
        lowered = stripped.lower()
        for marker in ("<!doctype", "<div", "<span", "<p>", "</p>", "href="):
            if marker in lowered:
                findings.append(
                    _finding("extract", f"chapter {ref.number} still contains markup ({marker!r})")
                )
                break
        if "http://" in lowered or "https://" in lowered:
            findings.append(
                _finding(
                    "chrome",
                    f"chapter {ref.number} contains a url: page furniture usually does",
                    blocking=False,
                )
            )
        if not str(ch.title or "").strip():
            findings.append(_finding("identity", f"chapter {ref.number} has no title", blocking=False))
        samples.append(
            {
                "number": ref.number,
                "title": ch.title,
                "url": ref.url,
                "chars": ch.body.char_count,
                "blocks": len(ch.body.blocks),
                "text": text[:SAMPLE_CHARS] + ("\n\n[…sample cut…]" if len(text) > SAMPLE_CHARS else ""),
            }
        )
    if pr is not None and len(refs) > max_chapters:
        findings.append(
            _finding("coverage", f"{len(refs)} references found, {max_chapters} executed", blocking=False)
        )

    bulk_note = "none offered"
    try:
        links = adapter.bulk_links(probe_fetch, pr.meta) if pr is not None else ()
    except Exception as e:
        links = ()
        findings.append(_finding("bulk", f"bulk_links() raised {type(e).__name__}: {e}"))
    shown = [link for link in links if link.url in probe_fetch.by_url]
    if links and not shown:
        findings.append(
            _finding(
                "bulk",
                f"the whole-novel file ({links[0].url}) is not in the evidence, so the bulk path "
                "was not exercised - the reviewer is told, and it is not a refusal",
                blocking=False,
            )
        )
    if shown:
        try:
            bulk = adapter.bulk(ReplayFetcher(pages), pr.meta)
            if bulk is None:
                findings.append(_finding("bulk", "bulk_links() offered a file bulk() could not return"))
            else:
                chapters = list(adapter.bulk_chapters(bulk))
                if not chapters:
                    findings.append(_finding("bulk", "bulk() parsed zero chapters"))
                bulk_note = f"{len(chapters)} chapters from {bulk.url}"
                if pr is not None:
                    for problem in cross_check(pr, bulk):
                        findings.append(_finding("bulk", problem))
        except Exception as e:
            findings.append(_finding("bulk", f"bulk() raised {type(e).__name__}: {e}"))

    if probe_fetch.missing:
        said = (
            "the adapter fetched "
            f"{len(probe_fetch.missing)} url(s) it was never shown, e.g. {probe_fetch.missing[:3]}"
        )
        # If a chapter came back, the URLs that were missing are the evidence running out on a long
        # book. If nothing came back, the adapter is asking for pages that do not exist, and that is
        # the failure worth stopping for.
        findings.append(_finding("invented_urls", said, blocking=not samples))
    offsite = sorted({host_of(u) for u in probe_fetch.asked if host_of(u) and host_of(u) != seed_host})
    if offsite:
        findings.append(
            _finding(
                "allowlist",
                f"it fetches off-seed hosts {offsite}: they must be on the allowlist",
                blocking=False,
            )
        )

    blocking = [f for f in findings if f["blocking"]]
    return {
        "ok": not blocking,
        "loaded": True,
        "site_id": adapter.site_id,
        "adapter_version": adapter.adapter_version,
        "hosts": list(adapter.hosts),
        "politeness": tier,
        "digest": sha256(source),
        "probe": None if pr is None else probe_summary(pr, adapter),
        "samples": samples,
        "bulk": bulk_note,
        "fetched": len(probe_fetch.asked),
        "evidence": len(pages),
        "findings": findings,
    }
