"""The scrape contract, shared by the mock VM and the real guest agent."""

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

DEFAULT_LIMIT = 10_000

FETCH_GRACE_S = 30.0

MODEL_PROBE_TIMEOUT_S = 30.0


def key_sha256(key: object) -> str:
    """The digest of a model key, and never the key."""
    raw = str(key or "").strip().encode("utf-8")
    return hashlib.sha256(raw).hexdigest() if raw else ""


def model_probe(
    models_url: str, api_key: object, *, timeout_s: float = MODEL_PROBE_TIMEOUT_S, blocked: str = ""
) -> dict:
    """Ask the model router, from inside this box, with this box's own key."""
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
    """The one definition of "which allowlist is applied right now"."""
    cleaned = sorted({str(d).strip().lower() for d in list(domains) if str(d).strip()})
    return hashlib.sha256(json.dumps(cleaned).encode()).hexdigest()


def router_sha256(host: str, addrs: object, port: int) -> str:
    """The one definition of "which router exception is installed right now"."""
    cleaned = sorted({str(a).strip() for a in list(addrs) if str(a).strip()})
    return hashlib.sha256(
        json.dumps({"host": str(host or "").strip().lower(), "addrs": cleaned, "port": int(port)}).encode()
    ).hexdigest()


def installed_router_sha(healthz: object) -> str:
    """The digest of the router exception this guest's **ruleset** holds, from a `/guest/healthz` body."""
    if not isinstance(healthz, dict):
        return ""
    egress = (healthz.get("firewall") or {}).get("egress") or {}
    return str(egress.get("router_sha256") or "").strip().lower()


def host_of(url: str) -> str:
    return (urlparse(url or "").hostname or "").lower()


def chapter_json(ch: Any, *, raw: bool = False) -> dict:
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
    """One scrape operation, returned as the submit-listener body."""
    url = str(payload.get("url") or "")
    cap = int(payload.get("limit") or limit or DEFAULT_LIMIT)
    budget = float(payload.get("budget_s") or budget_s or 0) or None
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
        pace.floor(host, asked_tier)
        walked.add(host)
        polite_request(pace, host, sleep)

    if pr.bulk_links and str(payload.get("mode", "bulk")) == "bulk":
        body["mode"] = "bulk"
        for host in sorted({host_of(link.url) for link in pr.bulk_links}):
            polite(host)
        bulk = adapter.bulk(fetch, pr.meta)
        body["bulk_b64"] = base64.b64encode(bulk.raw).decode()
        for ch in adapter.bulk_chapters(bulk):
            body["chapters"].append(chapter_json(ch))
    else:
        body["mode"] = "chapters"
        wanted = payload.get("chapters")
        refs = [r for r in pr.numbered if wanted is None or r.number in wanted]
        for ref in refs[:cap]:
            host = host_of(ref.url)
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

EVIDENCE_PAGES = 8
EVIDENCE_PAGE_BYTES = 400_000
SAMPLE_CHAPTERS = 3
RESERVED_OTHER = 2
SAMPLE_CHARS = 4_000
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
    """Wait the tier's interval, then count the request."""
    if pace.domain(host).seen_before:
        wait = pace.wait_seconds(host)
        if wait == float("inf"):
            raise Blocked(f"https://{host}/", None, f"{host} is paced out (blocked tier)")
        if wait > 0:
            sleep(wait)
    pace.record_request(host)


def page_links(html: str, base: str) -> list[str]:
    """Same-host links in document order, deduplicated, junk extensions dropped."""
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
    """Is `url` in the seed's directory, or in the directory above it?"""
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
    """Fetch the handful of pages an adapter has to be written against, without an adapter."""
    if not seed_url:
        raise ValueError("collect_evidence needs a url")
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
            stopped = f"{host} is paced out (blocked tier): fetched {len(pages)} page(s)"
            break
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
    """The pace report for the host this operation actually asked, not whichever entry the box has first."""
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
    """A Fetcher over pages somebody already fetched."""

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
    """Execute a drafted adapter over the pages it was written from, and report what came out."""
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
