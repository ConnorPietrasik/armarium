"""Shape C: the list is a list of chapters, and each chapter is cut over consecutive pages."""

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
    NovelMeta,
    ProbeResult,
    host_of,
)
from app.text.encoding import decode_bytes
from app.text.html_extract import (
    Block,
    ExtractedBody,
    extract_blocks,
    normalize_body,
    page_signals,
)
from app.text.normalize import Step, step

SITE_ID = "shape_c"
ADAPTER_VERSION = "1.0.0"

HOSTS: tuple[str, ...] = ("shape-c.example",)

# The directory holds two lists of chapters: the newest few, then the whole book. The whole book is
# the longer one, and picking it by length is what keeps the reference list out of the newest-first
# block that sits above it.
UL_RE = re.compile(r"<ul\b[^>]*>(.*?)</ul>", re.S | re.I)
A_RE = re.compile(r'<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', re.S | re.I)
# A chapter's first piece. `<sid>_<cid>.html` is chapter cid of book sid; `<sid>_<cid>_<p>.html` is
# the p-th page of that chapter, so a chapter link carries no piece number on the end of it.
CHAPTER_HREF_RE = re.compile(r"^/\d+/\d+_\d+\.html$")
# The heading above the block that follows it, which is how the newest block tells itself from the
# whole book's list when a short book makes the two the same length.
LATEST_RE = re.compile(r"最新章節|最新章节|最新更新|最新评论")
TITLE_RE = re.compile(r"<title>(.*?)</title>", re.S | re.I)
# The page's headings, `<h1>` and `<title>` alike: a marker on any of them is the page saying which
# piece it is.
HEADINGS_RE = re.compile(r"<(h1|title)\b[^>]*>(.*?)</\1>", re.S | re.I)
# "(1/2)", "（2/3）", "第1页，共2页": the page saying which piece of the chapter it is. The two forms
# are read in this order — the bracket form anywhere on the line first — so a line carrying both a
# year range and a piece marker is read the same way the check reads it.
PART_BRACKET_RE = re.compile(r"[（(\[【]\s*(\d{1,4})\s*(?:/|of|／)\s*(\d{1,4})\s*[）)\]】]", re.I)
PART_PAGE_RE = re.compile(r"第\s*(\d{1,4})\s*[页頁]\s*[,，/]\s*共\s*(\d{1,4})\s*[页頁]")
# The page's next-page pointer, and the pager links that say so, in the forms `scrape_contract` reads
# them. A blocking finding names a page by one of these, so a pointer `chapter()` cannot read is a
# refusal the drafter has no way to answer — which is why the set is the check's set and not a subset.
NEXT_VAR_RE = re.compile(r"""nextUrl\s*[:=]\s*['"]([^'"]+)['"]""", re.I)
# `rel` as an attribute of its own: the whitespace before it is what keeps `href="...?rel=next"` and a
# quoted value that starts with `rel=next` from counting as this chapter's next page.
REL_NEXT_RE = re.compile(r"""\srel\s*=\s*["']?next\b""", re.I)
# The pager link's whole label, not a prose mention of 下一页 inside a longer sentence.
NEXT_LABEL_RE = re.compile(r"^\s*下[一]?[页頁]")
ANCHOR_RE = re.compile(r"(<a\b[^>]*>)(.*?)</a>", re.S | re.I)
# The leading class or slash: bare `href` also matches the tail of `data-href`, which is another
# element's url and not this link's.
HREF_RE = re.compile(r"""[\s/]href\s*=\s*["']([^"']+)["']""", re.I)
_TAG_RE = re.compile(r"<[^>]+>")
# The furniture the chapter body carries inside it: ad blocks, the reading stepper, the pagination.
# Stripped from every piece, not just the first, and stripped as subtrees: an ad that nests a div
# inside itself is still one ad, and a match that stops at the first `</div>` leaves the rest of it
# in the prose.
CHROME_CLASS_RE = re.compile(r"\b(?:adBlock|gadBlock|read-prog-info|pagination|nav|ads|ad)\b", re.I)
INTRO_RE = re.compile(r'<div\b[^>]*class="[^"]*\bintro\b[^"]*"[^>]*>(.*?)</div>', re.S | re.I)
# The book's own completion marker, read off its title and blurb only. Not the whole page: a
# directory that recommends finished books in a sidebar would otherwise mark this one 完結, and a
# 完結 novel is never polled again.
COMPLETE_RE = re.compile(r"完本|完結|完结|已完成|大結局|大结局")
TITLE_MARK_RE = re.compile(r"\s*[（(\[【]\s*\d{1,4}\s*(?:/|of|／)\s*\d{1,4}\s*[）)\]】]")

