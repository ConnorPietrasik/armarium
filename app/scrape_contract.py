"""The scrape contract, shared by the mock VM and the real guest agent."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import math
import re
import threading
import time
from collections.abc import Callable, Sequence
from html import unescape
from typing import Any
from urllib.parse import urljoin

import httpx

from adapters.base import (
    Adapter,
    Blocked,
    BulkLink,
    ChapterRef,
    Fetched,
    Fetcher,
    FetchError,
    NovelMeta,
    ProbeResult,
    cross_check,
    host_of,
)
from adapters.registry import SITE_ID_MAX, Registry, check_source, sha256
from app.guest.browser import BrowserBusy, NoBrowser
from app.pacing import Pacer
from app.text.encoding import decode_bytes
from app.text.normalize import ZERO_WIDTH, word_count
from app.text.numerals import RE_BARE, RE_NUM, RE_PREFIX, ChapterTitle, parse_chapter_title

DEFAULT_LIMIT = 10_000

FETCH_GRACE_S = 30.0

MODEL_PROBE_TIMEOUT_S = 30.0

# The status the guest answers a rejection with — a refused draft on `/guest/adapter`, a request it will
# not run on `/guest/adapter/check`. Named here because both halves of that conversation need it: the
# guest raises it and the app decides what to do about it, and the difference between "the box said no"
# and "the box did not answer" is the whole of what the app may conclude. This module is the contract
# both sides already share and both images ship.
GUEST_REFUSED_S = 422


def key_sha256(key: object) -> str:
    """The digest of a model key, and never the key."""
    raw = str(key or "").strip().encode("utf-8")
    return hashlib.sha256(raw).hexdigest() if raw else ""


def model_probe(models_url: str, api_key: object, *, timeout_s: float = MODEL_PROBE_TIMEOUT_S, blocked: str = "") -> dict:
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
        out["reason"] = "this box has no model key in its environment, so no agent it spawns can call the router"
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
            "key the fleet uses now. Copy the new value into .env and rebuild the guest — "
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


def site_id_for(url: str) -> str:
    """A deterministic site id from a URL's host: `shape-a.example` -> `shape_a_example`. As long as
    the host is, and no longer than a shelf file can be named.
    """
    host = host_of(url)
    if not host:
        raise ValueError(f"{url!r} names no host")
    slug = re.sub(r"[^a-z0-9]+", "_", host).strip("_")
    if not slug or slug[0].isdigit():
        slug = f"site_{slug}"
    return slug[:SITE_ID_MAX]


def router_sha256(host: str, addrs: object, port: int) -> str:
    """The one definition of "which router exception is installed right now"."""
    cleaned = sorted({str(a).strip() for a in list(addrs) if str(a).strip()})
    return hashlib.sha256(json.dumps({"host": str(host or "").strip().lower(), "addrs": cleaned, "port": int(port)}).encode()).hexdigest()


def router_exceptions(raw) -> list[dict]:
    """The pushed exceptions as a list, from either file shape: `{"exceptions": [...]}` or a legacy
    single `{"host", "addrs", "port"}` object. Entries without a host or addresses are dropped."""
    if not isinstance(raw, dict):
        return []
    items = raw.get("exceptions") if isinstance(raw.get("exceptions"), list) else None
    if items is None:
        items = [raw] if raw.get("host") and raw.get("addrs") else []
    out: list[dict] = []
    for item in items:
        if not isinstance(item, dict) or not str(item.get("host") or "").strip():
            continue
        addrs = [str(a).strip() for a in (item.get("addrs") or []) if str(a).strip()]
        if not addrs:
            continue
        try:
            port = int(item.get("port") or 443)
        except TypeError, ValueError:
            continue
        # Keep the rest of the entry (note, pushed_utc, ...) so a reload that
        # rewrites the file does not strip the metadata of surviving entries.
        entry = {"host": str(item["host"]).strip(), "addrs": addrs, "port": port}
        entry.update({k: v for k, v in item.items() if k not in entry})
        out.append(entry)
    return out


def router_sha256_set(exceptions) -> str:
    """The digest of a whole set of router exceptions: order-independent, per-exception addrs sorted.

    A set of one is the single exception's digest, so the one-router world is unchanged."""
    entries = [
        {"host": str(e["host"]).strip().lower(), "addrs": sorted({str(a).strip() for a in e["addrs"]}), "port": int(e["port"])}
        for e in sorted(router_exceptions({"exceptions": list(exceptions)}), key=lambda e: (str(e["host"]).lower(), int(e["port"])))
    ]
    if len(entries) == 1:
        return router_sha256(entries[0]["host"], entries[0]["addrs"], entries[0]["port"])
    return hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest()


def installed_router_sha(healthz: object) -> str:
    """The digest of the router exception this guest's **ruleset** holds, from a `/guest/healthz` body.

    With a set of exceptions this is the set digest (`router_sha256_set`); with one, the single
    exception's digest — the two agree when the set holds exactly that one exception."""
    if not isinstance(healthz, dict):
        return ""
    egress = (healthz.get("firewall") or {}).get("egress") or {}
    return str(egress.get("router_sha256") or "").strip().lower()


def installed_router_exceptions(healthz: object) -> list[dict]:
    """The exceptions the guest's **ruleset** holds, each with its own `sha256`, from `/guest/healthz`."""
    if not isinstance(healthz, dict):
        return []
    egress = (healthz.get("firewall") or {}).get("egress") or {}
    items = egress.get("router_exceptions")
    return [dict(e) for e in items if isinstance(e, dict)] if isinstance(items, list) else []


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
        "chapters": [{"number": c.number, "title": c.title, "kind": c.kind, "url": c.url} for c in pr.chapters],
        "bulk_links": [link.url for link in pr.bulk_links],
        "warnings": list(pr.warnings),
    }


# A cached probe is an optimisation, not a record: after a week the chapter list may have
# moved, so a stale entry is a miss and the visit probes fresh.
PROBE_CACHE_TTL_S = 7 * 24 * 3600


def probe_key(adapter: Adapter, url: str) -> str:
    return f"{adapter.site_id}@{adapter.adapter_version}\0{url}"


def _list_or_empty(value: object) -> list:
    """A probe's collections are tuples in the contract; anything else caches as empty."""
    return list(value) if isinstance(value, (list, tuple)) else []


def _is_json_safe(value: object) -> bool:
    """Only what `json.dumps` writes as strict JSON: no sets, objects, or non-finite floats.

    `extra` is adapter-supplied, so one unserialisable value must not poison the whole cache
    file: the write side drops such entries, and the read side rejects entries carrying them.
    """
    if value is None or isinstance(value, (str, bool, int)):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, (list, tuple)):
        return all(_is_json_safe(item) for item in value)
    if isinstance(value, dict):
        return all(isinstance(key, str) and _is_json_safe(item) for key, item in value.items())
    return False


