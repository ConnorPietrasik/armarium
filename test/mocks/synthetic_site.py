"""Synthetic novel sites, generated. The test suite's only source of page bytes.

Two shapes, because one shape is not a contract:

*   **shape A** (`pilot_like`) - an index that lists every chapter, one page per chapter, and a
    whole-novel TXT on two mirrors. The interesting details are the awkward ones: the index numbers
    chapters from 1 while the first URL is a synopsis page, so the URL number is the chapter number
    plus one; the page repeats the chapter title as its first paragraph; the bytes are GB18030 and the
    meta tag lies about it; the download link exists only on a second page, on hosts that are not the
    novel host.
*   **shape B** (`paginated_like`) - no chapter list and no file to download. A page *is* a chapter,
    the list is of page numbers whose labels do not match their URLs, the novel's identity (title,
    author, finished) exists only as prose in the page, and the page stepper and the promo paragraphs
    live *inside* the same element as the prose.

Both are generated from a seed, so they are identical on every machine, and both use reserved
`*.example` hosts and made-up names, so nothing here is anything's site and nothing here is anything's
novel. The real sites' shapes are the adapters' business at runtime (`DESIGN.md`: no site knowledge in
git); what lives here is the *shape* those adapters have to survive, which is what the generic
machinery has to be tested against.
"""

from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass, field

#: Common characters, none of them anyone's sentence. Paragraph lengths vary the way real prose does,
#: because a fixture whose paragraphs are all 40 characters long tests a parser that has never met a
#: short line of dialogue.
POOL = list(
    "文学研究生活世界时间人们问题自然信息方法部分结果基本特征水平方向机会作用形式内容结构发展关系制度感觉表现理论过程系统能力条件要求影响现象观念态度"
)

#: Names that belong to nobody. The synthetic book is not a real book's title, and its characters are
#: not a real book's characters, so a test string can never be a quotation.
SYNTH_TITLE = "例书"
SYNTH_AUTHOR = "示例作者"
SYNTH_CHARACTERS = ("小甲", "小乙", "阿丙")


def words(seed: str, n: int) -> str:
    """Exactly `n` CJK characters, chosen from POOL by a seed."""
    rng = random.Random(_seed_of(seed))
    return "".join(rng.choice(POOL) for _ in range(n))


def _seed_of(text: str) -> int:
    """A stable integer for a string. `hash()` is salted per process, and a generator that differs
    between machines is a fixture that passes on one and fails on the other."""
    return int.from_bytes(hashlib.sha256(text.encode()).digest()[:8], "big")


def paragraph(seed: str, min_len: int = 25, max_len: int = 95) -> str:
    """One paragraph of plausible-looking prose: length varies, sentences end with a full stop."""
    rng = random.Random(_seed_of(seed))
    out: list[str] = []
    for i in range(rng.randint(1, 3)):
        out.append(words(f"{seed}|{i}", rng.randint(min_len, max_len)))
    return "。".join(out) + "。"


def chapter_titles(count: int, seed: str = "titles") -> list[str]:
    """Titles for chapters 1..count.

    Each title is seeded from its own index, so the first three titles of a 61-chapter site are the
    first three titles of a 3-chapter site. One rng across the loop would make every title depend on
    the chapter count, and a test that wants a short site would get a different book.
    """
    return [
        f"第{n}章 {words(f'{seed}|{n}', random.Random(_seed_of(f'{seed}|len|{n}')).randint(3, 6))}"
        for n in range(1, count + 1)
    ]


def chapter_paragraphs(chapter: int, count: int, seed: str) -> list[str]:
    return [paragraph(f"{seed}|{chapter}|{i}") for i in range(count)]


@dataclass
class SyntheticSite:
    """The bytes a site would serve, before anybody hosts them.

    `paths` is keyed by the URL path the site answers with, so a mock server is a route table over this
    dict and a fake fetcher can be a dict lookup - the same content drives the HTTP mock and the
    in-process adapter tests, which is what keeps the two from drifting apart.
    """

    shape: str
    book_id: str
    title: str
    author: str
    characters: tuple[str, ...]
    paths: dict[str, bytes] = field(default_factory=dict)
    #: hosts that serve the download but are not the novel host; `()` when the site has no bulk tier
    download_hosts: tuple[str, ...] = ()
    blurb: str = ""
    #: the page whose bytes are the "interesting" chapter page, kept for tests that want to look at one page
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
        f'<li><a href="/read/{book_id}/{n}.html">{"内容简介" if n == 1 else titles[n - 2]}</a></li>'
        for n in range(1, chapters + 2)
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
        # The site's own shape, and the reason the two tiers agree: the repeated title line sits
        # *outside* the body container, so it is chrome, while the prose inside the container is
        # indented. Put the title inside and the page path gains a block the whole-novel path
        # cannot have, and `bulk_chapters` stops matching `chapter`.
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
    *,
    book_id: str = "19_b/bkbsP",
    host: str = "shape-b.example",
    pages: int = 12,
    paras_per_page: int = 14,
    seed: str = "shape-b",
) -> SyntheticSite:
    """Shape B: a page is a chapter, the list is of pages, and the identity is prose.

    The details that make an adapter earn its keep: `第N页` labels point at `_{N + 1}.html` URLs, the
    blurb is repeated above the prose on the first content page, the stepper and two promo paragraphs
    are inside the same `<article>` as the prose, and the only place the author and the fact that the
    book is finished appear together is a sentence.
    """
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
    listing = "".join(
        f'<li><a href="/gl/{book_id}_{n + 1}.html">第{n}页</a></li>' for n in range(1, pages + 1)
    )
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
        body = [f"<p>\u3000\u3000{marks[n - 1]}</p>"] + [
            f"<p>\u3000\u3000{p}</p>" for p in chapter_paragraphs(n, paras_per_page, seed)
        ]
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
