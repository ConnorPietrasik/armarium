"""Shape C: one chapter over several pages, and the check that refuses a chapter stored as a piece."""

from __future__ import annotations

import base64
from pathlib import Path

from adapters.base import ChapterRef, Fetched, FetchError
from adapters.examples import shape_c
from adapters.examples.shape_c import ShapeCAdapter
from app import scrape_contract
from app.scrape_contract import SAMPLE_CHAPTERS, accept_adapter, collect_evidence
from test.mocks.synthetic_site import chapter_paragraphs, split_like

ORIGIN = "https://shape-c.example"
SITE = split_like()
BOOK, SID = SITE.book_id, "7714"
SEED = f"{ORIGIN}/{BOOK}/dir"
# The generator's own split, so a test that hard-codes it is quoting the fixture and not a guess.
PIECES = {1: 2, 2: 1, 5: 3}
CHAPTERS = 8
EXAMPLES = Path(__file__).resolve().parents[2] / "adapters" / "examples"
SHAPE_C_SOURCE = (EXAMPLES / "shape_c.py").read_text(encoding="utf-8")


def pages() -> dict[str, bytes]:
    return {f"{ORIGIN}{path}": raw for path, raw in split_like(chapters=CHAPTERS).paths.items()}


class DictFetcher:
    def __init__(self, pool: dict[str, bytes] | None = None) -> None:
        self.pool = pages() if pool is None else pool
        self.asked: list[str] = []

    def fetch(self, url: str, *, headers: dict | None = None, browser: bool | None = None) -> Fetched:
        self.asked.append(url)
        raw = self.pool.get(url)
        if raw is None:
            raise FetchError(url, 404, "not generated")
        return Fetched(url=url, status=200, body=raw, headers={"content-type": "text/html"})


def evidence(fetch: DictFetcher, limit: int = 8) -> list[dict]:
    return collect_evidence(fetch, SEED, limit=limit, sleep=lambda _s: None)["pages"]


def test_the_directory_is_read_as_the_whole_book_and_not_the_newest_block():
    """The newest chapters sit in their own list above the whole book; that list is a duplicate."""
    probe = ShapeCAdapter().probe(DictFetcher(), SEED)
    assert [c.number for c in probe.chapters] == list(range(1, CHAPTERS + 1)), [c.number for c in probe.chapters]
    assert [c.url.rsplit("/", 1)[-1] for c in probe.chapters] == [f"{SID}_{n}.html" for n in range(1, CHAPTERS + 1)]
    assert all(c.url.endswith(f"_{n}.html") for n, c in enumerate(probe.chapters, start=1)), "one reference per chapter"
    assert probe.meta.title
    assert any("place in the directory" in w for w in probe.warnings), probe.warnings
    assert any("consecutive pages" in w for w in probe.warnings), probe.warnings


def test_a_short_book_still_reads_forwards():
    """Five chapters make the newest block and the whole book's list the same length, and the newest
    block is that list reversed — so length alone cannot pick, and picking wrong shelves the book
    backwards while every number still comes out sorted.
    """
    small = split_like(chapters=5)
    pool = {f"{ORIGIN}{path}": raw for path, raw in small.paths.items()}
    probe = ShapeCAdapter().probe(DictFetcher(pool), f"{ORIGIN}/{small.book_id}/dir")
    assert [c.url.rsplit("/", 1)[-1] for c in probe.chapters] == [f"{SID}_{n}.html" for n in range(1, 6)], [
        c.url.rsplit("/", 1)[-1] for c in probe.chapters
    ]
    assert [c.number for c in probe.chapters] == list(range(1, 6))


def test_a_chapter_is_the_joined_pieces_and_not_the_page_it_started_on():
    fetch = DictFetcher()
    adapter = ShapeCAdapter()
    probe = adapter.probe(fetch, SEED)
    for n, total in PIECES.items():
        chapter = adapter.chapter(fetch, probe.chapters[n - 1])
        want = [p.strip() for p in chapter_paragraphs(n, 6 * total, "shape-c")]
        got = [b.text.replace("\u3000", "").strip() for b in chapter.body.blocks]
        assert got == want, f"chapter {n} is not the whole chapter: {len(got)} of {len(want)} paragraphs"
        assert [p["url"].rsplit("/", 1)[-1] for p in chapter.metadata["pieces"]] == _piece_urls(n, total)
        assert all(p["kept"] for p in chapter.metadata["pieces"]), chapter.metadata["pieces"]