def probe_to_dict(pr: ProbeResult, *, fetched_at: float | None = None) -> dict:
    # Tolerate a sloppy adapter's None collections and entries without a url: the cache is an
    # optimisation, and a probe that succeeded must not fail on its own serialisation.
    chapters = []
    for c in _list_or_empty(pr.chapters):
        if not getattr(c, "url", None):
            continue
        chapters.append(
            {
                "url": c.url,
                "number": getattr(c, "number", None),
                "title": getattr(c, "title", ""),
                "kind": getattr(c, "kind", "chapter"),
                "marker": getattr(c, "marker", None),
            }
        )
    bulk_links = []
    for b in _list_or_empty(pr.bulk_links):
        if not getattr(b, "url", None):
            continue
        bulk_links.append({"url": b.url, "host": getattr(b, "host", ""), "note": getattr(b, "note", "")})
    return {
        "fetched_at": time.time() if fetched_at is None else fetched_at,
        "meta": {
            "source_url": pr.meta.source_url,
            "title": pr.meta.title,
            "author": pr.meta.author,
            "synopsis": pr.meta.synopsis,
            "tags": _list_or_empty(pr.meta.tags),
            "status": pr.meta.status,
            "size_hint": pr.meta.size_hint,
            "cover_url": pr.meta.cover_url,
            "extra": {
                key: value
                for key, value in (pr.meta.extra.items() if isinstance(pr.meta.extra, dict) else ())
                if isinstance(key, str) and _is_json_safe(value)
            },
        },
        "chapters": chapters,
        "bulk_links": bulk_links,
        "warnings": _list_or_empty(pr.warnings),
    }


def cache_probe(probe_cache: dict | None, adapter: Adapter, url: str, pr: ProbeResult, *, lock: threading.Lock | None = None) -> None:
    """Store a fresh probe for later visits. Best-effort: a failed store never fails the probe.

    Callers sharing the cache across threads pass the lock the saver also holds, so a write
    cannot land in the middle of a save's prune scan.
    """
    if probe_cache is None:
        return
    with contextlib.ExitStack() as stack:
        if lock is not None:
            stack.enter_context(lock)
        with contextlib.suppress(AttributeError, KeyError, TypeError, ValueError):
            probe_cache[probe_key(adapter, url)] = probe_to_dict(pr)


def prune_probe_cache(cache: dict, *, now: float | None = None) -> dict:
    """Only the entries a visit could still use: expired or unreadable ones are dropped, so the
    file stays bounded by the TTL instead of growing with every novel ever probed."""
    if not isinstance(cache, dict):
        return {}
    return {k: v for k, v in cache.items() if probe_from_dict(v, now=now) is not None}


def _chapter_from_dict(data: object) -> ChapterRef | None:
    if not isinstance(data, dict):
        return None
    url = data.get("url")
    number = data.get("number")
    title = data.get("title")
    kind = data.get("kind")
    marker = data.get("marker")
    if not isinstance(url, str) or not url:
        return None
    if number is not None and (not isinstance(number, int) or isinstance(number, bool)):
        return None
    if title is not None and not isinstance(title, str):
        return None
    if kind is not None and not isinstance(kind, str):
        return None
    if marker is not None and not isinstance(marker, str):
        return None
    return ChapterRef(url=url, number=number, title=title or "", kind=kind or "chapter", marker=marker)


def _bulk_link_from_dict(data: object) -> BulkLink | None:
    if not isinstance(data, dict):
        return None
    url = data.get("url")
    host = data.get("host")
    note = data.get("note")
    if not isinstance(url, str) or not url:
        return None
    if host is not None and not isinstance(host, str):
        return None
    if note is not None and not isinstance(note, str):
        return None
    return BulkLink(url=url, host=host or "", note=note or "")


def probe_from_dict(data: object, *, now: float | None = None, ttl_s: float = PROBE_CACHE_TTL_S) -> ProbeResult | None:
    if not isinstance(data, dict):
        return None
    fetched_at = data.get("fetched_at")
    if not isinstance(fetched_at, (int, float)) or isinstance(fetched_at, bool) or not math.isfinite(fetched_at):
        return None  # entries written before the timestamp existed are stale by definition
    at = time.time() if now is None else now
    if fetched_at > at or at - fetched_at > ttl_s:
        return None  # a timestamp from the future is as unreadable as a stale one
    try:
        meta = data["meta"]
        chapters = data["chapters"]
        bulk_links = data.get("bulk_links", [])
        warnings = data.get("warnings", [])
        if (
            not isinstance(meta, dict)
            or not isinstance(chapters, list)
            or not isinstance(bulk_links, list)
            or not isinstance(warnings, list)
        ):
            return None
        source_url = meta["source_url"]
        if not isinstance(source_url, str) or not source_url:
            return None
        for field in ("title", "author", "synopsis", "status", "size_hint", "cover_url"):
            if (value := meta.get(field)) is not None and not isinstance(value, str):
                return None
        tags = meta.get("tags", [])
        if tags is None:
            tags = ()
        if not isinstance(tags, (list, tuple)) or not all(isinstance(tag, str) for tag in tags):
            return None
        extra = meta.get("extra", {})
        if extra is None:
            extra = {}
        if not isinstance(extra, dict) or not all(isinstance(key, str) and _is_json_safe(value) for key, value in extra.items()):
            return None
        if not all(isinstance(w, str) for w in warnings):
            return None
        built_chapters = [_chapter_from_dict(c) for c in chapters]
        built_links = [_bulk_link_from_dict(b) for b in bulk_links]
        if any(c is None for c in built_chapters) or any(b is None for b in built_links):
            return None
        return ProbeResult(
            meta=NovelMeta(
                source_url=source_url,
                title=meta.get("title"),
                author=meta.get("author"),
                synopsis=meta.get("synopsis"),
                tags=tuple(tags),
                status=meta.get("status"),
                size_hint=meta.get("size_hint"),
                cover_url=meta.get("cover_url"),
                extra=dict(extra),
            ),
            chapters=tuple(built_chapters),
            bulk_links=tuple(built_links),
            warnings=tuple(warnings),
        )
    except KeyError, TypeError, ValueError, AttributeError:
        return None