TRANSFORMS: tuple[Step, ...] = (
    step("strip_zero_width"),
    step("strip_ideographic_indent"),
    step("strip_watermarks"),
    step("collapse_blank_lines"),
)

# How many pages a chapter may be cut into, and the most a count on a page is believed to mean:
# `scrape_contract.MAX_PARTS` is the same number, because a bound the two disagree about is a chapter
# the check asks for and `chapter()` refuses to fetch.
MAX_PARTS = 99


class ShapeCAdapter:
    site_id = SITE_ID
    adapter_version = ADAPTER_VERSION
    hosts = HOSTS
    needs_browser = False
    transforms = TRANSFORMS
    body_tag = "div"
    body_attrs = (("class", "content py-5"),)

    # --- identity ---------------------------------------------------------

    def matches(self, url: str) -> bool:
        host = host_of(url)
        return any(host == h or host.endswith("." + h) for h in self.hosts)

    def _headers(self, referer: str | None = None) -> dict[str, str]:
        h = {
            "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9",
        }
        if referer:
            h["Referer"] = referer
        return h

    # --- probe ------------------------------------------------------------

    def probe(self, fetch: Fetcher, url: str) -> ProbeResult:
        idx = self._get(fetch, url)
        html = decode_bytes(idx.body).text
        refs = self._chapters(html, url)
        if not refs:
            raise Blocked(url, idx.status, "no chapter list parsed (site change or bot wall)")
        title = _text(_first(TITLE_RE, html) or "").split("章節列表")[0].split("章节列表")[0].strip() or None
        author = None
        if m := re.search(r"作者[：:]\s*([^\s【\[<，,。]+)", html):
            author = m.group(1)
        status = "已完结" if COMPLETE_RE.search(f"{title or ''} {_text(' '.join(INTRO_RE.findall(html)))}") else None
        meta = NovelMeta(
            source_url=url,
            title=title,
            author=author,
            synopsis=None,
            tags=(),
            status=status,
            size_hint=None,
            cover_url=None,
            extra={
                "chapter_urls": len(refs),
                "split": "one chapter runs over several pages; probe() links the first piece of each",
                "signals": page_signals(html),
            },
        )
        return ProbeResult(meta, tuple(refs), (), self._warnings(refs))

    def _warnings(self, refs: list[ChapterRef]) -> tuple[str, ...]:
        return (
            "this site cuts a chapter over consecutive pages: probe() links the first piece of each and "
            "chapter() joins the rest, taking the piece count off each page rather than guessing it",
            "chapters are numbered by their place in the directory and not by the number in their own "
            "title: the title is the author's numbering, and ordering the book by it would reorder it",
        )

    def _chapters(self, html: str, base: str) -> list[ChapterRef]:
        """The whole book's list — the longest list of chapter links on the page, in the site's order.

        Numbered by position, because that is the reading order: a chapter's own 第N章 is what the
        author called it, and authors renumber, so the titles of this site's chapters do not run in
        the order the site prints them.

        The newest block is the same links reversed, so on a short book the two lists are the same
        length and length alone cannot choose: the block under a 最新章節 heading loses the tie.
        """
        best: list[ChapterRef] = []
        best_is_latest = True
        floor = 0
        for block in UL_RE.finditer(html):
            refs = self._list(block.group(1), base)
            if not refs:
                continue
            # What the page prints between the last list and this one is the heading this list sits
            # under, which is the only thing that says which of two equal lists is the newest.
            latest = bool(LATEST_RE.search(_text(html[floor : block.start()])))
            floor = block.end()
            if len(refs) > len(best) or (len(refs) == len(best) and best_is_latest and not latest):
                best, best_is_latest = refs, latest
        return best

    def _list(self, block: str, base: str) -> list[ChapterRef]:
        refs: list[ChapterRef] = []
        seen: set[str] = set()
        for href, label in A_RE.findall(block):
            label = _text(label)
            path = urlparse(urljoin(base, href)).path
            if not CHAPTER_HREF_RE.match(path) or not label or href in seen:
                continue
            seen.add(href)
            refs.append(
                ChapterRef(
                    url=urljoin(base, href),
                    number=len(refs) + 1,
                    title=label,
                    kind="chapter",
                    marker=label,
                )
            )
        return refs

    # --- per-chapter tier --------------------------------------------------

    def chapter(self, fetch: Fetcher, ref: ChapterRef) -> Chapter:
        blocks: list[Block] = []
        pieces: list[dict] = []
        signals: dict = {}
        url = ref.url
        # The first piece arrives with no referer of its own: a request naming itself is the anomaly,
        # and the directory's url is the probe's to know, not this call's.
        referer: str | None = None
        total = 1
        declared = False
        encoding = "utf-8"
        first = b""
        title = TITLE_MARK_RE.sub("", ref.title).strip() if ref.title else ref.title
        for _ in range(MAX_PARTS):
            page = self._get(fetch, url, referer=referer)
            if not pieces:
                first = page.body
            decoded = decode_bytes(page.body)
            encoding = decoded.encoding
            html = _drop_chrome(decoded.text)
            body = extract_blocks(html, tag=self.body_tag, attrs=self.body_attrs, heading_attrs=(), note_policy="none")
            body, transforms = normalize_body(body, self.transforms)
            piece = _piece_of(decoded.text)
            # A page that numbers itself 1, or re-numbers a piece already held, is the next chapter's:
            # a site that over-states its count would otherwise run the join on past the end of the
            # chapter, and the URL's own shape is no help once a count has been believed.
            if declared and piece and piece[0] <= len(pieces):
                break
            if piece:
                # Latched, not re-read: a site that marks only some of its pieces must not make a
                # later unmarked page look like the last one.
                total = max(total, piece[1])
                declared = True
            before = len(blocks)
            blocks.extend(body.blocks)
            pieces.append({"url": url, "paragraphs": len(body.blocks), "kept": len(blocks) - before})
            signals.update({"encoding": encoding, "transforms": transforms, "piece": piece})
            if declared and len(pieces) >= total:
                break
            nxt = _next_url(decoded.text, url)
            if not nxt or host_of(nxt) != host_of(url):
                break
            # With no count on the page, the URL's own shape is what says the next page is a piece
            # and not the next chapter: it has to extend the first piece's name.
            if not declared and not _continues(ref.url, nxt):
                break
            referer = url
            url = nxt
        return Chapter(
            number=ref.number,
            title=title,
            kind=ref.kind,
            url=ref.url,
            body=ExtractedBody(tuple(blocks), title, signals),
            raw=first,
            via="http",
            metadata={
                "pieces": pieces,
                "piece_count": len(pieces),
                "declared_pieces": total if declared else None,
                "encoding": encoding,
                "signals": signals,
                "adapter": f"{self.site_id}@{self.adapter_version}",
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


def _text(html: str | None) -> str:
    if not html:
        return ""
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html)).strip()


