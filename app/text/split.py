"""Whole-novel TXT splitting.

The bulk tier exists because one file request replaces ~60 chapter requests
(politeness). It is also a different document than the web page: it carries a header
block (title / author / blurb / tags) and author post-series notes. Splitting keeps
those as records instead of discarding them as garbage, and every chapter it yields
carries the declared transforms so the bulk/per-chapter cross-check is comparing the
same shape.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.text.html_extract import blocks_from_text
from app.text.numerals import ChapterTitle, parse_chapter_title

# A chapter heading is a whole line: "第1章 痴猫说梦" (nothing else on the line).
HEADING = re.compile(r"^\s*(第\s*[0-9〇零一二三四五六七八九十百千万亿萬]+\s*[章节节].{0,60})$")

_META_KEYS = ("内容标签", "主角", "配角", "其它", "其他", "阅读指南", "一句话简介", "立意")


@dataclass(frozen=True)
class SplitChapter:
    number: int | None
    title: str
    kind: str
    body: str  # paragraphs, LF, still carrying U+3000 indent (transforms are declared later)
    marker_line: str
    offset: int  # char offset of the heading in the decoded file

    def parsed(self) -> ChapterTitle:
        return ChapterTitle(self.number, self.kind, self.title, self.marker_line)


@dataclass(frozen=True)
class BulkDoc:
    header: str
    fields: dict[str, str]
    blurb: str
    chapters: list[SplitChapter] = field(default_factory=list)
    unparsed_headings: list[str] = field(default_factory=list)

    @property
    def numbers(self) -> list[int]:
        return [c.number for c in self.chapters if c.number is not None]


def count_headings(text: str) -> int:
    return sum(1 for ln in text.split("\n") if HEADING.match(ln))


def parse_header(header: str) -> tuple[dict[str, str], str]:
    """Field records + blurb out of the pre-first-chapter block."""
    fields: dict[str, str] = {}
    lines = [ln.strip() for ln in header.split("\n")]
    for ln in lines:
        m = re.match(r"^([^{：\s]{1,8})：(.*)$", ln)
        if m and len(m.group(1)) <= 8:
            fields.setdefault(m.group(1), m.group(2).strip())

    blurb = ""
    if "文案" in fields or any(ln == "文案" for ln in lines):
        try:
            start = next(i for i, ln in enumerate(lines) if ln in ("文案",) or ln.startswith("文案："))
        except StopIteration:
            start = 0
        body: list[str] = []
        for ln in lines[start + 1 :]:
            if any(ln.startswith(k) for k in _META_KEYS):
                break
            body.append(ln)
        blurb = "\n".join(body).strip()
    elif fields.get("简介"):
        blurb = fields["简介"]
    return fields, blurb


def split_bulk(text: str) -> BulkDoc:
    """Split a whole-novel TXT into chapters. Chapters run to the next heading, so an
    author's post-series note after the last chapter stays inside the last chapter
    (marked as an author note by the caller's declared transforms)."""
    lines = text.split("\n")
    cuts: list[tuple[int, str]] = []
    pos = 0  # index into lines
    for pos, ln in enumerate(lines):
        if HEADING.match(ln):
            cuts.append((pos, ln.strip()))

    if not cuts:
        return BulkDoc(header=text, fields={}, blurb="", chapters=[], unparsed_headings=[])

    header = "\n".join(lines[: cuts[0][0]]).strip("\n")
    fields, blurb = parse_header(header)

    chapters: list[SplitChapter] = []
    unparsed: list[str] = []
    char_off: list[int] = []  # char offset of each line's start
    acc = 0
    for ln in lines:
        char_off.append(acc)
        acc += len(ln) + 1
    for i, (line_i, marker) in enumerate(cuts):
        end_i = cuts[i + 1][0] if i + 1 < len(cuts) else len(lines)
        body = "\n".join(lines[line_i + 1 : end_i]).strip("\n")
        parsed = parse_chapter_title(marker)
        if parsed.number is None:
            unparsed.append(marker)
            continue
        chapters.append(
            SplitChapter(
                number=parsed.number,
                title=parsed.title,
                kind=parsed.kind,
                body=body,
                marker_line=marker,
                offset=char_off[line_i],
            )
        )
    return BulkDoc(header=header, fields=fields, blurb=blurb, chapters=chapters, unparsed_headings=unparsed)


def chapter_markdown(sc: SplitChapter) -> str:
    """Extracted-text shape for a bulk chapter — identical to a chapter page's."""
    return blocks_from_text(sc.body).markdown()