def run_scrape(
    adapter: Adapter,
    fetch: Fetcher,
    payload: dict,
    *,
    pacer: Pacer | None = None,
    limit: int | None = None,
    budget_s: float | None = None,
    sleep: Callable[[float], None] = time.sleep,
    probe_cache: dict | None = None,
    probe_cache_lock: threading.Lock | None = None,
) -> dict:
    """One scrape operation, returned as the submit-listener body."""
    url = str(payload.get("url") or "")
    cap = int(payload.get("limit") or limit or DEFAULT_LIMIT)
    budget = float(payload.get("budget_s") or budget_s or 0) or None
    walked: set[str] = set()
    pace = pacer or Pacer()
    started = float(pace.clock())

    def polite(host: str) -> None:
        if not host:
            return  # a url with no host is the probe's problem, not a site the ledger knows
        polite_request(pace, host, sleep)

    # A visit that only wants chapters a previous probe already resolved does not re-fetch the
    # chapter list: probe -> chapter -> probe -> chapter is a pattern no reader has. The cache
    # is used only when every wanted number is in it and it is younger than `PROBE_CACHE_TTL_S`;
    # a miss probes fresh and refreshes it. Bulk
    # always probes, since the download links are the point of the visit.
    wanted = payload.get("chapters")
    pr: ProbeResult | None = None
    if probe_cache is not None and wanted and str(payload.get("mode", "bulk")) != "bulk":
        cached = probe_from_dict(probe_cache.get(probe_key(adapter, url)), now=time.time())
        if cached is not None:
            have = {c.number for c in cached.numbered}
            if all(isinstance(n, int) and n in have for n in wanted):
                pr = cached
    if pr is None:
        # The chapter list is a request to the site like any other, and the one that used to slip
        # past the pacer: it landed with no gap at all after the previous chapter.
        probe_host = host_of(url)
        polite(probe_host)
        pr = adapter.probe(fetch, url)
        if probe_host:
            walked.add(probe_host)
        cache_probe(probe_cache, adapter, url, pr, lock=probe_cache_lock)
    body: dict[str, Any] = {
        "novel_id": payload.get("novel_id"),
        "source_url": pr.meta.source_url,
        "adapter": f"{adapter.site_id}@{adapter.adapter_version}",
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

    if pr.bulk_links and str(payload.get("mode", "bulk")) == "bulk":
        body["mode"] = "bulk"
        # The file comes from one of these hosts and nobody knows which until it arrives, so the
        # visit waits the longest debt among them and then charges only the host that answered.
        hosts = {host_of(url), *(host_of(link.url) for link in pr.bulk_links)}
        wait = max((pace.owed(host) for host in hosts), default=0.0)
        if wait > 0:
            sleep(wait)
        # A whole-novel file is bytes, not a DOM, so it is never rendered whatever the site needs.
        bulk = adapter.bulk(fetch.bytes_only(), pr.meta)
        served = host_of(str(bulk.url))
        if served:
            pace.settle(served)
            walked.add(served)
        body["bulk_b64"] = base64.b64encode(bulk.raw).decode()
        chs = adapter.bulk_chapters(bulk)
        for ch in chs:
            body["chapters"].append(chapter_json(ch))
        if chs:
            # The next ask to any of these hosts should be shaped by the chapters this book
            # actually weighs, not by the nominal chapter — whichever host served the file.
            average = sum(word_count(ch.text) for ch in chs) // len(chs)
            for host in sorted(walked):
                pace.note_words(host, average)
    else:
        body["mode"] = "chapters"
        refs = [r for r in pr.numbered if wanted is None or r.number in wanted]
        for ref in refs[:cap]:
            host = host_of(ref.url)
            room = None
            if budget is not None and body["chapters"]:
                room = budget - (float(pace.clock()) - started) - FETCH_GRACE_S
            wait = pace.reserve_if(host, by=room) if room is not None else pace.reserve(host)
            if wait < 0:
                body["meta"]["visit_stopped"] = (
                    f"time budget {budget:.0f}s: fetched {len(body['chapters'])} of {min(cap, len(refs))} pages this visit"
                )
                break
            if wait > 0:
                sleep(wait)
            pace.record_sent(host)
            walked.add(host)
            ch = adapter.chapter(fetch, ref)
            pace.note_words(host, word_count(ch.text))
            body["chapters"].append(chapter_json(ch, raw=True))
    body["pacing"] = pacing_for(pace, url, walked)
    return body


# --- evidence, and the acceptance of a drafted adapter -----------------------

EVIDENCE_PAGES = 8
SAMPLE_CHAPTERS = 3
RESERVED_OTHER = 2
REPLAY_SLACK = 6
# A page fetched because a draft asked for it is never walked onwards from: the walk is for finding
# the book's shape, and a page whose only reason to be here is one draft's guess about a continuation
# has no business expanding into a crawl.
NO_EXPANSION = 99
# No chapter is cut into more pages than this. "(2024/2025)" in a title is a year range and not a
# piece of a chapter, and the only thing that tells the two apart is that a piece count is small.
MAX_PARTS = 99

_TAG = re.compile(r"<[^>]+>")
_SCRIPTISH = re.compile(r"<(script|style)\b.*?</\1>", re.S | re.I)
# "(1/2)", "（2/3）", "[3/9]": a page telling the reader which piece of a chapter it is. Only ever
# read out of a heading or the title, where a site puts it and nowhere else.
_PART_BRACKET = re.compile(r"[（(\[【]\s*(\d{1,4})\s*(?:/|of|／)\s*(\d{1,4})\s*[）)\]】]", re.I)
_PART_PAGE = re.compile(r"第\s*(\d{1,4})\s*[页頁]\s*[,，/]\s*共\s*(\d{1,4})\s*[页頁]")
_HEADING = re.compile(r"<(h1|title)\b[^>]*>(.*?)</\1>", re.S | re.I)
# A line that is a chapter heading of its own and nothing else: the label at the front, then either the
# end of the line or a separator and a title carrying no sentence punctuation. The numbers and the marks
# are numerals' own; which of the lines that match name a chapter is `parse_chapter_title`'s call, not a
# second rule here.
#
# The separator is what keeps prose out. `第二章讲的是主角的成长` opens on a label and carries on talking,
# and nothing but the absence of a separator between the two says so; every heading a site prints puts
# one there, a space or a colon or a full stop. A separator may be any of the marks a title may not hold,
# so `Chapter 12. The long road` reads and `第12章：就地落户` reads, and the bare-number form needs no
# second one because its label already ends in one.
#
# Both bounds sit far above any heading anyone writes. Their only work is the backstop: a wrapped prose
# paragraph runs past either.
_CHAPTER_TITLE_MAX = 120
_CHAPTER_LINE_MAX = 160
_HEADING_TITLE = r"[^\n.!?.,;:。！？，；：]"
_HEADING_SEP = r"[\s:：、\-—·.!?.,;。！？，；：]"
_CHAPTER_LABEL = rf"(?:{RE_NUM.pattern}|{RE_BARE.pattern.removeprefix(r'^\s*')})"
_CHAPTER_LINE = re.compile(
    rf"^\s*(?:{_CHAPTER_LABEL}(?:{_HEADING_SEP}+{_HEADING_TITLE}{{0,{_CHAPTER_TITLE_MAX}}}|)"
    rf"|{RE_PREFIX.pattern.removeprefix(r'^\s*')}{_HEADING_TITLE}{{0,{_CHAPTER_TITLE_MAX}}})"
    r"\s*$",
    re.I,
)
# The page's own next-page pointer, in the forms a reader's JavaScript or a pager link takes.
# A page that calls itself part *i* of *N* and names nothing after it is a claim the pipeline cannot
# corroborate, so the refusal below is an observation there and not a blocking finding.
_NEXT_VAR = re.compile(r"""nextUrl\s*[:=]\s*['"]([^'"]+)['"]""", re.I)
# `rel` as an attribute of its own: the whitespace before it is what keeps `href="...?rel=next"` and
# a quoted value that happens to start with `rel=next` from counting as this chapter's next page.
_REL_NEXT = re.compile(r"""\srel\s*=\s*["']?next\b""", re.I)
# The pager link's whole label, not a prose mention of 下一页 somewhere inside a longer sentence.
_NEXT_TEXT = re.compile(r"^\s*下[一]?[页頁]")
_ANCHOR = re.compile(r"(<a\b[^>]*>)(.*?)</a>", re.S | re.I)
# The leading class or slash: bare `href` also matches the tail of `data-href`, which is another
# element's url and not this link's.
_HREF_IN = re.compile(r"""[\s/]href\s*=\s*["']([^"']+)["']""", re.I)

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
    """Claim this host's slot, wait for it, and go."""
    wait = pace.reserve(host)
    if wait > 0:
        sleep(wait)
    pace.record_sent(host)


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
    budget_s: float | None = None,
    render: bool = False,
    sleep: Callable[[float], None] = time.sleep,
    extra: Sequence[str] = (),
) -> dict:
    """Fetch the handful of pages an adapter has to be written against, without an adapter.

    `render` keeps the DOM the browser left beside each page's bytes — a second request per page, and
    the only ground truth there is about a site that serves a machine a permutation and a reader a
    book. The drafting pipeline asks for it on every walk.

    `extra` is the other way round: urls a draft already asked for and the evidence did not hold, so
    they are fetched and nothing else is walked. A site that splits one chapter over several pages is
    why this exists — the directory links the first piece of each chapter and nothing else, so a walk
    can never find the second piece on its own, and a draft that stitches cannot be graded at all.
    """
    if not seed_url:
        raise ValueError("collect_evidence needs a url")
    wanted = [str(u).strip() for u in (extra or ()) if str(u).strip()]
    pace = pacer or Pacer()
    started = float(pace.clock())
    tried: set[str] = set()
    pages: list[dict[str, Any]] = []
    prefix_q: list[tuple[str, int]] = []
    other_q: list[tuple[str, int]] = []
    seed_host = host_of(seed_url)
    if wanted:
        # A top-up answers a draft's guess about one continuation, so it stays on the book's own
        # host: a typo in a URL is the usual reason one comes back off it, and the guest is the one
        # box that can reach the internet. What is refused is recorded, not swallowed.
        for url in dict.fromkeys(wanted):
            if seed_host and host_of(url) != seed_host:
                pages.append(
                    {
                        "name": _name_for(url, len(pages) + 1),
                        "url": url,
                        "outside": True,
                        "asked_for": True,
                        # No status: the request never went out, and there is no answer here — a
                        # number in this field would be a refusal the site never gave.
                        "status": None,
                        "error": f"{host_of(url) or url} is not {seed_host}: a top-up only asks the site's own host",
                        "depth": NO_EXPANSION,
                    }
                )
                continue
            prefix_q.append((url, NO_EXPANSION))
        limit = max(int(limit), len(prefix_q))
    else:
        prefix_q.append((seed_url, 0))
        if seed_url.endswith(".html") or "." in seed_url.rsplit("/", 1)[-1]:
            prefix_q.append((seed_url.rsplit("/", 1)[0] + "/", 0))
    stopped = ""
    attempts = 0
    #: the last url a request went to, for the pace report. It has its own name because a top-up that
    #: fetches nothing must not report on whatever url the loop above happened to leave bound.
    asked_url = seed_url
    max_requests = limit + 4
    while (prefix_q or other_q) and len([p for p in pages if p.get("text")]) < limit and attempts < max_requests:
        reserve = RESERVED_OTHER if limit >= 5 else 0
        if prefix_q and (len(pages) < limit - reserve or not other_q):
            url, depth = prefix_q.pop(0)
        elif other_q:
            url, depth = other_q.pop(0)
        else:
            break
        asked_url = url
        outside = url not in {seed_url, seed_url.rsplit("/", 1)[0] + "/"} and not _same_prefix(url, seed_url)
        if url in tried:
            continue
        tried.add(url)
        attempts += 1
        host = host_of(url)
        if host:
            room = None
            if budget_s and pages:
                room = budget_s - (float(pace.clock()) - started) - FETCH_GRACE_S
            wait = pace.reserve_if(host, by=room) if room is not None else pace.reserve(host)
            if wait < 0:
                stopped = f"time budget {budget_s:.0f}s: fetched {len(pages)} page(s)"
                break
            if wait > 0:
                sleep(wait)
            pace.record_sent(host)
        try:
            got = fetch.fetch(url)
            render_error = ""
            # A page the site refused to give is not a page. Its error body is somebody's 404 template,
            # and a draft shown it as evidence would stitch it into a chapter and be graded on that.
            # Status 0 is the browser tier, which has no status to check.
            if got.status and not 200 <= got.status < 300:
                pages.append(
                    {
                        "name": _name_for(url, len(pages) + 1),
                        "url": url,
                        "outside": outside,
                        "asked_for": url in wanted,
                        "status": got.status,
                        "error": f"the site answered {got.status}",
                        "depth": depth,
                    }
                )
                continue
            # Markup with no words in it is a page whose words are JavaScript, so script and style
            # text is stripped before the count. Rendering is the only way an adapter for this site
            # can be written at all: the emptiness is the evidence. The gate is `installed`, not the
            # browser's presence — a guest always carries the object; the binary may be missing.
            markup = _TAG.sub(" ", _SCRIPTISH.sub(" ", decode_bytes(got.body).text))
            browser = getattr(fetch, "browser", None)
            can_render = browser is not None and getattr(browser, "installed", True)
            raw_body = got.body
            rendered_body = None
            words_in_bytes = word_count(markup)
            if not words_in_bytes and can_render:
                if host:
                    # the render is a second request to the same host: it waits its own turn and is
                    # charged like one
                    wait = pace.reserve(host)
                    if wait > 0:
                        sleep(wait)
                    pace.record_sent(host)
                rendered_body = fetch.fetch(url, browser=True).body
            elif render and can_render and host:
                try:
                    # The same page again through the browser: what the bytes say and what the page
                    # shows are two answers, and a site that reorders or injects with JavaScript has both.
                    wait = pace.reserve(host)
                    if wait > 0:
                        sleep(wait)
                    pace.record_sent(host)
                    dom = fetch.fetch(url, browser=True)
                    rendered_body = dom.body
                except (FetchError, NoBrowser, BrowserBusy) as e:
                    render_error = f"{type(e).__name__}: {e}"
        except Blocked as e:
            if not [p for p in pages if p.get("text")]:
                raise
            pages.append(
                {
                    "name": _name_for(url, len(pages) + 1),
                    "url": url,
                    "outside": outside,
                    "asked_for": url in wanted,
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
                    "asked_for": url in wanted,
                    "status": e.status or 0,
                    "error": str(e),
                    "depth": depth,
                }
            )
            continue
        decoded = decode_bytes(raw_body)
        text = decoded.text
        if rendered_body is not None and not words_in_bytes:
            # the bytes were a shell: what a reader gets is the DOM, and that is the page's text
            text = decode_bytes(rendered_body).text
        page: dict[str, Any] = {
            "name": _name_for(url, len(pages) + 1),
            "url": url,
            "outside": outside,
            "asked_for": url in wanted,
            "status": got.status or None,
            "encoding": decoded.encoding,
            "bytes": len(got.body),
            "chars": len(text),
            "depth": depth,
            "text": text,
            "raw_b64": base64.b64encode(raw_body).decode(),
        }
        if rendered_body is not None:
            page["rendered"] = True
            page["bytes_empty"] = not words_in_bytes
            page["rendered_chars"] = len(decode_bytes(rendered_body).text)
            page["rendered_b64"] = base64.b64encode(rendered_body).decode()
        elif render_error:
            page["render_error"] = render_error
        pages.append(page)
        if host:
            # What a visitor reads here is a list of links, not a book: nothing to read, so the next
            # ask is sized off the floor and not off 30,000 words of chapter titles.
            pace.note_words(host, 0)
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
            "asked_for": wanted,
            "collected_utc": time.time(),
        },
        "pacing": pacing_for(pace, asked_url, {host_of(str(p.get("url") or "")) for p in pages if p.get("url")}),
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
    """A Fetcher over pages somebody already fetched.

    A page can be in the set twice over: the bytes the site answered with, and the DOM its own
    JavaScript left behind. `browser=True` asks for the second, and a draft that asks for a page
    nobody rendered is told so — handing it the bytes instead would grade the browser tier against
    the one copy of the page it says it cannot read.
    """

    def __init__(self, pages: list[dict], *, cap: int | None = None, browser: bool = False) -> None:
        self.by_url: dict[str, bytes] = {}
        self.rendered: dict[str, bytes] = {}
        self.browser = bool(browser)
        for page in pages:
            raw = base64.b64decode(str(page.get("raw_b64") or "")) if page.get("raw_b64") else b""
            if not raw and page.get("text"):
                raw = str(page["text"]).encode("utf-8")
            if raw:
                self.by_url[str(page["url"])] = raw
            dom = base64.b64decode(str(page.get("rendered_b64") or "")) if page.get("rendered_b64") else b""
            if dom:
                self.rendered[str(page["url"])] = dom
        self.cap = int(cap) if cap else len(self.by_url) + REPLAY_SLACK
        self.asked: list[str] = []
        self.missing: list[str] = []

    def fetch(self, url: str, *, headers: dict | None = None, browser: bool | None = None) -> Fetched:
        self.asked.append(url)
        if len(self.asked) > self.cap:
            raise FetchError(url, None, f"replay budget ({self.cap} fetches) exhausted")
        render = self.browser if browser is None else bool(browser)
        pool, absent = (self.rendered, "not rendered in the evidence set") if render else (self.by_url, "not in the evidence set")
        raw = pool.get(url)
        if raw is None:
            self.missing.append(url)
            raise FetchError(url, None, absent)
        return Fetched(url=url, status=200, body=raw, headers={"content-type": "text/html; charset=utf-8"})

    def bytes_only(self) -> ReplayFetcher:
        return self

    def has(self, url: str) -> bool:
        """Is this url in the pool `fetch` serves from — the DOM for a browser tier, the bytes otherwise?"""
        return url in (self.rendered if self.browser else self.by_url)


