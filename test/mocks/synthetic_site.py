"""Synthetic novel sites, generated. The test suite's only source of page bytes."""

from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass, field, replace
from functools import cache

POOL = list(
    "文学研究生活世界时间人们问题自然信息方法部分结果基本特征水平方向机会作用形式内容结构发展关系制度感觉表现理论过程系统能力条件要求影响现象观念态度"
)

SYNTH_TITLE = "例书"
SYNTH_AUTHOR = "示例作者"
SYNTH_CHARACTERS = ("小甲", "小乙", "阿丙")


def words(seed: str, n: int) -> str:
    """Exactly `n` CJK characters, chosen from POOL by a seed."""
    rng = random.Random(_seed_of(seed))
    return "".join(rng.choice(POOL) for _ in range(n))


def _seed_of(text: str) -> int:
    return int.from_bytes(hashlib.sha256(text.encode()).digest()[:8], "big")


def paragraph(seed: str, min_len: int = 25, max_len: int = 95) -> str:
    """One paragraph of plausible-looking prose: length varies, sentences end with a full stop."""
    rng = random.Random(_seed_of(seed))
    out: list[str] = []
    for i in range(rng.randint(1, 3)):
        out.append(words(f"{seed}|{i}", rng.randint(min_len, max_len)))
    return "。".join(out) + "。"


def chapter_titles(count: int, seed: str = "titles") -> list[str]:
    """Titles for chapters 1..count."""
    return [f"第{n}章 {words(f'{seed}|{n}', random.Random(_seed_of(f'{seed}|len|{n}')).randint(3, 6))}" for n in range(1, count + 1)]


def chapter_paragraphs(chapter: int, count: int, seed: str) -> list[str]:
    return [paragraph(f"{seed}|{chapter}|{i}") for i in range(count)]


@dataclass(frozen=True)
class SyntheticSite:
    """The bytes a site would serve, before anybody hosts them."""

    shape: str
    book_id: str
    title: str
    author: str
    characters: tuple[str, ...]
    paths: dict[str, bytes] = field(default_factory=dict)
    download_hosts: tuple[str, ...] = ()
    blurb: str = ""
    sample: str = ""

    def text(self, path: str) -> str:
        return self.paths[path].decode("utf-8", errors="replace")

    def bulk_text(self) -> str:
        for path, raw in self.paths.items():
            if path.endswith(".txt"):
                return raw.decode("gb18030").replace("\r\n", "\n")
        return ""


INDEX_HEADERS = (
    '<!DOCTYPE html><html><head><meta charset="utf-8">'
    '<meta property="og:novel:book_name" content="{title}">'
    '<meta property="og:novel:author" content="{author}">'
    '<meta property="og:novel:category" content="现代">'
    '<meta property="og:novel:status" content="已完结">'
    '<meta property="og:description" content="{blurb}">'
    '<meta property="og:image" content="https://cover.{host}/c/{book}.jpg">'
    '<meta property="og:novel:update_time" content="2026-01-01 08:00">'
    '<meta http-equiv="Content-Type" content="text/html; charset=gbk">'
    '<link rel="canonical" href="https://{host}/read/{book}/">'
    "</head><body>"
)


def pilot_like(
    *, book_id: str = "27965", host: str = "shape-a.example", chapters: int = 61, paras_per_chapter: int = 60, seed: str = "shape-a"
) -> SyntheticSite:
    # Generation is deterministic, so build once and hand out a copy: the dataclass is frozen and
    # `paths` is a fresh dict, so a fixture that wants to tweak its site cannot leak into the next test.
    cached = _pilot_like(book_id=book_id, host=host, chapters=chapters, paras_per_chapter=paras_per_chapter, seed=seed)
    return replace(cached, paths=dict(cached.paths))