def test_a_chapter_that_is_one_page_is_still_one_chapter():
    fetch = DictFetcher()
    adapter = ShapeCAdapter()
    probe = adapter.probe(fetch, SEED)
    chapter = adapter.chapter(fetch, probe.chapters[1])
    assert len(chapter.metadata["pieces"]) == 1
    assert len(chapter.body.blocks) == 6


def test_the_join_stops_where_the_chapter_ends():
    """The next-page link that ends a chapter starts the next one, so following it is two chapters."""
    fetch = DictFetcher()
    adapter = ShapeCAdapter()
    probe = adapter.probe(fetch, SEED)
    first = adapter.chapter(fetch, probe.chapters[0])
    second = chapter_paragraphs(2, 6, "shape-c")[0].strip()
    assert all(second not in b.text for b in first.body.blocks), "chapter 1 swallowed the start of chapter 2"
    assert not any("_2_2" in p["url"] or f"{SID}_3.html" in p["url"] for p in first.metadata["pieces"])


def test_the_first_piece_is_asked_for_without_a_referer():
    """A request naming itself in its own referer is the anomaly: the first piece arrives plain, and
    every piece after it arrives from the piece before it.
    """
    inner = DictFetcher()
    asked: list[dict] = []

    class Recording:
        def fetch(self, url, *, headers=None, browser=None):
            asked.append({"url": url, "headers": dict(headers or {})})
            return inner.fetch(url, headers=headers, browser=browser)

    fetch = Recording()
    adapter = ShapeCAdapter()
    probe = adapter.probe(inner, SEED)
    asked.clear()
    adapter.chapter(fetch, probe.chapters[0])
    assert asked[0]["url"].endswith(f"{SID}_1.html"), asked[0]
    assert "Referer" not in asked[0]["headers"], asked[0]
    assert asked[1]["headers"].get("Referer", "").endswith(f"{SID}_1.html"), asked[1]


def test_a_site_that_over_states_its_count_does_not_buy_the_next_chapter():
    """The declared count is what usually stops the join, and it is the site's number: believing it
    past the end pastes chapter 2 onto chapter 1. A page numbering itself 1 is where the chapter ends.
    """
    path = f"{ORIGIN}/{BOOK}/{SID}_1.html"
    pool = pages()
    pool[path] = pool[path].decode().replace("(1/2)", "(1/3)").encode()
    fetch = DictFetcher(pool)
    probe = ShapeCAdapter().probe(fetch, SEED)
    chapter = ShapeCAdapter().chapter(fetch, probe.chapters[0])
    want = [p.strip() for p in chapter_paragraphs(1, 12, "shape-c")]
    got = [b.text.replace("\u3000", "").strip() for b in chapter.body.blocks]
    assert got == want, f"chapter 1 is {len(got)} of {len(want)} paragraphs"
    assert chapter.metadata["declared_pieces"] == 3, chapter.metadata


def test_the_check_does_not_tell_a_site_that_over_stated_its_count_to_join_the_next_chapter():
    """The check's half of the sentence the test above proves for `chapter()`: the adapter walked onto
    chapter 2's first page and correctly refused it, so there is nothing to join. Reading a `(1/1)` as
    no marker at all is what makes that page look like a discarded piece, and a blocking refusal of a
    correct draft costs a round and can park a novel that was never split.
    """
    pool = pages()
    pool[f"{ORIGIN}/{BOOK}/{SID}_1.html"] = pool[f"{ORIGIN}/{BOOK}/{SID}_1.html"].decode().replace("(1/2)", "(1/3)").encode()
    fetch = DictFetcher(pool)
    held = evidence(fetch)
    first = accept_adapter(SHAPE_C_SOURCE, held, seed_url=SEED, site_id="shape_c", executes=True)
    more = collect_evidence(fetch, SEED, extra=first["needed"], sleep=lambda _s: None)["pages"]
    out = accept_adapter(SHAPE_C_SOURCE, _merge(held, more), seed_url=SEED, site_id="shape_c", executes=True)
    assert out["ok"], out["findings"]
    assert not [f for f in out["findings"] if f["blocking"]], out["findings"]


