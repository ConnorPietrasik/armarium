"""Chunking the translate ask to a size the model can actually hold to.

The tests here are mostly about the two promises the pipeline depends on: nothing is ever
cut mid-paragraph, and the pieces rejoin into the chapter they came from. Both are checked on
extracted pages rather than only on synthetic text, because what a web novel actually has is
one-line dialogue next to a two-hundred-character block - and the generated shape-A site is built to
have that distribution on purpose.
"""

from __future__ import annotations

import pytest

from app.pipeline import prompts
from app.text import chunks
from test.mocks.synthetic_site import pilot_like


@pytest.fixture
def chapter_text() -> str:
    """A generated chapter, extracted the way a live fetch extracts it — the same two calls the
    pipeline makes, so the paragraph lengths here are the ones a web novel page really has."""
    from app.text.html_extract import extract_blocks
    from test.mocks.synthetic_site import pilot_like

    site = pilot_like(book_id="27965", chapters=3)
    html = site.text(site.sample)
    return extract_blocks(html, tag="span", attrs=(("id", "Content"),)).markdown()


CJK_PARA = "他很累。" * 60  # 240 chars ≈ 168 English words
LONG_PARA = "她想留下来，可是门外的雨还没有停。" * 90  # one paragraph, far past the ceiling


def test_word_count_reads_chinese_and_english_without_translating_them():
    # "He was tired, but he still smiled a little." — seven words, and the estimator has
    # never seen this sentence
    assert chunks.word_count("他很累，但还是笑了一下。") == pytest.approx(7, abs=1)
    assert chunks.word_count("The cat sat on the mat, and then it sat again.") == 11
    assert chunks.word_count("他说 hello world 两次") == pytest.approx(2 + 2, abs=1)
    # an em dash is not a hyphen: it separates, so this is seven words, not four
    assert chunks.word_count("don't break—this up, it's one word") == 7
    assert chunks.word_count("break-this up, it's hyphenated") == 4


def test_a_chapter_shorter_than_the_ask_stays_one_request(chapter_text):
    plan = chunks.plan(chapter_text, target_words=10_000)
    assert [c.label for c in plan] == ["1/1"]
    assert plan[0].last - plan[0].first == len(chapter_text.split("\n\n"))


def test_zero_means_one_call_for_the_whole_chapter(chapter_text):
    plan = chunks.plan(chapter_text, target_words=0)
    assert len(plan) == 1 and plan[0].text == chapter_text


def test_pieces_rejoin_into_the_chapter_and_cover_every_paragraph(chapter_text):
    paragraphs = chapter_text.split("\n\n")
    for target in (400, 900, 1500, 2000):
        plan = chunks.plan(chapter_text, target_words=target)
        assert "\n\n".join(c.text for c in plan) == chapter_text, target
        assert [c.first for c in plan][1:] == [c.last for c in plan][:-1], "contiguous, no gaps"
        assert plan[0].first == 0 and plan[-1].last == len(paragraphs), target
        assert all(c.of == len(plan) and c.index == i for i, c in enumerate(plan))


def test_boundaries_are_paragraph_breaks_never_mid_paragraph(chapter_text):
    paragraphs = chapter_text.split("\n\n")
    for chunk in chunks.plan(chapter_text, target_words=700):
        assert list(chunk.paragraphs) == paragraphs[chunk.first : chunk.last]
        for para in chunk.paragraphs:
            assert para in chapter_text, "a paragraph arrived edited"


@pytest.fixture
def big_chapter_text() -> str:
    """A chapter long enough to need two asks.

    The shared fixture's page is deliberately small (every integration test scrapes it); chunking wants
    a chapter that actually overruns one ask, so it generates its own rather than inflating the fixture.
    """
    from app.text.html_extract import extract_blocks

    site = pilot_like(book_id="27965", chapters=3, paras_per_chapter=90)
    return extract_blocks(site.text(site.sample), tag="span", attrs=(("id", "Content"),)).markdown()


def test_a_long_chapter_splits_into_asks_of_the_size_asked_for(big_chapter_text):
    plan = chunks.plan(big_chapter_text, target_words=1500)
    assert len(plan) == 5, [c.words for c in plan]  # the seed fixes the chapter, so the split is fixed
    # the guarantee is a ceiling and a floor, not a band: nothing bigger than 1.5x the ask,
    # nothing smaller than half of one. The ask itself is the middle of "1000-2000 words".
    assert all(c.words <= 1500 * 1.5 for c in plan), [c.words for c in plan]
    assert all(c.words >= 1500 * chunks.MIN_TAIL_RATIO for c in plan), [c.words for c in plan]
    assert not any(c.over for c in plan)


def test_a_paragraph_bigger_than_the_ceiling_is_never_cut(chapter_text):
    text = "\n\n".join([CJK_PARA, LONG_PARA, CJK_PARA])
    plan = chunks.plan(text, target_words=300)
    assert any(c.text == LONG_PARA for c in plan), "the giant paragraph travelled whole and alone"
    assert any(c.over for c in plan), "and it said so"
    assert "\n\n".join(c.text for c in plan) == text


def test_a_runt_tail_joins_its_neighbour_when_there_is_room():
    text = "\n\n".join([CJK_PARA] * 3 + ["很短的一段。"])
    plan = chunks.plan(text, target_words=300)
    assert len(plan) == 1 and len(plan[0].paragraphs) == 4, [c.words for c in plan]
    assert not plan[0].over, "there was room, so the merge stayed inside the ceiling"


def test_a_runt_travels_alone_rather_than_pushing_its_neighbour_over_the_ceiling():
    """Merging exists to save continuity, not to create a too-long ask: the short tail is
    harmless on its own, and making it someone else's problem is what this module is for."""
    text = "\n\n".join([CJK_PARA] * 2 + ["很短的一段。"])
    plan = chunks.plan(text, target_words=100, max_words=128)
    assert [c.words for c in plan] == pytest.approx([126, 126, 4], abs=1)
    assert plan[-1].text == "很短的一段。"
    assert not any(c.over for c in plan), "no ask went over the ceiling to accommodate the tail"


def test_the_markers_are_their_own_lines_and_change_no_paragraph(chapter_text):
    paragraphs = chapter_text.split("\n\n")
    marked = prompts.mark(paragraphs, 3, 6)
    lines = marked.split("\n\n")
    assert lines[3] == prompts.SEGMENT_BEGIN and prompts.SEGMENT_END in lines
    assert [ln for ln in lines if ln not in (prompts.SEGMENT_BEGIN, prompts.SEGMENT_END)] == paragraphs
    assert marked.count(prompts.SEGMENT_BEGIN) == 1


def test_marking_uses_positions_not_text_so_a_repeated_paragraph_is_fenced_once():
    paragraphs = ["好。", "好。", "好。", "别的。"]
    marked = prompts.mark(paragraphs, 1, 2)
    assert marked == f"好。\n\n{prompts.SEGMENT_BEGIN}\n\n好。\n\n{prompts.SEGMENT_END}\n\n好。\n\n别的。"