@cache
def _pilot_like(
    *,
    book_id: str = "27965",
    host: str = "shape-a.example",
    chapters: int = 61,
    paras_per_chapter: int = 60,
    seed: str = "shape-a",
) -> SyntheticSite:
    """Shape A: an index, one page per chapter, a TXT on two mirrors, and an off-by-one."""
    title, author = SYNTH_TITLE, SYNTH_AUTHOR
    titles = chapter_titles(chapters, f"{seed}|titles")
    blurb = paragraph(f"{seed}|blurb", 80, 130)
    mirror_one, mirror_two = "dl-one.example", "dl-two.example"
    token = hashlib.sha256(f"{seed}|token".encode()).hexdigest()[:16]

    listing = "".join(
        f'<li><a href="/read/{book_id}/{n}.html">{"内容简介" if n == 1 else titles[n - 2]}</a></li>' for n in range(1, chapters + 2)
    )
    index = (
        INDEX_HEADERS.format(title=title, author=author, blurb=blurb, host=host, book=book_id)
        + f'<h1>{title}</h1><div class="intro"><p class="t-intro">{blurb}</p></div>'
        + f'<div class="crumb"><a href="https://{host}/list/">现代 · 都市 · 完结</a></div>'
        + '<div class="info">更新时间：2026-01-01 · 137 KB</div>'
        + f'<ul class="chapter-list">{listing}</ul>'
        + f'<div class="opt"><a href="/txt/dl-{book_id}.html">TXT下载</a></div>'
        + "</body></html>"
    )

    def chapter_page(n: int, paragraphs: list[str], note: str | None = None) -> str:
        label = titles[n - 1]
        paras = [f"<p>\u3000\u3000{p}</p>" for p in paragraphs]
        if note:
            paras.append(f"<p>\u3000\u3000作者有话要说：{note}</p>")
        return (
            '<!DOCTYPE html><html><head><meta charset="utf-8"><title>'
            f"{label}</title></head><body class='read' data-aid='{book_id}' data-cid='{n + 1}'>"
            f"<div class='chapter_content pd6' id='{book_id}{n + 1}'>"
            f"<h1 id='BookName'>{label}</h1><div class='pd6'><p>{label}</p></div>"
            f'<span id="Content" class="f20"><br/>{"".join(paras)}</span></div>'
            '<script src="/js/read/page.js?v=1"></script>'
            "<script>if(/ExampleApp/.test(navigator.userAgent)){/* guard */}</script>"
            "</body></html>"
        )

    synopsis = (
        '<!DOCTYPE html><html><head><meta charset="utf-8">'
        f'<title>{title} 内容简介</title></head><body class="read"><div class="intro">'
        f'<h1 id="BookName">内容简介</h1><span id="Content" class="f20"><p>\u3000\u3000{blurb}</p></span>'
        "</div></body></html>"
    )

    landing = (
        '<!DOCTYPE html><html><head><meta charset="utf-8"><title>TXT</title></head><body>'
        f"<div>{title}由{author}创作，本站提供在线阅读与TXT下载服务。</div>"
        f'<a href="https://{mirror_one}/e/DownSys/doaction.php?bid={book_id}&pass={token}">下载一</a>'
        f'<a href="https://{mirror_two}/e/DownSys/doaction.php?bid={book_id}&pass={token}">下载二</a>'
        "</body></html>"
    )

    paths: dict[str, bytes] = {
        f"/read/{book_id}/": index.encode("utf-8"),
        f"/read/{book_id}/1.html": synopsis.encode("utf-8"),
        f"/txt/dl-{book_id}.html": landing.encode("utf-8"),
    }
    lines = [f"《{title}》", f"作者：{author}", "", "文案", blurb, ""]
    for n in range(1, chapters + 1):
        paragraphs = chapter_paragraphs(n, paras_per_chapter, seed)
        paths[f"/read/{book_id}/{n + 1}.html"] = chapter_page(
            n, paragraphs, note=paragraph(f"{seed}|note|{n}", 20, 40) if n == 1 or n % 5 == 0 else None
        ).encode("utf-8")
        lines.append(titles[n - 1])
        lines.extend(paragraphs)
        if n == 1 or n % 5 == 0:
            lines.append(f"作者有话要说：{paragraph(f'{seed}|note|{n}', 20, 40)}")
        lines.append("")
    paths[f"/download/{book_id}.txt"] = "\n".join(lines).replace("\n", "\r\n").encode("gb18030")

    return SyntheticSite(
        shape="index+bulk",
        book_id=book_id,
        title=title,
        author=author,
        characters=SYNTH_CHARACTERS,
        paths=paths,
        download_hosts=(mirror_one, mirror_two),
        blurb=blurb,
        sample=f"/read/{book_id}/2.html",
    )


def bid_of(book_id: str) -> str:
    """The site's own numeric id for the stem, derived rather than invented per call."""
    return str(_seed_of(book_id) % 100000)


