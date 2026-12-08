"""Reference adapter for shape A: an index that lists every chapter, one page per chapter, and a
whole-novel TXT on two mirrors. Lives in `test/mocks/` because no site knowledge belongs in the shipped
package (`DESIGN.md`: adapters are built per site at runtime by the agent pipeline); what is kept here is
the *shape* the generic machinery must survive, so `adapters/base.py`, `app/text/*` and the scrape
contract are all tested against a site that does not exist.

What shape A proves:

* the URL number is NOT the chapter number (`/read/27965/1.html` is a synopsis page, so 第1章 lives at
  `/2.html`) — reading order comes from parsed titles, never from URLs;
* one "site" is several hosts (text host, two download mirrors, a differently spelled cover host), so
  `hosts` is a list and the guest allowlist takes domains;
* the whole-novel file sits behind a landing page carrying a per-novel token: the link is scraped and
  never constructed, and the file answers only with a Referer;
* the file is GB18030 + CRLF with a header block and the author's notes, which are kept as records.

`test/mocks/synthetic_site.py:pilot_like` generates the pages this parses. If one of them changes
shape, the other must change with it — that pair is the fixture now.
"""

from __future__ import annotations

import re
from urllib.parse import urljoin, urlparse

from adapters.base import (
    Blocked,
    BulkDownload,
    BulkLink,
    Chapter,
    ChapterRef,
    Fetched,
    Fetcher,
    FetchError,
    NovelMeta,
    Politeness,
    ProbeResult,
    host_of,
)
from app.text.encoding import decode_bytes
from app.text.html_extract import (
    blocks_from_text,
    extract_blocks,
    normalize_body,
    page_signals,
)
from app.text.normalize import Step, step
from app.text.numerals import parse_chapter_title
from app.text.split import split_bulk

SITE_ID = "shape_a"
ADAPTER_VERSION = "1.0.0"

# Text host, two download mirrors, cover host (spelled differently on purpose — that
# is how this site ships it), plus the apex/wap aliases the pages advertise.
HOSTS: tuple[str, ...] = (
    "shape-a.example",
    "www.shape-a.example",
    "dl-one.example",
    "dl-two.example",
    "cover.shape-a.example",
)

# One UA per site (DESIGN: politeness is a UA and a header fingerprint, not a retry policy).
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) ArmariumExampleAgent/1.0 (shape A reference)"

READ_RE = re.compile(r"/read/(\d+)(?:/(\d+)\.html)?")
CHAPTER_LIST_RE = re.compile(r'<ul class="chapter-list"[^>]*>(.*?)</ul>', re.S)
A_RE = re.compile(r'<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', re.S)
OG_RE = re.compile(r'<meta property="og:([^"]+)" content="([^"]*)"')
DOWNLOAD_PAGE_RE = re.compile(r'href="(/txt/dl-(\d+)\.html)"')
BULK_LINK_RE = re.compile(r'href="(https?://[^"]*/e/DownSys/doaction\.php[^"]*)"')
TAG_RE = re.compile(r"^\s*([\u4e00-\u9fff ·]{2,8})\s*[·]\s*([\u4e00-\u9fff]{2,6})\s*[·]")

# Declared transforms for extracted text of this site. Chapter pages arrive UTF-8/LF;
# the bulk TXT arrives GB18030/CRLF and the decode is recorded as its own transform.
TRANSFORMS: tuple[Step, ...] = (
    step("crlf_to_lf"),
    step("strip_zero_width"),
    step("strip_ideographic_indent"),
    step("strip_watermarks"),
    step("collapse_blank_lines"),
)


