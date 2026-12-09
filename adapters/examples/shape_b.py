from __future__ import annotations

import re
from urllib.parse import urljoin, urlparse

from adapters.base import (
    BulkDownload,
    BulkLink,
    Chapter,
    ChapterRef,
    Fetched,
    Fetcher,
    NovelMeta,
    Politeness,
    ProbeResult,
    host_of,
)
from app.text.html_extract import (
    ExtractedBody,
    extract_blocks,
    normalize_body,
    page_signals,
)
from app.text.normalize import Step, step

SITE_ID = "shape_b"
ADAPTER_VERSION = "1.0.0"

HOSTS: tuple[str, ...] = ("shape-b.example",)

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) ArmariumExampleAgent/1.0 (shape B reference)"

PAGE_RE = re.compile(r"^(?P<stem>/.+?)(?:_(?P<page>\d+))?\.html(?:[?#].*)?$")
H1_RE = re.compile(r'<h1 class="article-title"[^>]*>(.*?)</h1>', re.S | re.I)
BID_RE = re.compile(r"bid:\s*(\d+)")
CANONICAL_RE = re.compile(r'<link rel="canonical" href="([^"]+)"', re.I)
TOC_RE = re.compile(r'<ul class="list clearfix"[^>]*>(.*?)</ul>', re.S | re.I)
A_RE = re.compile(r'<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', re.S | re.I)
INTRO_RE = re.compile(r"<p[^>]*>\s*小说简介：\s*</p>\s*<p[^>]*>(.*?)</p>", re.S)
AUTHOR_RE = re.compile(r"作者[：:]\s*([^\s【\[<，,。]+)")
SPECIAL_RE = re.compile(r"所属专题：(.*?)</p>", re.S)
PAGE_LABEL_RE = re.compile(r"^第\s*([0-9０-９]{1,6})\s*页$")
CHAPTER_MARK_RE = re.compile(r"^\s*第\s*[0-9０-９一二三四五六七八九十百千两]{1,12}\s*章")
PAGINATION_RE = re.compile(r'<div class="pagination2".*?</div>', re.S | re.I)
COMPLETE_RE = re.compile(r"【[^】]*完结")

TRANSFORMS: tuple[Step, ...] = (
    step("strip_zero_width"),
    step("strip_ideographic_indent"),
    step(
        "strip_watermarks",
        patterns=(
            r"^\s*小说简介：",
            r"^\s*所属专题：",
            r"^\s*提示：如果觉得本站",
            r"^\s*传送门：更多同类作品见",
            r"^\s*传送门：",
            r"^\s*本站内容来源互联网",
        ),
    ),
    step("collapse_blank_lines"),
)