def paginated_like(
    *, book_id: str = "19_b/bkbsP", host: str = "shape-b.example", pages: int = 12, paras_per_page: int = 14, seed: str = "shape-b"
) -> SyntheticSite:
    cached = _paginated_like(book_id=book_id, host=host, pages=pages, paras_per_page=paras_per_page, seed=seed)
    return replace(cached, paths=dict(cached.paths))


@cache
def _paginated_like(
    *,
    book_id: str = "19_b/bkbsP",
    host: str = "shape-b.example",
    pages: int = 12,
    paras_per_page: int = 14,
    seed: str = "shape-b",
) -> SyntheticSite:
    """Shape B: a page is a chapter, the list is of pages, and the identity is prose."""
    title, author = SYNTH_TITLE, SYNTH_AUTHOR
    blurb = paragraph(f"{seed}|blurb", 40, 70)
    identity = f"［示例］ 《{title}》作者：{author}【完结】　　文案　　{blurb}"
    tags = ("标签一", "标签二", "标签三")
    marks = [f"第{n:03d}章 {words(f'{seed}|mark|{n}', 4)}" for n in range(1, pages + 1)]

    def stepper(current: int) -> str:
        return (
            '<div class="pagination2"><a href="p_1.html">首页</a>'
            f'<a href="p_{max(current - 1, 1)}.html">上一页</a>'
            f'<a href="p_{min(current + 1, pages + 1)}.html">下一页</a>'
            f'<a href="p_{pages + 1}.html">尾页</a></div>'
        )

    promo = f"<p>提示：如果觉得本站不错，请收藏 {host}。</p><p>传送门：更多同类作品见 {host}/tuijian/。</p>"

    tags_html = " ".join(f'<a href="/tuijian/{t}">{t}</a>' for t in tags)
    listing = "".join(f'<li><a href="/gl/{book_id}_{n + 1}.html">第{n}页</a></li>' for n in range(1, pages + 1))
    index = (
        '<!DOCTYPE html><html><head><meta charset="utf-8">'
        f'<meta property="og:description" content="{identity}">'
        f'<link rel="canonical" href="https://{host}/gl/{book_id}.html">'
        "</head><body>"
        f'<div class="breadcrumb"><a href="https://{host}/gl/{book_id}.html">{title}_{author}【完结】</a></div>'
        f'<header class="article-header"><h1 class="article-title">{title}_{author}【完结】</h1>'
        f'<div class="meta"><time>2026年1月1日 00:00:00</time></div></header>'
        f'<article class="article-content"><p>小说简介：</p><p>\u3000\u3000{identity}</p>'
        f"<p>所属专题：{tags_html}</p></article>"
        f'<ul class="list clearfix">{listing}</ul>'
        f'<div class="bid">bid: {bid_of(book_id)}</div></body></html>'
    )

    paths: dict[str, bytes] = {f"/gl/{book_id}.html": index.encode("utf-8")}
    for n in range(1, pages + 1):
        body = [f"<p>\u3000\u3000{marks[n - 1]}</p>"] + [f"<p>\u3000\u3000{p}</p>" for p in chapter_paragraphs(n, paras_per_page, seed)]
        head = f"<p>\u3000\u3000{identity}</p>" if n == 1 else ""
        paths[f"/gl/{book_id}_{n + 1}.html"] = (
            '<!DOCTYPE html><html><head><meta charset="utf-8">'
            f"<title>{title}_{author}【完结】 第{n}页</title></head><body>"
            f'<article class="article-content">{head}{"".join(body)}{stepper(n)}{promo}</article>'
            "</body></html>"
        ).encode()

    return SyntheticSite(
        shape="paginated",
        book_id=book_id,
        title=title,
        author=author,
        characters=SYNTH_CHARACTERS,
        paths=paths,
        download_hosts=(),
        blurb=identity,
        sample=f"/gl/{book_id}_2.html",
    )


def split_like(
    *,
    book_id: str = "4820913",
    sid: str = "7714",
    host: str = "shape-c.example",
    chapters: int = 8,
    seed: str = "shape-c",
    unmarked: tuple[int, ...] = (7,),
) -> SyntheticSite:
    cached = _split_like(book_id=book_id, sid=sid, host=host, chapters=chapters, seed=seed, unmarked=unmarked)
    return replace(cached, paths=dict(cached.paths))