class ShapeAAdapter:
    site_id = SITE_ID
    adapter_version = ADAPTER_VERSION
    hosts = HOSTS
    user_agent = USER_AGENT
    needs_browser = False  # plain HTTP works for index/chapter/bulk; kept for the JS-wall fallback
    politeness = Politeness(tier="safe")
    transforms = TRANSFORMS
    # The chapter body lives in <span id="Content" class="f20"> on every text host. Declared
    # here so fixtures and the doctor can assert the site's shape without reading code.
    body_tag = "span"
    body_attrs = (("id", "Content"),)

    # --- identity ---------------------------------------------------------

    def matches(self, url: str) -> bool:
        host = host_of(url)
        return any(host == h or host.endswith("." + h) for h in self.hosts)

    def _headers(self, referer: str | None = None) -> dict[str, str]:
        h = {
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9",
        }
        if referer:
            h["Referer"] = referer
        return h

    # --- probe ------------------------------------------------------------

    def book_id(self, url: str) -> str | None:
        m = READ_RE.search(url)
        if m:
            return m.group(1)
        m = re.search(r"/txt/dl-(\d+)\.html|/txt/(\d+)\.html", url)
        return next((g for g in m.groups() if g), None) if m else None

    def index_url(self, fetch: Fetcher, url: str) -> str:
        origin = "{0.scheme}://{0.netloc}".format(urlparse(url))
        bid = self.book_id(url)
        if bid:
            return f"{origin}/read/{bid}/"
        return url

    def probe(self, fetch: Fetcher, url: str) -> ProbeResult:
        idx_url = self.index_url(fetch, url)
        idx = self._get(fetch, idx_url)
        html = idx.text
        warnings: list[str] = []

        og = dict(OG_RE.findall(html))
        bid = self.book_id(idx_url) or ""
        chapters = self._chapter_list(html, idx_url)
        if not chapters:
            raise Blocked(idx_url, idx.status, "no chapter list parsed (site change or bot wall)")

        numbered = [c for c in chapters if c.number is not None]
        if [c.number for c in numbered] != sorted(c.number for c in numbered):
            warnings.append(
                "index list is not in chapter-number order; reading order was rebuilt from titles"
            )
        if numbered and numbered[0].number != 1:
            warnings.append(f"first parsed chapter number is {numbered[0].number}, not 1")
        # The pilot's own proof: URL number is exactly number+1 because 1.html is the synopsis.
        if any(self._url_num(c.url) == c.number for c in numbered[:5]):
            warnings.append("URL numbers align with chapter numbers here — re-verify the offset rule")

        download_url = None
        if m := DOWNLOAD_PAGE_RE.search(html):
            download_url = urljoin(idx_url, m.group(1))
        else:
            warnings.append("no TXT download landing page linked from the index")

        meta = NovelMeta(
            source_url=idx_url,
            title=og.get("novel:book_name") or _tag(html, "h1"),
            author=og.get("novel:author"),
            synopsis=self._synopsis(html, idx_url) or (og.get("description") or None),
            tags=tuple(filter(None, (og.get("novel:category"), _tags_from_crumb(html)))),
            status=og.get("novel:status"),
            size_hint=_size_hint(html),
            cover_url=_abs(og.get("image"), idx_url),
            extra={"book_id": bid, "download_url": download_url, "signals": page_signals(html)},
        )
        bulk_links = self.bulk_links(fetch, meta)
        return ProbeResult(meta, tuple(chapters), bulk_links, tuple(warnings))

    def _chapter_list(self, html: str, base: str) -> list[ChapterRef]:
        block = CHAPTER_LIST_RE.search(html)
        if not block:
            return []
        refs: list[ChapterRef] = []
        seen: set[str] = set()
        for href, label in A_RE.findall(block.group(1)):
            label = re.sub(r"<[^>]+>", "", label).strip()
            if not label or href in seen:
                continue
            seen.add(href)
            parsed = parse_chapter_title(label)
            refs.append(
                ChapterRef(
                    url=urljoin(base, href),
                    number=parsed.number,
                    title=parsed.title,
                    kind=parsed.kind,
                    marker=parsed.marker,
                )
            )
        return refs

    def _synopsis(self, html: str, base: str) -> str | None:
        m = re.search(r'<p class="t-intro">(.*?)</p>', html, re.S)
        if not m:
            return None
        return re.sub(r"<[^>]+>", "", m.group(1)).strip() or None

    @staticmethod
    def _url_num(url: str) -> int | None:
        m = READ_RE.search(url)
        return int(m.group(2)) if m and m.group(2) else None

    # --- per-chapter tier --------------------------------------------------

    def chapter(self, fetch: Fetcher, ref: ChapterRef) -> Chapter:
        page = self._get(fetch, ref.url)
        body = extract_blocks(page.text, tag=self.body_tag, attrs=self.body_attrs)
        body, transforms = normalize_body(body, self.transforms)
        return Chapter(
            number=ref.number,
            title=ref.title,
            kind=ref.kind,
            url=ref.url,
            body=body,
            raw=page.body,
            via=page.via,
            metadata={
                "encoding": "utf-8",
                "transforms": transforms,
                "signals": page_signals(page.text),
                "adapter": f"{self.site_id}@{self.adapter_version}",
            },
        )

    # --- bulk tier ---------------------------------------------------------

    def bulk_links(self, fetch: Fetcher, meta: NovelMeta) -> tuple[BulkLink, ...]:
        """Discover the download links. The per-novel `pass` token in them is opaque:
        constructing one is not supported, so a landing-page change is a hard failure."""
        landing = meta.extra.get("download_url")
        if not landing:
            return ()
        page = self._get(fetch, landing)
        out: list[BulkLink] = []
        for href in BULK_LINK_RE.findall(page.text):
            out.append(BulkLink(url=href, host=host_of(href), note=f"landing {landing}"))
        return tuple(out)

    def bulk(self, fetch: Fetcher, meta: NovelMeta) -> BulkDownload | None:
        links = self.bulk_links(fetch, meta)
        if not links:
            return None
        referer = meta.extra.get("download_url") or meta.source_url
        tried: list[str] = []
        for link in links:
            tried.append(link.url)
            try:
                got = self._get(fetch, link.url, referer=referer)
            except FetchError as e:  # a dead mirror is data: record it, try the next host
                tried[-1] = f"{link.url} ({type(e).__name__})"
                continue
            if got.status >= 400 or len(got.body) < 512:
                continue
            decoded = decode_bytes(got.body, prefer="gb18030")
            text = decoded.text.replace("\r\n", "\n")
            doc = split_bulk(text)
            if not doc.chapters:
                continue
            transforms = [
                {
                    "name": f"decode:{decoded.encoding}",
                    "params": {},
                    "chars_before": len(got.body),
                    "chars_after": len(decoded.text),
                },
                {
                    "name": "crlf_to_lf",
                    "params": {},
                    "chars_before": len(decoded.text),
                    "chars_after": len(text),
                },
            ]
            return BulkDownload(
                links_tried=tuple(tried),
                url=link.url,
                raw=got.body,
                doc=doc,
                metadata={
                    "encoding": decoded.encoding,
                    "declared_encoding": decoded.declared,
                    "transforms": transforms,
                    "content_disposition": got.headers.get("content-disposition", ""),
                    "adapter": f"{self.site_id}@{self.adapter_version}",
                },
            )
        raise Blocked(tried[-1], None, f"no download link yielded a novel file (tried {len(tried)})")

    def bulk_chapters(self, bulk: BulkDownload) -> list[Chapter]:
        """Bulk split -> Chapter objects in the same shape as chapter() yields, so the
        cross-check and the reader see one representation from either tier."""
        out: list[Chapter] = []
        for sc in bulk.doc.chapters:
            body, transforms = normalize_body(blocks_from_text(sc.body), self.transforms)
            out.append(
                Chapter(
                    number=sc.number,
                    title=sc.title,
                    kind=sc.kind,
                    url=f"{bulk.url}#ch{sc.number}",
                    body=body,
                    raw=bulk.raw,
                    via="bulk",
                    metadata={
                        **bulk.metadata,
                        "transforms": bulk.metadata.get("transforms", []) + transforms,
                        "bulk_marker": sc.marker_line,
                        "bulk_offset": sc.offset,
                        "empty": not body.blocks,
                        "raw_ref": True,  # bytes are the whole file, stored once per novel
                    },
                )
            )
        return out

    # --- fetch ------------------------------------------------------------

    def _get(self, fetch: Fetcher, url: str, *, referer: str | None = None) -> Fetched:
        return fetch.fetch(url, headers=self._headers(referer))


def _tag(html: str, tag: str) -> str | None:
    m = re.search(rf"<{tag}\b[^>]*>(.*?)</{tag}>", html, re.S | re.I)
    return re.sub(r"<[^>]+>", "", m.group(1)).strip() if m else None


def _abs(url: str | None, base: str) -> str | None:
    if not url:
        return None
    return urljoin(base, url if not url.startswith("//") else "https:" + url)


def _size_hint(html: str) -> str | None:
    m = re.search(r"([0-9]+(?:\.[0-9]+)?\s*[KM]B)", html)
    return m.group(1) if m else None


def _tags_from_crumb(html: str) -> str | None:
    m = TAG_RE.search(html)
    return m.group(1).strip() if m else None