_DIV_TOKEN = re.compile(r"<div\b[^>]*>|</div\s*>", re.I)
_DIV_CLASS = re.compile(r"""(?<![-\w])class\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.I)


def _drop_chrome(html: str) -> str:
    """The markup with the divs whose class matches — and everything inside them, nested divs and
    all — removed. A match that stops at the first `</div>` leaves the rest of a nested ad in the
    prose, so the drop walks the div depth instead.
    """
    out: list[str] = []
    pos = 0
    depth = 0
    # Where the open drop began: how much of `out` to undo, and where in the page to resume from.
    undo = 0
    drop_at = -1
    while (m := _DIV_TOKEN.search(html, pos)) is not None:
        tok = m.group(0)
        closing = tok[1] == "/"
        if depth:
            pos = m.end()
            depth += -1 if closing else 1
            if not depth:
                drop_at = -1
            continue
        out.append(html[pos : m.start()])
        pos = m.end()
        if closing:
            out.append(tok)
            continue
        cls = _DIV_CLASS.search(tok)
        if cls and CHROME_CLASS_RE.search(cls.group(1) or cls.group(2) or ""):
            # Drop this div and everything inside it, nested divs and all.
            undo, drop_at = len(out), m.start()
            depth = 1
            continue
        out.append(tok)
    out.append(html[pos:])
    if drop_at >= 0:
        # An ad that never closes would take the rest of the page with it, the chapter's own div
        # included — and unbalanced divs are what these sites are made of. Chrome beside a chapter is
        # a finding a reader can act on; no chapter at all is not.
        del out[undo:]
        return "".join(out) + html[drop_at:]
    return "".join(out)


def _first(rx: re.Pattern, text: str) -> str | None:
    m = rx.search(text)
    return m.group(1) if m and m.groups() else None


def _piece_of(html: str) -> tuple[int, int] | None:
    """Which piece of the chapter this page is, `(i, n)`, from any of its headings or its title.

    Every heading is read, `<h1>` first: a marker on the page's second heading is still the page
    saying which piece it is, and the check reads every heading too. A reader of only the first
    heading is told to join a page it never saw a marker on.
    """
    heads = sorted(HEADINGS_RE.findall(html or ""), key=lambda m: 0 if m[0].lower() == "h1" else 1)
    for _, heading in heads:
        for rx in (PART_BRACKET_RE, PART_PAGE_RE):
            for m in rx.finditer(_text(heading)):
                i, n = int(m.group(1)), int(m.group(2))
                if 1 <= i <= n <= MAX_PARTS:
                    return i, n
    return None


def _next_urls(html: str) -> list[str]:
    """Every url this page offers as the chapter's next page, in the order the check reads them.

    The check asks the same question of the same markup to decide whether a truncation blocks, so the
    two readers have to agree form for form: a pointer only one of them can see is a page named in a
    finding that neither of them can go and fetch.
    """
    out: list[str] = []
    if m := NEXT_VAR_RE.search(html or ""):
        out.append(m.group(1))
    for tag in ANCHOR_RE.finditer(html or ""):
        # The opening tag only: a `rel=next` in the anchor's own text is not a pointer.
        opening, inner = tag.group(1), tag.group(2)
        href = HREF_RE.search(opening)
        if href and (REL_NEXT_RE.search(opening) or NEXT_LABEL_RE.search(_TAG_RE.sub(" ", inner))):
            out.append(href.group(1))
    return out


def _next_url(html: str, current: str) -> str | None:
    """The next page of this chapter, as the page itself names it.

    The caller stops where the declared count or the URL's own shape says the chapter ends, so the
    same 下一章 link that ends a chapter and starts the next one is never followed past the end.
    """
    found = _next_urls(html)
    return urljoin(current, found[0]) if found else None


def _continues(seed: str, nxt: str) -> bool:
    """Is `nxt` another piece of the chapter that starts at `seed`, by the URL's own shape?

    The site names the pieces by extending the first piece's name (`7714_1.html` -> `7714_1_2.html`),
    or by paging the same path with a query; either way the link says it stays in this chapter. A
    link that does not extend it is the next chapter, however the page labelled it.
    """
    a, b = urlparse(nxt), urlparse(seed)
    if (a.scheme, a.netloc, a.path) == (b.scheme, b.netloc, b.path):
        return a.query != b.query
    if a.netloc != b.netloc or a.path.rsplit("/", 1)[0] != b.path.rsplit("/", 1)[0]:
        return False
    stem = b.path.rsplit("/", 1)[1].rsplit(".", 1)[0]
    return re.fullmatch(re.escape(stem) + r"_\d{1,4}", a.path.rsplit("/", 1)[1].rsplit(".", 1)[0]) is not None