def test_a_year_in_a_heading_is_not_a_piece_count_either():
    """The adapter's own half of the same sentence: `(2024/2025)` read as a count would send the join
    round the book, and on a site that answers every url it is the whole rest of the book in chapter 1.
    """
    path = f"{ORIGIN}/{BOOK}/{SID}_1.html"
    pool = pages()
    pool[path] = pool[path].decode().replace("<h1> ", "<h1>第1章 (2024/2025) ", 1).encode()
    fetch = DictFetcher(pool)
    probe = ShapeCAdapter().probe(fetch, SEED)
    chapter = ShapeCAdapter().chapter(fetch, probe.chapters[0])
    assert [p["url"].rsplit("/", 1)[-1] for p in chapter.metadata["pieces"]] == [f"{SID}_1.html", f"{SID}_1_2.html"]
    assert len(chapter.body.blocks) == 12


def test_a_chapter_the_adapter_stopped_short_of_is_a_refusal():
    """A page saying (1/2) and a chapter of one page is the quiet failure seen from the count: the
    pipeline cannot know a second piece is missing unless the page says so.
    """
    source = SHAPE_C_SOURCE.replace("if declared and len(pieces) >= total:", "if declared:", 1)
    assert source != SHAPE_C_SOURCE, "shape_c changed shape; this patch needs updating"
    held = evidence(DictFetcher())
    out = accept_adapter(source, held, seed_url=SEED, site_id="shape_c", executes=True)
    said = [f for f in out["findings"] if f["blocking"] and f["kind"] == "split"]
    assert any("part 1 of 2" in f["detail"] and "joined 1 of its 2" in f["detail"] for f in said), out["findings"]


def test_an_unmarked_split_chapter_is_followed_by_its_url_shape():
    """Chapter 7 carries no (i/N) on any of its pages: the next link staying inside the chapter's
    own URL family is the only thing that says the second page is a piece and not chapter 8, and
    leaving the family is the only thing that says the chapter ended.
    """
    fetch = DictFetcher()
    adapter = ShapeCAdapter()
    probe = adapter.probe(fetch, SEED)
    chapter = adapter.chapter(fetch, probe.chapters[6])
    assert [p["url"].rsplit("/", 1)[-1] for p in chapter.metadata["pieces"]] == [f"{SID}_7.html", f"{SID}_7_2.html"]
    assert all(p["kept"] for p in chapter.metadata["pieces"]), chapter.metadata["pieces"]
    want = [p.strip() for p in chapter_paragraphs(7, 12, "shape-c")]
    got = [b.text.replace("\u3000", "").strip() for b in chapter.body.blocks]
    assert got == want, f"chapter 7 is not the whole chapter: {len(got)} of {len(want)} paragraphs"
    eighth = chapter_paragraphs(8, 12, "shape-c")[0].strip()
    assert all(eighth not in b.text for b in chapter.body.blocks), "chapter 7 swallowed the start of chapter 8"


def test_no_piece_leaves_its_furniture_behind():
    fetch = DictFetcher()
    adapter = ShapeCAdapter()
    probe = adapter.probe(fetch, SEED)
    for n in PIECES:
        text = adapter.chapter(fetch, probe.chapters[n - 1]).text
        for junk in ("書架", "下一章", "上一章", "目錄", "var nextUrl", "<"):
            assert junk not in text, f"chapter {n} kept {junk!r}"