class ShapeBAdapter:
    site_id = SITE_ID
    adapter_version = ADAPTER_VERSION
    hosts = HOSTS
    user_agent = USER_AGENT
    needs_browser = False
    politeness = Politeness(tier="safe")
    transforms = TRANSFORMS
    body_tag = "article"
    body_attrs = (("class", "article-content"),)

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

    def book_id(self, url: str) -> str | None:
        path = urlparse(url).path
        m = PAGE_RE.match(path)
        return m.group("stem") if m else None

    def page_of(self, url: str) -> int:
        """1 for `<stem>.html`, N for `<stem>_N.html`."""
        m = PAGE_RE.match(urlparse(url).path)
        return int(m.group("page")) if m and m.group("page") else 1

    def index_url(self, fetch: Fetcher, url: str) -> str:
        """Page 1: the blurb and the table of contents. Any page URL resolves to it."""
        stem = self.book_id(url)
        if not stem:
            return url
        origin = "{0.scheme}://{0.netloc}".format(urlparse(url))
        return f"{origin}{stem}.html"

    def page_url(self, index_url: str, page: int) -> str:
        stem = self.book_id(index_url) or urlparse(index_url).path[: -len(".html")]
        origin = "{0.scheme}://{0.netloc}".format(urlparse(index_url))
        return f"{origin}{stem}.html" if page <= 1 else f"{origin}{stem}_{page}.html"

    # --- probe ------------------------------------------------------------

    def probe(self, fetch: Fetcher, url: str) -> ProbeResult:
        idx_url = self.index_url(fetch, url)
        idx = self._get(fetch, idx_url)
        html = idx.text
        warnings: list[str] = []

        title = _strip(_first(H1_RE, html))
        if title:
            title = title.strip()
        intro = _strip(_first(INTRO_RE, html))
        author = None
        for source in (intro, title):
            if source and (m := AUTHOR_RE.search(source)):
                author = m.group(1)
                break
        if not author:
            warnings.append("no 作者： line in the intro block; the author was left unknown")
        tags = tuple({u: _strip(label) for u, label in A_RE.findall(_first(SPECIAL_RE, html) or "")}.values())
        refs = self._toc(html, idx_url)
        if not refs:
            from adapters.base import Blocked

            raise Blocked(idx_url, idx.status, "no 第N页 table of contents parsed (site change or bot wall)")

        status = "已完结" if COMPLETE_RE.search(f"{title or ''} {intro or ''}") else None
        meta = NovelMeta(
            source_url=idx_url,
            title=title,
            author=author,
            synopsis=intro,
            tags=tags,
            status=status,
            size_hint=None,
            cover_url=None,
            extra={
                "book_id": _first(BID_RE, html),
                "canonical": _first(CANONICAL_RE, html) or idx_url,
                "pages": len(refs) + 1,
                "signals": page_signals(html),
            },
        )
        warnings.append(
            "this site paginates by length, not by chapter: a chapter here is one page, and the "
            "author's 第NNN章 markers are content inside pages"
        )
        warnings.append(
            "no whole-novel download exists here, so the book costs one request per page: "
            f"{len(refs) + 1} pages at the politeness tier, one visit per site_request_gap_s"
        )
        return ProbeResult(meta, refs, self.bulk_links(fetch, meta), tuple(warnings))

    def _toc(self, html: str, base: str) -> list[ChapterRef]:
        block = _first(TOC_RE, html)
        if not block:
            return []
        refs: list[ChapterRef] = []
        seen: set[str] = set()
        for href, label in A_RE.findall(block):
            label = _strip(label)
            href = urljoin(base, href)
            if not label or href in seen or href == base:
                continue
            seen.add(href)
            page = int(PAGE_LABEL_RE.match(label).group(1)) if PAGE_LABEL_RE.match(label) else len(refs) + 1
            refs.append(
                ChapterRef(
                    url=href,
                    number=page,
                    title=label,
                    kind="chapter",
                    marker=label,
                )
            )
        return refs

    # --- per-page tier ----------------------------------------------------

    def chapter(self, fetch: Fetcher, ref: ChapterRef) -> Chapter:
        page = self._get(fetch, ref.url, referer=self.index_url(fetch, ref.url))
        html = PAGINATION_RE.sub("", page.text)
        body = extract_blocks(
            html,
            tag=self.body_tag,
            attrs=self.body_attrs,
            heading_attrs=(),
            note_policy="none",
        )
        body, dropped, dropped_chars = _from_first_chapter(body)
        body, transforms = normalize_body(body, self.transforms)
        if dropped:
            transforms.append(
                {
                    "name": "drop_intro_furniture",
                    "params": {"blocks": dropped},
                    "chars_before": body.char_count + dropped_chars,
                    "chars_after": body.char_count,
                }
            )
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
                "signals": page_signals(html),
                "adapter": f"{self.site_id}@{self.adapter_version}",
                "site_page": self.page_of(ref.url),
                "preclean": "div.pagination2 removed before extraction",
            },
        )

    # --- bulk tier --------------------------------------------------------

    def bulk_links(self, fetch: Fetcher, meta: NovelMeta) -> tuple[BulkLink, ...]:
        return ()

    def bulk(self, fetch: Fetcher, meta: NovelMeta) -> BulkDownload | None:
        return None

    def bulk_chapters(self, bulk: BulkDownload) -> list[Chapter]:
        return []

    # --- fetch ------------------------------------------------------------

    def _get(self, fetch: Fetcher, url: str, *, referer: str | None = None) -> Fetched:
        return fetch.fetch(url, headers=self._headers(referer))


def _first(rx: re.Pattern, text: str) -> str | None:
    m = rx.search(text)
    return m.group(1) if m and m.groups() else None


def _strip(html: str | None) -> str | None:
    if not html:
        return None
    text = re.sub(r"<[^>]+>", "", html)
    text = text.replace("&nbsp;", " ").strip()
    return text or None


def _from_first_chapter(body: ExtractedBody) -> tuple[ExtractedBody, int, int]:
    """The page that opens the book also carries the blurb, the tag block and the promo lines."""
    for i, block in enumerate(body.blocks):
        if CHAPTER_MARK_RE.match(block.text):
            if i == 0:
                return body, 0, 0
            kept = ExtractedBody(body.blocks[i:], body.title, body.signals)
            return kept, i, sum(len(b.text) for b in body.blocks[:i])
    return body, 0, 0