def _finding(kind: str, detail: str, *, blocking: bool = True) -> dict:
    return {"kind": kind, "detail": detail, "blocking": blocking}


def _visible(html: str) -> str:
    """A page's words, without its markup — the text a reader would be reading."""
    return _TAG.sub(" ", _SCRIPTISH.sub(" ", html))


def _out_of_order(text: str, page: str, *, min_len: int = 12, max_examples: int = 2) -> tuple[int, list[str]]:
    """How many of `text`'s own sentences the rendered page does not have in that order.

    Each paragraph is matched from a cursor that only moves forwards, so a sentence the page repeats
    (a refrain, a teaser) is matched at the occurrence that keeps the order instead of its first
    appearance; a paragraph that can only be found backwards is the permutation being asked about.
    """
    flat = re.sub(r"\s+", "", page)
    if not flat:
        return 0, []
    pos = -1
    broken = 0
    examples: list[str] = []
    for para in (p.strip() for p in re.split(r"\n\s*\n|\n", text)):
        chunk = re.sub(r"\s+", "", para)
        if len(chunk) < min_len:
            continue
        at = flat.find(chunk, max(pos, 0))
        if at >= 0:
            pos = at
            continue
        if flat.find(chunk) >= 0:
            broken += 1
            if len(examples) < max_examples:
                examples.append(f"{para[:24]}… sits before one that came earlier")
    return broken, examples