def test_the_check_asks_for_the_pieces_and_then_grades_them():
    """Why `needed` exists: a walk cannot find the second piece, a draft that stitches cannot be
    graded without it, so the check names the pages and they are fetched before the verdict.
    """
    fetch = DictFetcher()
    held = evidence(fetch)
    first = accept_adapter(SHAPE_C_SOURCE, held, seed_url=SEED, site_id="shape_c", executes=True)
    assert first["needed"], "a split chapter was graded without its second piece and nothing said so"
    assert all(u.rsplit("/", 1)[-1].count("_") == 2 for u in first["needed"]), first["needed"]

    more = collect_evidence(fetch, SEED, extra=first["needed"], sleep=lambda _s: None)["pages"]
    second = accept_adapter(SHAPE_C_SOURCE, _merge(held, more), seed_url=SEED, site_id="shape_c", executes=True)
    blocking = [f for f in second["findings"] if f["blocking"]]
    assert second["ok"], blocking
    assert len(second["samples"]) == 3, second["findings"]
    assert second["needed"] == []
    stitched = [s for s in second["samples"] if s["pieces"]]
    assert len(stitched) == 2, second["samples"]  # chapters 1 and 3 split; chapter 2 is one page
    for sample in stitched:
        assert all(p["used"] for p in sample["pieces"]), sample["pieces"]
    assert not [f for f in second["findings"] if f["kind"] == "split"], second["findings"]


def test_a_chapter_stored_as_one_of_its_pieces_is_a_refusal():
    """The quiet failure: real prose, half a chapter, and nothing downstream that can tell."""
    source = SHAPE_C_SOURCE.replace("total = max(total, piece[1])", "total = 1", 1)
    assert source != SHAPE_C_SOURCE, "shape_c changed shape; this patch needs updating"
    held = evidence(DictFetcher())
    out = accept_adapter(source, held, seed_url=SEED, site_id="shape_c", executes=True)
    assert not out["ok"], out["findings"]
    said = [f for f in out["findings"] if f["blocking"] and f["kind"] == "split"]
    assert said and "part 1 of 2" in said[0]["detail"], out["blocking"]


def test_a_piece_that_was_fetched_and_thrown_away_is_a_refusal():
    """Fetching the second piece and not joining it is the same chapter, and just as wrong."""
    source = SHAPE_C_SOURCE.replace("blocks.extend(body.blocks)", "blocks.extend(body.blocks if len(pieces) == 0 else [])", 1)
    assert source != SHAPE_C_SOURCE, "shape_c changed shape; this patch needs updating"
    fetch = DictFetcher()
    held = evidence(fetch)
    first = accept_adapter(source, held, seed_url=SEED, site_id="shape_c", executes=True)
    more = collect_evidence(fetch, SEED, extra=first["needed"], sleep=lambda _s: None)["pages"]
    out = accept_adapter(source, _merge(held, more), seed_url=SEED, site_id="shape_c", executes=True)
    assert not out["ok"], out["findings"]
    assert any(f["kind"] == "split" and "used none of it" in f["detail"] for f in out["findings"] if f["blocking"]), out["findings"]


def test_a_piece_whose_words_the_transforms_alter_is_still_counted_as_joined():
    """The site put invisible characters in the second piece, and `strip_zero_width` is a transform
    the adapter is told to apply: the chapter is the page afterwards, and comparing the two without
    taking that out of both is a blocking refusal against a draft that joined every piece.
    """
    pool = pages()
    path = f"{ORIGIN}/{BOOK}/{SID}_1_2.html"
    pool[path] = pool[path].decode("utf-8").replace("<p>", "<p>\u200b").encode("utf-8")
    fetch = DictFetcher(pool)
    held = evidence(fetch)
    first = accept_adapter(SHAPE_C_SOURCE, held, seed_url=SEED, site_id="shape_c", executes=True)
    more = collect_evidence(fetch, SEED, extra=first["needed"], sleep=lambda _s: None)["pages"]
    out = accept_adapter(SHAPE_C_SOURCE, _merge(held, more), seed_url=SEED, site_id="shape_c", executes=True)
    assert out["ok"], out["findings"]
    assert not [f for f in out["findings"] if f["kind"] == "split"], out["findings"]


