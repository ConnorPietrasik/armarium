"""Paragraph-aligned chunking for the translate ask.

A chapter is not one request. Asking for a whole chapter in one answer is the largest
single ask the system makes, and it is the one the models handle worst: measured on this
router with a 128-paragraph chapter, the whole-chapter translator either spent four fix
rounds and 125 000 output tokens and still parked the chapter, or answered with paragraphs
that had drifted out of 1:1 alignment. Output length, not input length, is what makes a
translation unreliable — so the *ask* gets scoped while the *context* stays whole: the
model still sees the entire chapter and the previous chapters, and is told which paragraphs
to translate now.

Boundaries are paragraph breaks only. Cutting mid-paragraph would break the 1:1 rule the
translator contract is built on, and a paragraph longer than the ceiling is shipped as its
own chunk and marked, rather than silently split: `over=True` means "this chunk is bigger
than asked for, because the source has one enormous paragraph".
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

# Words, as a translator would count them. A Chinese character is not a word, but it is
# close to 0.7 English words once rendered, and the fixtures are mixed: narration in
# Chinese, the occasional English word inside quoted speech.
CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
LATIN_WORD = re.compile(r"[A-Za-z0-9']+(?:[-'’][A-Za-z0-9']+)*")
CJK_WORDS = 0.7

# The middle of "1000-2000 words", which is the band a chapter-length ask stays reliable in.
TARGET_WORDS = 1500
# A tail this far below the target joins the previous chunk when there is room: two 300-word
# answers lose more continuity than one slightly longer answer costs. Never the other way
# round — a short answer is harmless, a long one is the thing being avoided.
MIN_TAIL_RATIO = 0.5


def word_count(text: str) -> int:
    """Estimated English words this source will produce, without translating it."""
    cjk = len(CJK.findall(text))
    latin = len(LATIN_WORD.findall(CJK.sub(" ", text)))
    return int(round(cjk * CJK_WORDS + latin))


@dataclass(frozen=True)
class Chunk:
    """The paragraphs to translate now, and where they sit in the chapter."""

    index: int  # 0-based position in the plan
    of: int  # how many chunks the chapter was split into
    first: int  # paragraph index, inclusive
    last: int  # paragraph index, exclusive
    paragraphs: tuple[str, ...]
    over: bool = False  # larger than the ceiling, because it had to be

    @property
    def text(self) -> str:
        return "\n\n".join(self.paragraphs)

    @property
    def words(self) -> int:
        return word_count(self.text)

    @property
    def label(self) -> str:
        return f"{self.index + 1}/{self.of}"


def split(
    paragraphs: list[str], *, target_words: int = TARGET_WORDS, max_words: int | None = None
) -> list[Chunk]:
    """Group paragraphs into chunks of roughly `target_words`, closing a chunk as soon as it
    reaches the target so no answer is much longer than asked. `target_words=0` (the setting
    set to 0) means "one chunk, the whole chapter", which is the old behaviour and still the
    right answer for a short chapter."""
    if target_words <= 0 or not paragraphs:
        return _number(paragraphs, over=False) if paragraphs else []
    ceiling = max_words if max_words is not None else int(target_words * 1.5)

    groups: list[list[str]] = []
    cur: list[str] = []
    words = 0
    for para in paragraphs:
        w = word_count(para)
        if cur and words + w > ceiling:
            groups.append(cur)
            cur, words = [], 0
        cur.append(para)
        words += w
        if words >= target_words:
            groups.append(cur)
            cur, words = [], 0
    if cur:
        groups.append(cur)

    # A runt tail joins its neighbour — but only when the neighbour has room, because a
    # short answer is harmless and a long one is the whole reason this module exists. A
    # chapter whose second-to-last chunk is already at the ceiling keeps its runt alone.
    if len(groups) > 1:
        tail_text = "\n\n".join(groups[-1])
        merged = word_count("\n\n".join(groups[-2] + groups[-1]))
        if word_count(tail_text) < target_words * MIN_TAIL_RATIO and merged <= ceiling:
            groups[-2] = groups[-2] + groups[-1]
            groups.pop()

    out: list[Chunk] = []
    pos = 0
    for group in groups:
        gwords = word_count("\n\n".join(group))
        out.append(
            Chunk(
                index=0,
                of=len(groups),
                first=pos,
                last=pos + len(group),
                paragraphs=tuple(group),
                over=gwords > ceiling,
            )
        )
        pos += len(group)
    return [replace(c, index=i, of=len(out)) for i, c in enumerate(out)]


def plan(text: str, *, target_words: int = TARGET_WORDS, max_words: int | None = None) -> list[Chunk]:
    """Chunk a chapter's extracted text. Split on the blank-line separator and rejoined the
    same way, so `"".join` of the pieces is the chapter: empty paragraphs are kept rather
    than dropped, because dropping one shifts every annotation offset downstream."""
    return split(text.split("\n\n"), target_words=target_words, max_words=max_words)


def _number(paragraphs: list[str], *, over: bool) -> list[Chunk]:
    return [Chunk(index=0, of=1, first=0, last=len(paragraphs), paragraphs=tuple(paragraphs), over=over)]