def _part_of(html: str) -> tuple[int, int] | None:
    """Which piece of a chapter this page says it is, `(i, n)`, or None.

    Read out of the heading and the title only: that is where a site puts it, and a `(1/2)` anywhere
    else in the page is as likely to be a score as a page index. The `<h1>` is read first, because
    that is the line the page prints the chapter in and a title carries the site's own decoration.

    A `(1/1)` counts: a site that numbers its single-page chapters says the whole chapter is one page,
    and that page is still the start of a chapter. Reading it as no marker at all is how a correct
    adapter that walked onto the next chapter's first page and refused it gets told to join it.
    """
    heads = sorted(_HEADING.findall(html or ""), key=lambda m: 0 if m[0].lower() == "h1" else 1)
    for _, heading in heads:
        title = _TAG.sub(" ", heading)
        for rx in (_PART_BRACKET, _PART_PAGE):
            # Every bracket in the heading, not just the first: "(2024/2025)" in front of "(1/2)"
            # is a year range and a piece marker in one line, and reading only the first match
            # throws the piece away with the year.
            for hit in rx.finditer(title):
                i, n = int(hit.group(1)), int(hit.group(2))
                if 1 <= i <= n <= MAX_PARTS:
                    return i, n
    return None


def _next_hrefs(html: str) -> list[str]:
    """Every url this page offers as the chapter's next page: the reader's JS pointer and the pager
    links that say so.

    One reader for both questions is the point: `_points_on` asks whether a page points with these
    same forms, so a blocking finding always names a page `grade` can go and fetch — a pointer in a
    form only the question could see would park a draft on a page nobody was sent to get.
    """
    out: list[str] = []
    if m := _NEXT_VAR.search(html or ""):
        out.append(m.group(1))
    for tag in _ANCHOR.finditer(html or ""):
        # The opening tag only: a `rel=next` in the anchor's own text is not a pointer.
        opening, inner = tag.group(1), tag.group(2)
        href = _HREF_IN.search(opening)
        if href and (_REL_NEXT.search(opening) or _NEXT_TEXT.search(_TAG.sub(" ", inner))):
            out.append(href.group(1))
    return out