def test_a_walk_of_this_site_cannot_find_the_second_piece_on_its_own():
    """The reason the pipeline has to go and ask for the pages a draft names."""
    fetch = DictFetcher()
    held = evidence(fetch, limit=6)
    held_urls = {p["url"] for p in held}
    assert not [u for u in held_urls if u.rsplit("/", 1)[-1].count("_") == 2], sorted(held_urls)
    more = collect_evidence(fetch, SEED, extra=[f"{ORIGIN}/{BOOK}/{SID}_1_2.html"], sleep=lambda _s: None)
    assert [p["url"].rsplit("/", 1)[-1] for p in more["pages"]] == [f"{SID}_1_2.html"]
    assert more["pages"][0]["asked_for"] is True
    assert more["meta"]["asked_for"] == [f"{ORIGIN}/{BOOK}/{SID}_1_2.html"]


def test_a_chapter_the_evidence_cannot_serve_is_named_not_dropped():
    """Grading runs over the pages in hand — but a chapter the probe listed first and the walk never
    found is named, not silent: a draft passing on three chapters of a book it was never shown is
    the failure the held-refs grading was added to prevent.
    """
    fetch = DictFetcher()
    held = evidence(fetch, limit=4)
    out = accept_adapter(SHAPE_C_SOURCE, held, seed_url=SEED, site_id="shape_c", executes=True)
    said = [f["detail"] for f in out["findings"] if f["kind"] == "coverage" and "not graded" in f["detail"]]
    assert any("7714_1.html" in d for d in said), out["findings"]
    assert any("7714_3.html" in d for d in said), out["findings"]


def test_a_pointer_on_a_piece_names_the_page_after_it():
    """The seed's pointer names a page already held; only the piece's own pointer names the one
    that is missing. A draft that joined piece 2 of a declared 3 is answered from piece 2's page,
    and a `needed` that read only the seed's would send it back with nothing to fetch.
    """
    source = SHAPE_C_SOURCE.replace("if declared and len(pieces) >= total:", "if declared and len(pieces) >= total - 1:", 1)
    assert source != SHAPE_C_SOURCE, "shape_c changed shape; this patch needs updating"
    fetch = DictFetcher(_pool_with_a_third_piece())
    held = evidence(fetch, limit=10)
    checks = accept_adapter(source, held, seed_url=SEED, site_id="shape_c", executes=True)
    said: list[str] = []
    for _ in range(3):
        said += list(checks["needed"])
        if not checks["needed"]:
            break
        more = collect_evidence(fetch, SEED, extra=checks["needed"], sleep=lambda _s: None)["pages"]
        held = _merge(held, more)
        checks = accept_adapter(source, held, seed_url=SEED, site_id="shape_c", executes=True)
    assert any(u.endswith("7714_3_3.html") for u in said), said


def _merge(held: list[dict], more: list[dict]) -> list[dict]:
    by_url = {str(p["url"]): p for p in held}
    by_url.update({str(p["url"]): p for p in more})
    return list(by_url.values())


def _pool_with_a_third_piece() -> dict[str, bytes]:
    """Chapter 3 cut over three pages instead of two: the second piece is the only page that names
    the third, and the third is a page no walk ever found.
    """
    pool = pages()
    first = f"{ORIGIN}/{BOOK}/{SID}_3.html"
    second = f"{ORIGIN}/{BOOK}/{SID}_3_2.html"
    third = f"{ORIGIN}/{BOOK}/{SID}_3_3.html"
    pool[first] = pool[first].decode().replace("(1/2)", "(1/3)").encode()
    two = (
        pool[second].decode().replace("(2/2)", "(2/3)").replace(f"nextUrl = '/{BOOK}/{SID}_4.html'", f"nextUrl = '/{BOOK}/{SID}_3_3.html'")
    )
    pool[second] = two.encode()
    pool[third] = two.replace("(2/3)", "(3/3)").replace(f"nextUrl = '/{BOOK}/{SID}_3_3.html'", f"nextUrl = '/{BOOK}/{SID}_4.html'").encode()
    return pool


