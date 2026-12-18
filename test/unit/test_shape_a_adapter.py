"""The shape-A reference adapter against the generated shape-A site. Nothing here is anyone's site."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from adapters.base import PACE, Blocked, cross_check
from adapters.examples.shape_a import HOSTS, ShapeAAdapter
from app.fetch import DEFAULT_USER_AGENT, HttpFetcher
from test.mocks.synthetic_site import SYNTH_AUTHOR, SYNTH_TITLE, chapter_titles

BOOK = "27965"
LABELS = chapter_titles(61, "shape-a|titles")


@pytest.fixture
def adapter() -> ShapeAAdapter:
    return ShapeAAdapter()


@pytest.fixture
def probe(adapter, site):
    with HttpFetcher() as fetch:
        return adapter.probe(fetch, site.url(f"/read/{BOOK}/2.html"))


def test_matches_only_the_sites_hosts(adapter):
    for host in HOSTS:
        assert adapter.matches(f"https://{host}/read/{BOOK}/2.html"), host
    for host in ("evil.com", "shape-a.example.evil.com", "notshape-a.example"):
        assert not adapter.matches(f"https://{host}/read/{BOOK}/2.html"), host


def test_probe_reads_identity_from_the_page(adapter, probe):
    meta = probe.meta
    assert (meta.title, meta.author, meta.status) == (SYNTH_TITLE, SYNTH_AUTHOR, "已完结")
    assert meta.complete is True
    assert meta.size_hint == "137 KB"
    assert meta.cover_url.startswith("https://cover.shape-a.example/")
    assert len(meta.synopsis) > 60


def test_probe_orders_chapters_by_parsed_title_not_url(adapter, probe):
    numbered = probe.numbered
    assert [c.number for c in numbered] == list(range(1, 62))
    assert numbered[0].url.endswith(f"/read/{BOOK}/2.html")
    assert numbered[0].url != f"https://shape-a.example/read/{BOOK}/1.html"


def test_synopsis_entry_is_not_a_chapter(adapter, probe):
    assert probe.synopsis_ref is not None and probe.synopsis_ref.kind == "synopsis"
    assert probe.synopsis_ref.url.endswith(f"/read/{BOOK}/1.html")
    assert probe.synopsis_ref.number is None
    assert len(probe.chapters) == 62 and len(probe.numbered) == 61


def test_chapter_extraction_through_the_adapter(adapter, site, probe):
    with HttpFetcher() as fetch:
        chapter = adapter.chapter(fetch, probe.numbered[0])
    assert chapter.number == 1 and chapter.title == LABELS[0].split(" ", 1)[1]
    assert len(chapter.body.blocks) > 10
    assert chapter.body.author_notes, "author asides must be part of the chapter"
    assert not any(ln.startswith("　") for ln in chapter.text.splitlines()), "indent transform"
    assert "<p>" not in chapter.text and "href=" not in chapter.text
    assert chapter.metadata["adapter"] == "shape_a@1.0.0"
    names = [t["name"] for t in chapter.metadata["transforms"]]
    assert "strip_ideographic_indent" in names and "crlf_to_lf" in names


def test_ua_is_fixed_per_site(adapter, site, probe):
    with HttpFetcher() as fetch:
        adapter.chapter(fetch, probe.numbered[0])
        adapter.chapter(fetch, probe.numbered[1])
    uas = {r["ua"] for r in site.requests}
    # One UA for the whole site, and it is the box's: the adapter declares none of its own. A
    # visitor who changes what they call themselves between requests is a louder fingerprint than
    # any one of them is.
    assert len(uas) == 1, uas
    assert uas == {DEFAULT_USER_AGENT}, uas


def test_bulk_links_are_discovered_not_constructed(adapter, site, probe):
    with HttpFetcher() as fetch:
        links = adapter.bulk_links(fetch, probe.meta)
    assert len(links) == 2
    assert all("pass=" in link.url for link in links), "the per-novel token must come from the page"
    assert {link.url.split("/")[3] for link in links} == {"dl-one.example", "dl-two.example"}

    site.faults["no_bulk_link"] = True
    with HttpFetcher() as fetch:
        assert adapter.bulk_links(fetch, probe.meta) == (), "a landing-page change is a hard failure"


def test_bulk_download_is_one_request_and_decodes_gb18030(adapter, site, probe):
    with HttpFetcher() as fetch:
        bulk = adapter.bulk(fetch, probe.meta)
    assert bulk.metadata["encoding"] == "gb18030"
    assert len(bulk.doc.chapters) == 61
    assert bulk.doc.numbers == list(range(1, 62))
    assert hashlib.sha256(bulk.raw).hexdigest() == hashlib.sha256(site.bulk_bytes()).hexdigest(), (
        "what the store keeps is what the site sent, byte for byte"
    )
    assert len([p for p in site.paths_seen() if "doaction" in p]) == 1
    assert any(f"dl-{BOOK}" in p for p in site.paths_seen())


def test_bulk_file_needs_the_referer(adapter, site, probe):
    with HttpFetcher() as fetch:
        site.faults["require_referer"] = True
        bulk = adapter.bulk(fetch, probe.meta)
        referers = [r["referer"] for r in site.requests if "doaction" in r["path"]]
    assert len(bulk.doc.chapters) == 61
    assert all(f"/txt/dl-{BOOK}.html" in r for r in referers), "file fetch must carry the landing Referer"


def test_mirror_failover_tries_the_next_discovered_host(adapter, site, probe):
    site.faults["first_mirror_down"] = True
    with HttpFetcher() as fetch:
        bulk = adapter.bulk(fetch, probe.meta)
    assert len(bulk.links_tried) == 2
    assert "dl-two.example" in bulk.url
    assert len(bulk.doc.chapters) == 61


def test_bulk_chapters_match_chapter_pages_exactly(adapter, site, probe):
    with HttpFetcher() as fetch:
        page = adapter.chapter(fetch, probe.numbered[0])
        bulk = adapter.bulk(fetch, probe.meta)
    from_bulk = adapter.bulk_chapters(bulk)[0]
    assert [b.text for b in from_bulk.body.blocks] == [b.text for b in page.body.blocks]
    assert [b.kind for b in from_bulk.body.blocks] == [b.kind for b in page.body.blocks]
    assert from_bulk.via == "bulk" and page.via == "http"


def test_cross_check_is_clean_on_shape_a_and_catches_a_mismatch(adapter, site, probe):
    with HttpFetcher() as fetch:
        bulk = adapter.bulk(fetch, probe.meta)
    assert cross_check(probe, bulk) == []

    site.faults["drop_chapter"] = 5
    with HttpFetcher() as fetch:
        moved = adapter.probe(fetch, site.url(f"/read/{BOOK}/2.html"))
        bulk2 = adapter.bulk(fetch, moved.meta)
    problems = cross_check(moved, bulk2)
    assert problems and "count" in problems[0]


def test_watermarks_are_cleaned_from_this_site(adapter, site, probe):
    site.faults["watermark"] = True
    with HttpFetcher() as fetch:
        chapter = adapter.chapter(fetch, probe.numbered[0])
    assert not any("示例水印" in b.text for b in chapter.body.blocks)


def test_bot_wall_surfaces_as_blocked(adapter, site, probe):
    site.faults["block_chapters"] = True
    with HttpFetcher() as fetch, pytest.raises(Blocked) as exc:
        adapter.chapter(fetch, probe.numbered[0])
    assert exc.value.status == 403


def test_shape_a_proves_the_url_offset_rule(adapter, probe):
    assert probe.warnings == ()
    for ref in probe.numbered[:5]:
        url_num = int(ref.url.rsplit("/", 1)[1].split(".")[0])
        assert url_num == ref.number + 1


def test_the_pace_is_one_number(adapter):
    """The pacer owns the one pace; an adapter declares no politeness of its own."""
    assert PACE.wpm == 300
    assert PACE.reading_s(3_000) == 600.0, "a 3k chapter is ten minutes at 300 WPM"


def test_adapter_has_no_network_of_its_own(adapter):
    """The adapter takes a Fetcher; it must not import or open sockets itself."""
    import adapters.examples.shape_a as shape_a_mod

    src = Path(shape_a_mod.__file__).read_text(encoding="utf-8")
    for forbidden in ("import httpx", "import socket", "import requests", "urlopen"):
        assert forbidden not in src
    with pytest.raises(TypeError):
        adapter.probe()


def test_the_generator_and_the_adapter_agree_without_a_server():
    """The pair is the fixture, so agreement is checked directly: same seed, same bytes, same parse."""
    from test.mocks.synthetic_site import pilot_like

    site = pilot_like(book_id=BOOK)
    again = pilot_like(book_id=BOOK)
    assert sorted(site.paths) == sorted(again.paths)
    assert all(site.paths[p] == again.paths[p] for p in site.paths), "the seed is the fixture"
    html = site.text(site.sample)
    assert 'id="Content"' in html and "作者有话要说" in html
    body = html.split('id="Content"', 1)[1]
    assert body.count("<p>") == 61, "sixty paragraphs plus the author's note; the repeated title is chrome, outside the container"
    assert "第1章" in html and "第1章" not in body, "the repeated title line is outside the body container"