def _points_on(html: str) -> bool:
    """Does this page send the reader to another page of the chapter it is on?"""
    return bool(_next_hrefs(html or ""))


_BLOCK_END = re.compile(r"</(?:p|div|h[1-6]|li|tr|blockquote|section|article)\s*>|<br\s*/?>", re.I)


def _flat(text: str) -> str:
    """A stretch of text with everything a declared transform may delete taken out.

    Both sides of every comparison here go through this, because the chapter is the page after the
    adapter's transforms and the page is not. `strip_zero_width` is on the list every adapter is told
    to apply and whitespace collapsing does not reach what it deletes, so without this a correctly
    joined chapter comes back as one that kept nothing.
    """
    return re.sub(r"\s+", "", ZERO_WIDTH.sub("", text))


def _prose(html: str) -> list[str]:
    """A page's own paragraphs, as an extract of it would contain them.

    Block ends break a paragraph; inline tags are spaces inside it, or `<p>a <b>b</b></p>` would
    count as two paragraphs and neither would match the joined text of the chapter.
    """
    flat = _TAG.sub(" ", _BLOCK_END.sub("\n", _SCRIPTISH.sub(" ", html or "")))
    return [p for line in flat.split("\n") if (p := _flat(unescape(line)))]


def _used(text: str, paras: Sequence[str]) -> int:
    """How many of `paras` are in `text`, in order — the pages of a chapter, read as one."""
    flat = _flat(text)
    pos = -1
    kept = 0
    for para in paras:
        at = flat.find(para, max(pos, 0))
        if at >= 0:
            pos = at + len(para)
            kept += 1
    return kept


def _piece_marker(text: str) -> bool:
    """Does this text carry a piece marker the bound believes?

    "(2024/2025)" is a year range and "(1/2)" is a piece, and the only thing that tells them apart is
    that a chapter is not cut into two thousand pages.
    """
    for rx in (_PART_BRACKET, _PART_PAGE):
        for hit in rx.finditer(text):
            if 1 <= int(hit.group(1)) <= int(hit.group(2)) <= MAX_PARTS:
                return True
    return False


def _only_marker(para: str) -> bool:
    """Is this paragraph nothing but a piece marker?

    `(1/2)` on a line of its own is the pager, and a `<br>` inside a heading puts one on a line of its
    own: either way it is furniture. A prose line that *mentions* a ratio is not, and that is the
    difference this draws.
    """
    spent = sum(len(hit.group(0)) for rx in (_PART_BRACKET, _PART_PAGE) for hit in rx.finditer(para))
    return spent > 0 and spent == len(para)


def _headings_of(html: str) -> list[str]:
    """The page's own headings, flattened the way `_prose` flattens them, marker-bearing ones only."""
    out: list[str] = []
    for _, heading in _HEADING.findall(html or ""):
        flat = _flat(unescape(_TAG.sub(" ", heading)))
        if flat and _piece_marker(flat):
            out.append(flat)
    return out


def _is_repeated_heading(para: str, headings: Sequence[str]) -> bool:
    """Is this paragraph the chapter heading with its `(i/N)` on it, or the pager under it?

    Every piece repeats it and every adapter is told to strip it from every piece, so counting it as
    prose the chapter owed is how a correctly joined chapter comes back looking like it lost one.

    Matched against the page's own headings rather than read off the paragraph alone: "(3/5)" in a
    chapter's prose and "(3/5)" as a pager are the same shape to a regex, and only the page saying
    which of its lines is a heading tells them apart. Excusing a paragraph that is not a heading is
    how a chapter that dropped a real one passes.
    """
    if _only_marker(para):
        return True
    return any(h in para for h in headings)