def _piece_urls(chapter: int, total: int) -> list[str]:
    out = [f"{SID}_{chapter}.html"]
    out += [f"{SID}_{chapter}_{p}.html" for p in range(2, total + 1)]
    return out


def test_the_two_piece_bounds_are_the_same_number():
    """The adapter may not import `app.scrape_contract`, so the bound is written down twice — and a
    bound the two disagree about is a chapter the check asks the guest for and `chapter()` refuses to
    fetch: a page the pipeline went and paid for, and a chapter stored as one piece of it.

    The acceptance rule is written down twice for the same reason, and it is the half that bit: a
    `(1/1)` the adapter reads as a piece and the check reads as no marker makes a chapter's own last
    page look like a fetched-and-discarded piece, and the draft is refused for being right.
    """
    assert shape_c.MAX_PARTS == scrape_contract.MAX_PARTS, (
        f"shape_c caps a chapter at {shape_c.MAX_PARTS} piece(s) and the check believes up to {scrape_contract.MAX_PARTS}"
    )
    for heading in (
        "<h1>第1章 内征本式 (1/2)</h1>",
        "<h1>第2章 生系问然 (1/1)</h1>",
        f"<h1>第3章 (2/{shape_c.MAX_PARTS})</h1>",
        f"<h1>第4章 (1/{shape_c.MAX_PARTS + 1})</h1>",
        "<h1>第5章 (2024/2025)</h1>",
        "<h1>第6章 力结机生</h1>",
        "<h1>第7章 (1 OF 2)</h1>",
        "<h1>第8章 无标记</h1><h1>第9章 (1/2)</h1>",
        "<title>第10章 (1/2)</title>",
    ):
        assert shape_c._piece_of(heading) == scrape_contract._part_of(heading), (
            f"the two readers disagree about {heading!r}: {shape_c._piece_of(heading)} against {scrape_contract._part_of(heading)}"
        )


def test_the_two_next_page_readers_take_the_same_forms():
    """A pointer the check can see has to be one `chapter()` can follow: the blocking finding names
    a page for the top-up to fetch, and a draft that cannot read the pointer is told to join a page
    it was never given the means to ask for.

    The whole list is compared and not just the first hit, because a page can carry more than one
    pointer and the two readers answering different questions about it is how one of them ends up
    naming a page the other cannot go and fetch.
    """
    forms = (
        "var nextUrl = '/b/2_2.html';",
        "nextUrl = '/b/2_2.html';",
        "var nextUrl='/b/2_2.html';",
        "nextUrl: '/b/2_2.html'",
        "<a rel='next' href='/b/2_2.html'>下一頁</a>",
        '<a href="/b/2_2.html" rel="next">next</a>',
        "<a href='/b/2_2.html'>下一頁</a>",
        "<a href='/b/2_2.html'>下一页</a>",
        "<a href='/b/2_2.html'>翻到下一頁</a>",
        "<a href='/b/2_2.html' rel='nofollow'>next</a>",
        "<a data-href='/b/nope.html' href='/b/2_2.html' rel='next'>n</a>",
        "<div class='read-prog-info'><span class='nextBtn'>下一章</span></div>",
    )
    for page in forms:
        assert shape_c._next_urls(page) == scrape_contract._next_hrefs(page), (
            f"the two readers disagree about {page!r}: {shape_c._next_urls(page)} against {scrape_contract._next_hrefs(page)}"
        )
    # and the one `chapter()` follows is the one the check reads first
    assert (
        shape_c._next_url("<a rel='next' href='/b/2_2.html'>下一頁</a>", "https://a.example/b/2_1.html") == "https://a.example/b/2_2.html"
    )


