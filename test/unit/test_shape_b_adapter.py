from __future__ import annotations

import pytest

from adapters.base import Blocked, Fetched
from adapters.examples.shape_b import HOSTS, ShapeBAdapter
from app.text.html_extract import ExtractError
from test.mocks.synthetic_site import SYNTH_AUTHOR, SYNTH_TITLE, bid_of, paginated_like

ORIGIN = "https://shape-b.example"
STEM = "19_b/bkbsP"
INDEX = f"{ORIGIN}/gl/{STEM}.html"
PAGE = f"{ORIGIN}/gl/{STEM}_2.html"
PAGES = 60


def site() -> dict[str, bytes]:
    return {f"{ORIGIN}{path}": raw for path, raw in paginated_like(book_id=STEM, pages=PAGES).paths.items()}


class DictFetcher:
    """What the guest injects, backed by generated pages."""

    def __init__(self, pages: dict[str, str | bytes] | None = None) -> None:
        self.pages = {k: (v if isinstance(v, bytes) else v.encode("utf-8")) for k, v in (pages or {}).items()}
        base = site()
        for k, v in base.items():
            self.pages.setdefault(k, v)
        self.calls: list[tuple[str, dict | None]] = []

    def fetch(self, url: str, *, headers: dict | None = None, browser: bool = False) -> Fetched:
        self.calls.append((url, headers))
        if url in self.pages:
            return Fetched(url=url, status=200, body=self.pages[url], via="http")
        return Fetched(url=url, status=404, body=b"<html>not found</html>", via="http")


@pytest.fixture
def adapter() -> ShapeBAdapter:
    return ShapeBAdapter()


@pytest.fixture
def fetch() -> DictFetcher:
    return DictFetcher()


@pytest.fixture
def probe(adapter, fetch):
    return adapter.probe(fetch, PAGE)


def test_matches_only_the_sites_hosts(adapter):
    for host in HOSTS:
        assert adapter.matches(f"https://www.{host}/gl/{STEM}.html"), host
        assert adapter.matches(f"https://{host}/gl/{STEM}.html"), host
    for host in ("evil.com", "shape-b.example.evil.com", "notshape-b.example"):
        assert not adapter.matches(f"https://{host}/gl/{STEM}.html"), host


def test_any_page_url_resolves_to_the_page_that_carries_the_toc(adapter):
    assert adapter.index_url(DictFetcher(), PAGE) == INDEX
    assert adapter.index_url(DictFetcher(), f"{ORIGIN}/gl/{STEM}_118.html") == INDEX
    assert adapter.book_id(PAGE) == f"/gl/{STEM}"
    assert adapter.page_of(PAGE) == 2 and adapter.page_of(INDEX) == 1
    assert adapter.page_url(INDEX, 3) == f"{ORIGIN}/gl/{STEM}_3.html"


def test_probe_reads_identity_from_a_page_that_has_no_fields(adapter, probe):
    meta = probe.meta
    assert meta.title == f"{SYNTH_TITLE}_{SYNTH_AUTHOR}【完结】"
    assert meta.author == SYNTH_AUTHOR
    assert meta.status == "已完结" and meta.complete, "an ongoing-looking novel would be polled forever"
    assert "标签一" in meta.tags and "标签三" in meta.tags
    assert f"作者：{SYNTH_AUTHOR}" in (meta.synopsis or ""), "the line the author is parsed from must survive"
    assert len(meta.synopsis or "") > 40, "the blurb arrived as prose, not as a stub"
    assert meta.extra["book_id"] == bid_of(STEM) and meta.extra["canonical"] == INDEX
    assert probe.bulk_links == () and adapter.bulk(DictFetcher(), meta) is None


def test_the_chapter_list_is_the_sites_own_page_list(adapter, probe):
    refs = probe.chapters
    assert len(refs) == PAGES and len({r.url for r in refs}) == len(refs)
    assert refs[0].number == 1 and refs[0].url.endswith(f"{STEM}_2.html"), refs[0]
    assert refs[-1].number == len(refs), "the labels run 1..N with no gap"
    assert [r.number for r in refs] == sorted(r.number for r in refs)
    assert all(r.url.endswith(f"_{n + 1}.html") for r in refs if (n := r.number) is not None)


def test_a_missing_table_of_contents_is_a_blocked_site_not_an_empty_novel(adapter):
    with pytest.raises(Blocked):
        adapter.probe(DictFetcher(pages={INDEX: "<html><body>请验证您是人类</body></html>"}), INDEX)


def test_a_page_becomes_a_chapter_without_the_sites_chrome(adapter, probe, fetch):
    ch = adapter.chapter(fetch, probe.chapters[0])
    text = ch.body.markdown()
    assert ch.number == 1 and ch.kind == "chapter" and ch.metadata["site_page"] == 2
    assert ch.metadata["adapter"] == "shape_b@1.0.0"
    assert len(ch.body.blocks) > 10 and ch.body.char_count > 300
    assert ch.body.paragraphs[0].startswith("第001章"), "the page opens with the author's own marker"
    assert sum(1 for p in ch.body.paragraphs if len(p) >= 20) > 8, "real paragraphs, one per site <p>"
    assert not any(p.startswith("　") for p in ch.body.paragraphs), "the ideographic indent is stripped"
    for junk in ("传送门", "提示：如果觉得本站", "下一页", "尾页", "首页", "所属专题", "小说简介"):
        assert junk not in text, junk
    names = [t["name"] for t in ch.metadata["transforms"]]
    assert "drop_intro_furniture" in names and "strip_watermarks" in names
    dropped = next(t for t in ch.metadata["transforms"] if t["name"] == "drop_intro_furniture")
    assert dropped["chars_before"] > dropped["chars_after"], "the blurb above chapter one was dropped"


def test_a_page_without_the_article_element_raises_instead_of_returning_nothing(adapter, probe, fetch):
    fetch.pages[f"{ORIGIN}/gl/{STEM}_3.html"] = "<html><body>新皮肤</body></html>".encode()
    ref = probe.chapters[1]
    assert ref.url.endswith(f"{STEM}_3.html")
    with pytest.raises(ExtractError):
        adapter.chapter(fetch, ref)


def test_pages_carry_a_referer_and_no_declared_user_agent(adapter, probe, fetch):
    adapter.probe(fetch, INDEX)
    adapter.chapter(fetch, probe.chapters[0])
    assert len(fetch.calls) >= 3, "the probe fixture, the probe here, and the page"
    for _, headers in fetch.calls:
        assert "User-Agent" not in headers, "the UA is the browser's to announce, not the adapter's to declare"
    url, headers = fetch.calls[-1]
    assert url.endswith(f"{STEM}_2.html"), url
    assert headers["Referer"] == INDEX, "a content page arrives from the novel's own page"


def test_shape_b_has_no_bulk_tier_at_all(adapter, probe):
    fetch = DictFetcher()
    assert adapter.bulk_links(fetch, probe.meta) == ()
    assert adapter.bulk(fetch, probe.meta) is None
