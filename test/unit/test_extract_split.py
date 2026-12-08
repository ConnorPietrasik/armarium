"""Extraction from HTML and splitting of the whole-novel TXT: the two fetch tiers must
produce the same shape, or the bulk/per-chapter cross-check is comparing different
things."""

from __future__ import annotations

import pytest

from app.text.html_extract import (
    ExtractError,
    blocks_from_text,
    extract_blocks,
    normalize_body,
    page_signals,
    parse_markdown,
)
from app.text.normalize import step
from app.text.split import count_headings, parse_header, split_bulk
from test.mocks.synthetic_site import chapter_titles, pilot_like

#: A three-chapter shape-A site: enough to hold a header, a blurb and a bulk slice whose
#: chapter offsets are worth asserting, small enough to read in a test run.
_SITE = pilot_like(book_id="27965", chapters=3)
CHAPTER_HTML = _SITE.text("/read/27965/2.html")
INDEX_HTML = _SITE.text("/read/27965/")
# The whole-novel file as the site sends it, then decoded to text with CRLF left in place:
# adapters declare crlf_to_lf before splitting, so the helpers here do the same.
BULK_SLICE = _SITE.bulk_text()
CHAPTER_ONE = chapter_titles(3, "shape-a|titles")[0]
TRANSFORMS = (
    step("crlf_to_lf"),
    step("strip_zero_width"),
    step("strip_ideographic_indent"),
    step("strip_watermarks"),
    step("collapse_blank_lines"),
)


def test_body_selector_and_heading_are_found():
    body = extract_blocks(CHAPTER_HTML)
    assert body.title == CHAPTER_ONE
    assert len(body.blocks) > 10
    assert body.char_count > 300


def test_duplicated_title_paragraph_is_not_in_the_body():
    """The page repeats the <h1> as the first <p>; keeping it would double every title in
    the reader and in the translation."""
    body = extract_blocks(CHAPTER_HTML)
    assert all(not b.text.startswith("第1章") for b in body.blocks)


def test_author_notes_are_kept_and_marked_not_stripped():
    """作者有话要说 blocks are real content (the reader renders them distinctly)."""
    body = extract_blocks(CHAPTER_HTML)
    assert body.author_notes, "author's asides must survive extraction"
    assert body.blocks[-1].kind == "author_note"
    assert any("作者有话要说" in n for n in body.author_notes)
    assert body.paragraphs.index(body.author_notes[0]) > 5, "the note comes after the fiction"


def test_markdown_round_trip_preserves_block_kinds():
    body = extract_blocks(CHAPTER_HTML)
    again = parse_markdown(body.markdown())
    assert [b.kind for b in again] == [b.kind for b in body.blocks]
    assert [b.text for b in again] == [b.text for b in body.blocks]


def test_missing_body_selector_is_an_error_not_an_empty_chapter():
    with pytest.raises(ExtractError):
        extract_blocks("<html><body><p>nothing here</p></body></html>")


def test_signals_report_the_site_shape_for_breakage_triage():
    signals = page_signals(CHAPTER_HTML)
    assert signals["has_content_span"] is True
    assert signals["p_count"] > 10
    assert "ExampleApp" in signals["ua_markers"]  # the guard script that branches on the UA


def test_bulk_split_keeps_header_records():
    doc = split_bulk(BULK_SLICE)
    assert doc.fields["作者"] == "示例作者"
    assert "例书" in doc.header
    assert len(doc.blurb) > 40 and "内容标签" not in doc.blurb
    assert [c.number for c in doc.chapters] == [1, 2, 3]
    assert doc.chapters[0].title == CHAPTER_ONE.split(" ", 1)[1]
    assert doc.unparsed_headings == []


def test_bulk_headings_are_counted_for_the_cross_check():
    doc = split_bulk(BULK_SLICE)
    assert count_headings(BULK_SLICE) == len(doc.chapters) == 3


def test_parse_header_separates_blurb_from_metadata():
    fields, blurb = parse_header("《测试》\n作者：某人\n\n文案\n第一段\n第二段\n\n内容标签：甜文\n主角：甲")
    assert fields["作者"] == "某人"
    assert blurb == "第一段\n第二段"


def test_bulk_offsets_point_at_the_markers():
    doc = split_bulk(BULK_SLICE)
    for ch in doc.chapters:
        assert BULK_SLICE.startswith(ch.marker_line, ch.offset)


def test_bulk_chapter_and_page_chapter_are_the_same_shape():
    """Shape A's own integrity check: the bulk split and the chapter page for 第1章
    carry the same paragraphs and the same author-note marking."""
    page = extract_blocks(CHAPTER_HTML)
    page = normalize_body(page, TRANSFORMS)[0]
    bulk = blocks_from_text(split_bulk(BULK_SLICE).chapters[0].body)
    bulk = normalize_body(bulk, TRANSFORMS)[0]
    assert [b.kind for b in bulk.blocks] == [b.kind for b in page.blocks]
    assert [b.text for b in bulk.blocks] == [b.text for b in page.blocks]


def test_index_page_lists_every_chapter_plus_the_synopsis():
    assert INDEX_HTML.count("<li>") == 4, "three chapters and a synopsis entry, in that order"
    assert "内容简介" in INDEX_HTML and "第3章" in INDEX_HTML