def test_a_chapter_over_a_site_that_pages_with_rel_next_is_still_joined():
    """The shape the reader above exists for, end to end: a site whose only pointer is a pager link.

    A draft written from an example that reads `nextUrl` alone stores one piece of a two-piece
    chapter on this site and is told to read a pointer it has no reader for.
    """

    def page(n: int, total: int, nxt: str) -> bytes:
        mark = f" ({n}/{total})"
        return (
            f"<html><head><title>第1章 青云宗{mark} - 書名</title></head><body>"
            f'<div class="content py-5"><p>第{n}段正文，長到足以和章節裡的段落比對。</p></div>'
            f"<a rel='next' href='{nxt}'>下一頁</a></body></html>"
        ).encode()

    first, second = f"/{BOOK}/{SID}_1.html", f"/{BOOK}/{SID}_1_2.html"
    directory = (
        f'<html><head><title>書名章節列表</title></head><body><ul><li><a href="{first}">第1章 青云宗</a></li></ul></body></html>'
    ).encode()
    pool = {
        f"{ORIGIN}/{BOOK}/dir": directory,
        f"{ORIGIN}{first}": page(1, 2, second),
        f"{ORIGIN}{second}": page(2, 2, f"/{BOOK}/{SID}_2.html"),
    }
    held = [{"url": url, "name": "p", "text": "x", "raw_b64": base64.b64encode(raw).decode(), "status": 200} for url, raw in pool.items()]
    out = accept_adapter(SHAPE_C_SOURCE, held, seed_url=f"{ORIGIN}/{BOOK}/dir", site_id="shape_c", executes=True)
    assert out["loaded"], out["findings"]
    # one chapter of the evidence, joined whole, and nothing left for the top-up to go and fetch
    assert not [f for f in out["findings"] if f["kind"] == "split"], out["findings"]
    assert out["needed"] == [], out["needed"]
    assert [s["number"] for s in out["samples"]] == [1], out["samples"]
    assert out["samples"][0]["chars"] > 20, out["samples"][0]


def test_an_ad_that_never_closes_does_not_take_the_chapter_with_it():
    """Unbalanced divs are what these sites are made of, and a drop that walks the div depth has to
    survive one: an ad whose `</div>` is missing would otherwise swallow every div after it — the
    chapter's own container first among them — and the adapter would come back with nothing.
    """
    body = "<p>\u3000\u3000正文第一段，長到足以和章節裡的段落比對。</p>"
    # the ad opens, the chapter's own container sits inside it, and the ad's `</div>` never comes
    broken = (
        "<html><head><title>第1章 (1/1) - 書名</title></head><body>"
        f'<div class="adBlock"><script>var ad = 1;</script>'
        f'<div class="content py-5">{body}</div>'
        "</body></html>"
    ).encode()
    fetch = DictFetcher({f"{ORIGIN}/{BOOK}/{SID}_1.html": broken})
    chapter = ShapeCAdapter().chapter(fetch, ChapterRef(url=f"{ORIGIN}/{BOOK}/{SID}_1.html", number=1, title="第1章", kind="chapter"))
    assert chapter.body.blocks, "the unclosed ad ate the chapter's own container"
    assert "var ad" not in chapter.text


def test_a_drop_stops_at_the_div_it_was_told_to_drop():
    """The nested case the depth walk is for, still held: an ad that nests a div inside itself is one
    ad, and stopping at the first `</div>` leaves the rest of it in the prose.
    """
    html = '<div class="content py-5"><p>正文</p><div class="adBlock"><div><p>如果覺得本書不錯</p></div></div></div><p>尾部</p>'
    kept = shape_c._drop_chrome(html)
    assert "如果覺得本書不錯" not in kept, kept
    assert "尾部" in kept, "the drop ran past the ad it was told to remove"


# --- what the check says about a chapter it cannot see whole --------------------------------------


def _one_piece_short(source_patch: str) -> str:
    """The draft that joins one piece of three: the case every claim below is about."""
    patched = SHAPE_C_SOURCE.replace("if declared and len(pieces) >= total:", source_patch, 1)
    assert patched != SHAPE_C_SOURCE, "shape_c changed shape; this patch needs updating"
    return patched