def accept_adapter(
    source: str,
    pages: list[dict],
    *,
    seed_url: str,
    site_id: str = "",
    max_chapters: int = SAMPLE_CHAPTERS,
    rendering: bool | None = None,
    executes: bool,
) -> dict:
    """Execute a drafted adapter over the pages it was written from, and report what came out.

    `rendering` is the answer to "can this box fetch a site that needs a browser": `None` says the
    question is not this box's, and `False` says it fetches and cannot render, so such a draft is
    refused.

    `executes` is this caller's permission to run the draft, and it has no default: grading an adapter
    *is* executing it, so every caller has to arrive at the question on purpose. A caller that passes
    `False` gets a refusal verdict rather than a run, which is the shape every other refusal here
    already has. `test/check_contract.py` fails the build if anything outside the guest passes a truthy
    one.
    """
    from adapters.registry import AdapterRejected, ExecDenied

    findings: list[dict] = []
    problems = check_source(source)
    if problems:
        return {"ok": False, "findings": [_finding("unsafe", p) for p in problems], "loaded": False}

    registry = Registry(executes=executes)
    try:
        adapter = registry.load_text(site_id, source)
    except ExecDenied as e:
        return {"ok": False, "loaded": False, "findings": [_finding("check", str(e))]}
    except AdapterRejected as e:
        return {
            "ok": False,
            "loaded": False,
            "findings": [_finding("contract", f"{e.site_id}: {p}") for p in e.problems],
        }
    # the tier is the adapter's to declare and the fetcher's to honour, exactly as it is in a scrape
    probe_fetch = ReplayFetcher(pages, browser=bool(adapter.needs_browser))

    seed_host = host_of(seed_url)
    if not adapter.matches(seed_url):
        findings.append(_finding("routing", f"matches({seed_url!r}) is false, so no job would ever reach it"))
    hosts = [str(h).lower() for h in adapter.hosts]
    if seed_host and not any(seed_host == h or seed_host.endswith("." + h.lstrip(".")) for h in hosts):
        findings.append(_finding("routing", f"hosts {hosts} do not cover the seed host {seed_host!r}", blocking=False))
    rendered = [str(p.get("url")) for p in pages if p.get("rendered_b64")]
    if adapter.needs_browser and rendering is False:
        findings.append(
            _finding(
                "browser",
                "needs_browser is set and this box has no browser, so every chapter this adapter "
                "fetches would come back empty. Rebuild the guest image, or write the adapter "
                "against plain HTTP.",
            )
        )
    elif adapter.needs_browser and not rendered:
        findings.append(
            _finding(
                "browser",
                "needs_browser is set and the evidence holds no rendered copy of any page, so this "
                "draft was graded against the bytes it says it cannot use",
            )
        )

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
            findings.append(_finding("ordering", _ordering_said(pr.chapters)))
        if len(numbers) != len(set(numbers)):
            findings.append(_finding("ordering", "probe() lists the same chapter number twice"))

    samples: list[dict] = []
    pointed: list[str] = []
    refs = (pr.numbered if pr is not None else []) or []
    if pr is not None and not refs:
        findings.append(_finding("identity", "probe() returned only unnumbered references", blocking=False))
    # Graded against the pages the evidence actually holds. A directory that lists the newest chapters
    # first would otherwise be graded on its last three, none of which were fetched, and the draft
    # would pass on the strength of a probe alone.
    held = [r for r in refs if probe_fetch.has(r.url)]
    graded_refs = (held or refs)[:max_chapters]
    graded_urls = {ref.url for ref in graded_refs}
    # (chapter number, the number its heading names, the heading), reported after the loop: a directory
    # that numbers differently from the book is only visible across two of them.
    neighbours: list[tuple[int, int, str]] = []
    for ref in refs[:max_chapters]:
        if ref.url not in graded_urls:
            # Grading runs over the pages in hand, but a chapter the probe listed first and the
            # evidence cannot serve is named: silent absence is how a draft passes on three
            # chapters of a book it was never shown.
            findings.append(
                _finding(
                    "coverage",
                    f"chapter {ref.number} ({ref.url}) is not among the pages the evidence holds, so it was not graded",
                    blocking=False,
                )
            )
    for ref in graded_refs:
        if not probe_fetch.has(ref.url):
            findings.append(
                _finding(
                    "coverage",
                    f"chapter {ref.number} ({ref.url}) could not be graded: nothing in the evidence answers that url",
                    blocking=False,
                )
            )
            continue
        wanted_before = len(probe_fetch.missing)
        asked_before = len(probe_fetch.asked)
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
            findings.append(_finding("extract", f"chapter {ref.number} came back with {len(stripped)} characters"))
        lowered = stripped.lower()
        for marker in ("<!doctype", "<div", "<span", "<p>", "</p>", "href="):
            if marker in lowered:
                findings.append(_finding("extract", f"chapter {ref.number} still contains markup ({marker!r})"))
                break
        if "http://" in lowered or "https://" in lowered:
            findings.append(
                _finding(
                    "chrome",
                    f"chapter {ref.number} contains a url: page furniture usually does",
                    blocking=False,
                )
            )
        asked_after = probe_fetch.asked[asked_before:]
        others = [u for u in asked_after if u != ref.url]
        pieces = _pieces_of(stripped, probe_fetch, ref.url, asked_after)
        head = _heading_line(stripped, ref.number)
        if head is not None:
            at, line, parsed = head
            if parsed.number == ref.number:
                # A heading for this chapter is furniture, not a wrong boundary, in the two places it can
                # be: as the first line, and in a chapter assembled from several pages, where it is the
                # heading of the piece the adapter failed to strip. One page with prose above its own
                # heading is the slice, and there the prose above it is the chapter before this one's.
                assembled = any(piece["used"] for piece in pieces) or any(not _copies_of(probe_fetch, u) for u in others)
                if not at or assembled:
                    findings.append(
                        _finding(
                            "extract",
                            f"chapter {ref.number} keeps its own heading ({line!r}) in the text: the title carries it",
                            blocking=False,
                        )
                    )
                else:
                    findings.append(
                        _finding(
                            "split",
                            f"chapter {ref.number} keeps {at} line(s) of another chapter above its own "
                            f"heading ({line!r}): a chapter heading is where its chapter starts, so the page is "
                            "a slice of the book rather than a chapter, and everything above it is the chapter "
                            "before this one's",
                        )
                    )
            elif abs(parsed.number - ref.number) == 1:
                # A heading further off is a section break inside the chapter, and calling that a wrong
                # boundary is a guess.
                neighbours.append((ref.number, parsed.number, line))
        if not str(ch.title or "").strip():
            findings.append(_finding("identity", f"chapter {ref.number} has no title", blocking=False))
        # A page numbering itself 1 is the next chapter's. Reading it and refusing it is the join
        # ending, not a piece thrown away — and a site that over-states its count would otherwise be
        # told to join what it correctly walked past.
        reached_end = bool(pieces) and bool(pieces[-1]["starts_chapter"])
        for piece in pieces:
            # A piece that added no paragraph of its own had nothing to use: only a piece with new
            # prose that none of it kept is the fetched-and-thrown-away failure.
            if piece["paragraphs"] and piece["used"] == 0 and not piece["starts_chapter"]:
                findings.append(
                    _finding(
                        "split",
                        f"chapter {ref.number} fetched {piece['url']} and used none of it: a chapter split "
                        "over several pages has to be pieced back together, and this one kept only the "
                        "page it started on",
                        blocking=True,
                    )
                )
            elif piece["used"] < piece["paragraphs"] and not piece["starts_chapter"]:
                findings.append(
                    _finding(
                        "split",
                        f"chapter {ref.number} joined {piece['used']} of the {piece['paragraphs']} paragraph(s) {piece['url']} added",
                        blocking=False,
                    )
                )
        copies = _copies_of(probe_fetch, ref.url)
        part = next((hit for html in copies if (hit := _part_of(html))), None)
        if part and len(pieces) + 1 < part[1]:
            # Any page of the chapter fetched so far can carry the pointer, not only the first: a site
            # that shows the next page only on the page it served names it there, and the seed's own
            # pointer names a page already held. A page that says it *is* the last piece is left out —
            # its pointer is the next chapter's first page, and paying for that is not a top-up.
            onward: list[str] = []
            for page_url in dict.fromkeys([ref.url, *asked_after]):
                for html in _copies_of(probe_fetch, page_url):
                    if _still_splitting(html, seed=page_url == ref.url):
                        onward += [urljoin(page_url, u) for u in _next_hrefs(html)]
            # The count is the whole of it: `(2/3)` says three pages the chapter has, so a chapter
            # joined to two is short whatever piece the marker was read off. What the extra asks were
            # is worth naming, but not as "kept none": the `pieces` block beside this finding says how
            # much of each survived, and a refusal the report itself contradicts is one to be argued.
            said = f"chapter {ref.number}'s page calls itself part {part[0]} of {part[1]} and chapter() joined {len(pieces) + 1} of its {part[1]} page(s)"
            if others:
                said += f": it asked for {others[:2]} besides the page it started on"
            # A page that names nothing after it is a claim with no second page behind it, and a
            # blocking refusal the drafter cannot answer parks a novel that was never split.
            findings.append(
                _finding(
                    "split",
                    f"{said}, so what would be stored is not the whole chapter. Read the page's own "
                    "next-page pointer, fetch every piece, and join them in order",
                    blocking=not reached_end and (any(_points_on(html) for html in copies) or bool(others)),
                )
            )
            pointed.extend(u for u in onward if u not in probe_fetch.by_url and u not in probe_fetch.rendered)
        dom = probe_fetch.rendered.get(ref.url)
        if dom:
            # The one check that does not need an opinion. A site under attack serves the chapter and
            # a few hundred decoys and hides the decoys with CSS, so the bytes are a permutation and
            # the rendered page is the book. An extract built from the bytes is made of the chapter's
            # own sentences — which is why it reads like prose — in an order no reader was ever shown.
            broken, examples = _out_of_order(stripped, _visible(decode_bytes(dom).text))
            if broken:
                findings.append(
                    _finding(
                        "needs_browser",
                        f"chapter {ref.number}: {broken} of its sentences come out in an order the rendered page "
                        f"does not have them in ({'; '.join(examples)}). The bytes are not the page a reader "
                        "sees. Set needs_browser = True and read the rendered copy in pages/ — it is the book.",
                        blocking=True,
                    )
                )
        samples.append(
            {
                "number": ref.number,
                "title": ch.title,
                "url": ref.url,
                "chars": ch.body.char_count,
                "blocks": len(ch.body.blocks),
                "text": text,
                "pieces": pieces,
            }
        )
    # A page that runs into the next chapter would store that chapter's head under this one's number,
    # and that is a wrong boundary whatever the other samples say. A page opening on the chapter before
    # it can be a directory that numbers differently from the book — the prose is a whole chapter either
    # way — unless the samples disagree about which way round they are, and then it is two bugs at once.
    mixed = len({said_n - ref_n for ref_n, said_n, _ in neighbours}) > 1
    for ref_n, said_n, line in neighbours:
        if said_n < ref_n:
            detail = (
                f"chapter {ref_n} opens with the heading of chapter {said_n} ({line}): the page begins "
                f"where chapter {said_n} begins, so what is stored under {ref_n}'s number opens with a "
                "chapter that is not it"
            )
        else:
            detail = (
                f"chapter {ref_n} runs into the chapter after it: {line} is inside it, so what would be "
                f"stored is chapter {said_n}'s head under chapter {ref_n}'s number"
            )
        findings.append(_finding("split", detail, blocking=said_n > ref_n or mixed))
    if pr is not None and len(refs) > max_chapters:
        # What ran, not what was meant to: a chapter whose `chapter()` raised is a finding of its own
        # and is not one of the samples a reader of this line would go and look for.
        findings.append(_finding("coverage", f"{len(refs)} references found, {len(samples)} executed", blocking=False))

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
            f"the adapter fetched {len(probe_fetch.missing)} url(s) the evidence does not hold, e.g. "
            f"{probe_fetch.missing[:3]}: either nobody fetched them or the site did not answer them"
        )
        findings.append(_finding("invented_urls", said, blocking=not samples))
    offsite = sorted({host_of(u) for u in probe_fetch.asked if host_of(u) and host_of(u) != seed_host})
    if offsite:
        findings.append(
            _finding(
                "hosts",
                f"it fetches off-seed hosts {offsite}: the site's own pages send it there, so the adapter has to mean it",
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
        "digest": sha256(source),
        "probe": None if pr is None else probe_summary(pr, adapter),
        "samples": samples,
        "bulk": bulk_note,
        "fetched": len(probe_fetch.asked),
        "evidence": len(pages),
        "rendered": len(rendered),
        "tier": "browser" if adapter.needs_browser else "http",
        # The pages this verdict wanted and the evidence did not have, plus the page a chapter's own
        # heading pointed at: a chapter split over several pages cannot be graded from a directory that
        # links its first piece and nothing else, and the caller's way of going and getting them.
        "needed": sorted(set(probe_fetch.missing) | set(pointed)),
        "findings": findings,
    }


def _still_splitting(html: str, *, seed: bool) -> bool:
    """Does this page say the chapter goes on past it, so its next link is a piece and not a chapter?

    Read off the page's own count. The pointer on a page that says it *is* the last piece is the next
    chapter's first page, and the pointer on a page numbering itself 1 is another chapter's start — a
    draft that walked one page too far would otherwise send the top-up after the whole rest of the
    book. Only the seed may number itself 1: it is the page the directory linked.
    """
    hit = _part_of(html)
    if not hit:
        return True
    if hit[0] >= hit[1]:
        return False
    return seed or hit[0] > 1


def _copies_of(fetch: ReplayFetcher, url: str) -> list[str]:
    """Both copies of a page, the DOM first: on a site whose bytes are a shell the words are the
    DOM's, and a piece read as bytes alone reads as a page that added nothing.
    """
    return [decode_bytes(c).text for c in (fetch.rendered.get(url), fetch.by_url.get(url)) if c]


def _heading_line(text: str, number: int) -> tuple[int, str, ChapterTitle] | None:
    """The heading in a chapter's text that says the most about where its boundaries fall: the non-blank
    line it sits on, the line itself, and what it says. None when no line is a chapter heading.

    The whole text, not its opening: a page sliced at a fixed length drops the heading wherever the
    slice fell, and a heading twenty paragraphs in is exactly the one that indicts the boundary.

    The heading naming `number` wins over the first heading in the text, wherever the two sit. A page
    can carry the chapter before this one's heading and its own further down, and a rule that read
    only the first would grade that slice clean on the strength of the weaker of the two.
    """
    found: list[tuple[int, str, ChapterTitle]] = []
    at = 0
    for para in text.split("\n"):
        line = para.strip()
        if not line:
            continue
        if len(line) <= _CHAPTER_LINE_MAX and _CHAPTER_LINE.match(line):
            said = parse_chapter_title(line)
            if said.kind == "chapter":
                found.append((at, line, said))
        at += 1
    return next((hit for hit in found if hit[2].number == number), None) or (found[0] if found else None)


def _pieces_of(text: str, fetch: ReplayFetcher, seed: str, asked: Sequence[str]) -> list[dict]:
    """What a chapter fetched besides its own page, and how much of each page survived into it.

    `paragraphs` counts what the piece adds that the chapter's own page does not already repeat: a
    piece carries the heading, the menus and the ads on every page of the chapter, and counting those
    as prose is how a reader of `checks.json` comes to think a chapter lost thirty paragraphs.
    """
    out: list[dict] = []
    seen = {p for html in _copies_of(fetch, seed) for p in _prose(html)}
    for url in dict.fromkeys(u for u in asked if u != seed):
        copies = _copies_of(fetch, url)
        if not copies:
            continue
        paras: list[str] = []
        headings = [h for html in copies for h in _headings_of(html)]
        for html in copies:
            for para in _prose(html):
                if para not in seen and para not in paras and not _is_repeated_heading(para, headings):
                    paras.append(para)
        seen.update(paras)
        head = next((hit for html in copies if (hit := _part_of(html))), None)
        out.append(
            {
                "url": url,
                "paragraphs": len(paras),
                "used": _used(text, paras) if paras else 0,
                "starts_chapter": head is not None and head[0] == 1,
            }
        )
    return out


def _ordering_said(chapters: Sequence[Any]) -> str:
    """What an out-of-order chapter list looks like, so a redraft can answer it.

    "Out of order" alone sends a drafter back to sort something that is already sorted. The cause is
    not the machine's to name: the same jumps come from titles that are not in reading order and from
    a list parsed in the wrong order, and picking one would be a guess.
    """
    numbered = [c for c in chapters if c.number is not None]
    jumps = [(a, b) for a, b in zip(numbered, numbered[1:], strict=False) if b.number < a.number]
    first = jumps[0]
    return (
        f"chapter numbers come out of probe() out of order: {first[0].number} is followed by "
        f"{first[1].number}, and there are {len(jumps)} such jumps. Name the page that shows them "
        "and which of the two numbers is right"
    )
