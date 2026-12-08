"""Chapter number / title parsing, including Chinese numerals.

Chapter-number parsing is code, not prompt text (DESIGN: languages/ holds only the
task contract). Ordering chapters by parsed title number instead of URL position is
a load-bearing rule: the pilot site's URL number is exactly chapter number + 1
because /read/<id>/1.html is the synopsis.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

DIGITS = {
    "〇": 0,
    "零": 0,
    "一": 1,
    "壹": 1,
    "二": 2,
    "贰": 2,
    "两": 2,
    "三": 3,
    "叁": 3,
    "四": 4,
    "肆": 4,
    "五": 5,
    "伍": 5,
    "六": 6,
    "陆": 6,
    "七": 7,
    "柒": 7,
    "八": 8,
    "捌": 8,
    "九": 9,
    "玖": 9,
}
UNITS = {"十": 10, "拾": 10, "百": 100, "佰": 100, "千": 1000, "仟": 1000}
GROUPS = {"万": 10**4, "萬": 10**4, "亿": 10**8, "億": 10**8}

_NUM_CHARS = "".join([*DIGITS, *UNITS, *GROUPS])

# 章/节 = chapters. 卷/回/幕 are separate structures: parsed, but not chapter numbers.
_CH_MARK = "章節节张"
_UNIT_MARK = "卷回集幕折部"

RE_NUM = re.compile(rf"第\s*([{_NUM_CHARS}0-9]+)\s*([{_CH_MARK}{_UNIT_MARK}])")
RE_BARE = re.compile(r"^\s*(?:chapter|ch\.?|no\.?)\s*([0-9]+)", re.I)
RE_PREFIX = re.compile(r"^\s*([0-9]{1,4})\s*[\.、:：\-－]")

# Non-chapter entries that show up in a chapter list (synopsis, extras, closing note).
SPECIALS: dict[str, str] = {
    "内容简介": "synopsis",
    "简介": "synopsis",
    "作品简介": "synopsis",
    "前言": "front",
    "序": "front",
    "序言": "front",
    "后记": "back",
    "尾声": "back",
    "终章": "back",
    "番外": "extra",
    "extras": "extra",
    "bonus": "extra",
}


@dataclass(frozen=True)
class ChapterTitle:
    """Parsed title. number is None for extras/synopsis — those never enter the
    monotonic numbering check, they are recorded with a kind instead."""

    number: int | None
    kind: str  # chapter | synopsis | extra | front | back | volume | unknown
    title: str
    marker: str | None = None


def cn_to_int(s: str) -> int | None:
    """第一千二百三十四章 -> 1234, 二十三 -> 23, 一〇八 -> 108, 42 -> 42."""
    s = s.strip().replace(" ", "")
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if all(c in DIGITS for c in s):
        # A run of bare digits is positional (一〇八), not additive.
        return int("".join(str(DIGITS[c]) for c in s))
    if any(c not in DIGITS and c not in UNITS and c not in GROUPS for c in s):
        return None
    total = section = num = 0
    for c in s:
        if c in DIGITS:
            num = DIGITS[c]
        elif c in UNITS:
            section += (num or 1) * UNITS[c]  # 十二 == 12, not 2
            num = 0
        else:
            section = (section + num) * GROUPS[c]
            total += section
            section = num = 0
    return total + section + num


def parse_chapter_title(raw: str) -> ChapterTitle:
    """Parse one chapter-list entry or chapter heading."""
    title = re.sub(r"\s+", " ", raw.replace("\u3000", " ")).strip()
    probe = title.replace(" ", "")

    for key, kind in SPECIALS.items():
        if probe.startswith(key):
            return ChapterTitle(None, kind, title)

    m = RE_NUM.search(title)
    if m:
        number = cn_to_int(m.group(1))
        if number is not None:
            marker = m.group(2)
            kind = "volume" if marker in _UNIT_MARK and marker not in _CH_MARK else "chapter"
            rest = (title[: m.start()] + " " + title[m.end() :]).strip(" \t-－:：、.。_《》")
            return ChapterTitle(number, kind, rest or title, marker)

    for rx in (RE_BARE, RE_PREFIX):
        m = rx.match(title)
        if m:
            number = int(m.group(1))
            rest = title[: m.start()] + " " + title[m.end() :]
            return ChapterTitle(number, "chapter", rest.strip(" \t-－:：、.。_《》") or title)

    return ChapterTitle(None, "unknown", title)


def is_monotonic(numbers: list[int]) -> bool:
    return all(b > a for a, b in zip(numbers, numbers[1:], strict=False))