def test_a_refusal_does_not_contradict_the_report_beside_it():
    """A blocking finding the reader of `checks.json` can argue with is worse than a vague one: it
    tells the drafter to do what the same report shows is already done.

    The draft that stops at two pages of a declared three *kept* the second one — `pieces` says so in
    numbers — so the finding has to say the count is short, and may name the extra ask as a fact
    without turning it into "kept none of it".
    """
    source = _one_piece_short("if declared and len(pieces) >= total - 1:")
    fetch = DictFetcher(_pool_with_a_third_piece())
    held = evidence(fetch, limit=10)
    checks = accept_adapter(source, held, seed_url=SEED, site_id="shape_c", executes=True)
    more = collect_evidence(fetch, SEED, extra=checks["needed"], sleep=lambda _s: None)["pages"]
    out = accept_adapter(source, _merge(held, more), seed_url=SEED, site_id="shape_c", executes=True)
    said = [f for f in out["findings"] if f["kind"] == "split" and f["blocking"] and "part 1 of 3" in f["detail"]]
    assert said, out["findings"]
    assert "kept none of it" not in said[0]["detail"], said[0]["detail"]
    assert "joined 2 of its 3 page(s)" in said[0]["detail"], said[0]["detail"]
    kept = [s for s in out["samples"] if s["pieces"]]
    assert kept and all(p["used"] for p in kept[0]["pieces"]), kept


def _held(pool: dict[str, bytes], *paths: str) -> list[dict]:
    """Evidence documents built straight from the generator, holding exactly the pages named.

    A walk cannot do this: it follows the directory and so never finds a second piece, which is the
    whole reason the top-up exists. A test about which pages the top-up is sent after has to be able
    to hold some and not others.
    """
    return [
        {"url": f"{ORIGIN}{path}", "name": "p", "text": "x", "raw_b64": base64.b64encode(pool[f"{ORIGIN}{path}"]).decode(), "status": 200}
        for path in paths
    ]


PIECES_OF_ONE = (f"/{BOOK}/dir", f"/{BOOK}/{SID}_1.html", f"/{BOOK}/{SID}_1_2.html", f"/{BOOK}/{SID}_2.html")


def test_the_check_never_sends_the_top_up_after_a_chapter_it_was_not_grading():
    """Which of the chapter's pages may send the top-up anywhere is read off the page's own count.

    A chapter that claims 99 pages and joins the three it can reach is short of 99 whatever the site
    really has, so the finding fires — and the pages it fetched last are chapter 2's, whose pointer is
    chapter 3. Following that sends the guest to pay for a page of a book the verdict is not about,
    and puts it in the evidence as though it were a piece of chapter 1.
    """
    pool = pages()
    path = f"{ORIGIN}/{BOOK}/{SID}_1.html"
    pool[path] = pool[path].decode().replace("(1/2)", "(1/99)").encode()
    out = accept_adapter(SHAPE_C_SOURCE, _held(pool, *PIECES_OF_ONE), seed_url=SEED, site_id="shape_c", executes=True)
    said = [f for f in out["findings"] if f["kind"] == "split"]
    assert said and "part 1 of 99" in said[0]["detail"], out["findings"]
    # every page the verdict wants has to be one of the chapter it is grading
    assert not [u for u in out["needed"] if not u.rsplit("/", 1)[-1].startswith(f"{SID}_1")], out["needed"]


def test_the_coverage_line_counts_what_ran_and_not_what_was_tried():
    """A chapter whose `chapter()` raised is a finding of its own. Counting it among the samples a
    reader of this line goes and look for sends them to a sample that is not there.
    """
    pool = pages()
    held = _held(pool, *PIECES_OF_ONE)
    out = accept_adapter(SHAPE_C_SOURCE, held, seed_url=SEED, site_id="shape_c", executes=True)
    said = [f["detail"] for f in out["findings"] if "references found" in f["detail"]]
    assert said, out["findings"]
    # chapter 3 is among the pages graded and its second piece is not in the evidence, so it raises
    assert len(out["samples"]) < SAMPLE_CHAPTERS, f"everything ran, so this proves nothing: {out['findings']}"
    assert f"{len(out['samples'])} executed" in said[0], said
