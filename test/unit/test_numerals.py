"""Chapter-number parsing, including the pilot's URL trap and Chinese numerals."""

from __future__ import annotations

import pytest

from app.text.numerals import ChapterTitle, cn_to_int, is_monotonic, parse_chapter_title


@pytest.mark.parametrize(
    ("raw", "number"),
    [
        ("第1章 小甲寻家", 1),
        ("第12章 与猫共寝", 12),
        ("第十二章", 12),
        ("第二十三章 标题", 23),
        ("第一百零八章", 108),
        ("第两百三十一章", 231),
        ("第一千二百三十四章 大结局", 1234),
        ("第〇章 序", 0),
        ("第一章", 1),
        ("第 5 章", 5),
        ("12. 标题", 12),
        ("Chapter 7 — The Cat", 7),
        ("第3节", 3),
    ],
)
def test_chapter_numbers(raw, number):
    assert parse_chapter_title(raw).number == number


@pytest.mark.parametrize(
    ("raw", "kind"),
    [
        ("内容简介", "synopsis"),
        ("番外 若有所忆", "extra"),
        ("尾声", "back"),
        ("前言", "front"),
        ("第2卷 起", "volume"),
        ("第9章", "chapter"),
        ("乱七八糟的东西", "unknown"),
    ],
)
def test_kinds(raw, kind):
    assert parse_chapter_title(raw).kind == kind


def test_title_is_stripped_of_the_marker():
    parsed = parse_chapter_title("第1章 小甲寻家")
    assert parsed == ChapterTitle(1, "chapter", "小甲寻家", "章")


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("二十三", 23),
        ("一百零五", 105),
        ("一千二百三十四", 1234),
        ("一〇八", 108),
        ("十", 10),
        ("二十", 20),
        ("二万", 20000),
    ],
)
def test_cn_to_int(text, value):
    assert cn_to_int(text) == value


def test_cn_to_int_rejects_junk():
    assert cn_to_int("猫") is None
    assert cn_to_int("") is None


def test_url_number_is_not_the_chapter_number():
    """The pilot proof: 第1章 lives at /read/27965/2.html because 1.html is the synopsis,
    so ordering by URL would put the synopsis first and be off by one forever."""
    entries = [(2, "第1章 小甲寻家"), (3, "第2章 小乙等待"), (62, "第61章 阿丙归来")]
    by_url = [n for _, n in ((url, parse_chapter_title(title).number) for url, title in entries)]
    assert by_url == [1, 2, 61]
    assert all(url != number for url, number in zip([2, 3, 62], by_url, strict=True))
    assert is_monotonic(by_url)


def test_ordering_is_by_title_not_url():
    scrambled = [(62, "第61章 阿丙归来"), (2, "第1章 小甲寻家"), (3, "第2章 小乙等待")]
    reading = sorted(scrambled, key=lambda e: parse_chapter_title(e[1]).number)
    assert [u for u, _ in reading] == [2, 3, 62]


def test_extras_have_no_number_and_do_not_break_monotonicity():
    parsed = [parse_chapter_title(t) for t in ("第1章", "番外", "第2章")]
    numbers = [p.number for p in parsed if p.number is not None]
    assert numbers == [1, 2]
    assert parsed[1].kind == "extra"
    assert is_monotonic(numbers)