@cache
def _split_like(
    *,
    book_id: str = "4820913",
    sid: str = "7714",
    host: str = "shape-c.example",
    chapters: int = 8,
    seed: str = "shape-c",
    unmarked: tuple[int, ...] = (7,),
) -> SyntheticSite:
    """Shape C: a list of chapters, and each chapter cut over consecutive pages.

    The directory links the first piece of every chapter and nothing else, which is the whole point
    of the shape: a walk of the site can never find the second piece on its own, so an adapter that
    stitches has to name the URL of a page nobody fetched.
    """
    title, author = SYNTH_TITLE, SYNTH_AUTHOR
    blurb = paragraph(f"{seed}|blurb", 40, 70)
    # One chapter of one piece and one of three, so "stop where the page says the chapter ends" is
    # not a rule that only ever has one answer to check against. One chapter carries no piece marker
    # at all: there the only thing that says a page continues a chapter is the URL's own shape.
    pieces = {n: (1 if n == 2 else 3 if n == 5 else 2) for n in range(1, chapters + 1)}
    # The author renumbered two chapters, so the directory prints 第5章 where it prints 第4章's page.
    # A chapter numbered from its own title comes out of probe() out of order and the book is shelved
    # backwards; the position in the list is the reading order, and that is what shape C numbers by.
    called = {n: n for n in range(1, chapters + 1)}
    if chapters >= 5:
        called[4], called[5] = 5, 4

    def heading(n: int) -> str:
        return f"第{called[n]}章 {words(f'{seed}|t|{n}', 4)}"

    latest = "".join(f'<li><a href="/{book_id}/{sid}_{n}.html">{heading(n)}</a></li>' for n in range(chapters, max(chapters - 5, 0), -1))
    listing = "".join(f'<li><a href="/{book_id}/{sid}_{n}.html">{heading(n)}</a></li>' for n in range(1, chapters + 1))
    index = (
        '<!DOCTYPE html><html><head><meta charset="utf-8">'
        f"<title>{title}章節列表 - {host}</title>"
        f'<meta name="description" content="{title}, {author}在線閱讀">'
        "</head><body>"
        f'<nav><a href="https://{host}/">首页</a><a href="/{book_id}/">{title}</a></nav>'
        f'<div class="chaplist"><div class="header"><h3><span>{title}...最新章節</span></h3></div>'
        f'<ul class="flex">{latest}</ul>'
        f'<div class="header has-btn"><h3><span>{title}...全部章节</span></h3></div>'
        + f"<ul>{listing}</ul></div>"
        + f'<div class="intro"><p>{blurb}</p></div>'
        "</body></html>"
    )
    paths: dict[str, bytes] = {f"/{book_id}/dir": index.encode("utf-8")}
    for n in range(1, chapters + 1):
        total = pieces[n]
        head = heading(n)
        paras = chapter_paragraphs(n, 6 * total, seed)
        for p in range(1, total + 1):
            chunk = paras[(p - 1) * 6 : p * 6]
            nxt = f"/{book_id}/{sid}_{n}_{p + 1}.html" if p < total else f"/{book_id}/{sid}_{n + 1}.html"
            mark = "" if n in unmarked else f" ({p}/{total})"
            body = "".join(f"<p>\u3000\u3000{x}</p>" for x in chunk)
            ad = f'<div class="adBlock" data-ad="tamedia"><script>var ad = 1;</script><p>如果覺得本書不錯,請記得加入書架哦 {host}</p></div>'
            paths[f"/{book_id}/{sid}_{n}.html" if p == 1 else f"/{book_id}/{sid}_{n}_{p}.html"] = (
                "<!DOCTYPE html><html><head><meta charset='utf-8'>"
                f"<title>{head}{mark} - {title}</title></head><body id='read'>"
                '<div class="header"><ul class="nav"><li><a href="/">首页</a></li>'
                f'<li><a href="/{book_id}/dir">目錄</a></li></ul></div>'
                f'<div class="chapter-content"><h1> {head}{mark} </h1>'
                f'<div class="content py-5">{body}{ad}</div></div>'
                '<div class="read-prog-info"><span class="prevBtn">上一章</span>'
                '<span class="nextBtn">下一章</span></div>'
                f"<script> var nextUrl = '{nxt}'; var prevUrl = '/{book_id}/{sid}_{n}.html';</script>"
                "</body></html>"
            ).encode()
    return SyntheticSite(
        shape="split",
        book_id=book_id,
        title=title,
        author=author,
        characters=SYNTH_CHARACTERS,
        paths=paths,
        download_hosts=(),
        blurb=blurb,
        sample=f"/{book_id}/dir",
    )
