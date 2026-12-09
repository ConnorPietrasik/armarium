"""Declared normalisation transforms.

The raw bytes are immutable; the extracted text is derived by an explicit, ordered
list of named transforms that an adapter declares, and every applied step (with its
size delta) goes into the chapter revision's metadata. That is what makes an old
chapter re-derivable and a cleaning bug auditable instead of folklore.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field

# --- tunable data (site junk, not language rules) ---------------------------------

# Site branding / advertising injected into body text by this family of sites.
DEFAULT_WATERMARKS: tuple[str, ...] = (
    r"笔趣阁",
    r"天才一秒记住[^\n]{0,30}",
    r"笔趣阁[^\n]{0,20}",
    r"[Ww]{3}\.[A-Za-z0-9\-]+\.[A-Za-z]{2,6}",
    r"https?://[^\s，。]+",
    r"[A-Za-z0-9\-]+\.(?:com|net|cn|org|cc|info)(?:\.cn)?",
    r"请?[^\n]{0,12}(?:收藏|记住)[^\n]{0,16}(?:网址|地址)",
    r"最新章节[^\n]{0,12}",
    r"加入书签",
    r"本章内容系网络转载[^\n]*",
)

# Markers that mean "the site did not give us the text" (paywall / glue).
TRUNCATION_MARKERS: tuple[str, ...] = (
    "章节错误",
    "章节报错",
    "本章未完",
    "未完待续请",
    "内容审核中",
    "内容安全检查中",
    "此章未更新",
    "继续阅读",
    "本章已压缩",
)

AUTHOR_NOTE_MARKERS: tuple[str, ...] = ("作者有话要说", "作者有话说", "作者说", "本文作者")

_ZERO_WIDTH = re.compile(r"[\u200b-\u200f\ufeff\u2060]")
_IDEOGRAPHIC_INDENT = re.compile(r"^[　\s\t]+")
_BLANK_RUN = re.compile(r"\n{3,}")


@dataclass(frozen=True)
class Step:
    name: str
    fn: Callable[[str], str]
    params: dict = field(default_factory=dict)


REGISTRY: dict[str, Callable[..., Callable[[str], str]]] = {}


def transform(name: str):
    def deco(factory):
        REGISTRY[name] = factory
        return factory

    return deco


def step(name: str, **params) -> Step:
    if name not in REGISTRY:
        raise KeyError(f"unknown transform {name!r} (registered: {', '.join(sorted(REGISTRY))})")
    return Step(name=name, fn=REGISTRY[name](**params), params=params)


@transform("crlf_to_lf")
def _crlf():
    return lambda t: t.replace("\r\n", "\n").replace("\r", "\n")


@transform("strip_ideographic_indent")
def _indent():
    # CN prose is indented with U+3000 IDEOGRAPHIC SPACE runs; the reader does its own indent.
    return lambda t: "\n".join(_IDEOGRAPHIC_INDENT.sub("", ln) for ln in t.split("\n"))


@transform("strip_zero_width")
def _zwsp():
    return lambda t: _ZERO_WIDTH.sub("", t)


@transform("strip_duplicate_title")
def _dup_title(title: str = ""):
    def run(t: str) -> str:
        if not title:
            return t
        head, sep, rest = t.partition("\n")
        if head.strip().replace("　", "") == title.strip().replace("　", ""):
            return rest.lstrip("\n")
        return t

    return run


@transform("strip_watermarks")
def _watermarks(patterns: Sequence[str] | None = None, whole_line_only: bool = True):
    pats = [re.compile(p) for p in (patterns or DEFAULT_WATERMARKS)]

    def run(t: str) -> str:
        out = []
        for ln in t.split("\n"):
            hits = [p for p in pats if p.search(ln)]
            if not hits:
                out.append(ln)
            elif whole_line_only:
                continue  # junk lines are dropped whole; partial hits are left for anomaly
            else:
                for p in pats:
                    ln = p.sub("", ln)
                if ln.strip():
                    out.append(ln)
        return "\n".join(out)

    return run


@transform("collapse_blank_lines")
def _blanks():
    return lambda t: _BLANK_RUN.sub("\n\n", t).strip("\n") + "\n"


@transform("t2s")
def _t2s():
    """Traditional -> Simplified. Optional dependency: a raw chapter keeps its script,
    the extracted text is normalised, and the step is recorded in revision metadata."""
    try:
        from opencc import OpenCC
    except ImportError as e:  # pragma: no cover - optional extra
        raise RuntimeError("transform 't2s' needs the zh-normalize extra (OpenCC)") from e
    cc = OpenCC("t2s")
    return cc.convert


@dataclass(frozen=True)
class Applied:
    name: str
    params: dict
    chars_before: int
    chars_after: int

    @property
    def changed(self) -> bool:
        return self.chars_before != self.chars_after


@dataclass(frozen=True)
class Normalized:
    text: str
    applied: tuple[Applied, ...]

    def metadata(self) -> list[dict]:
        """Shape stored in chapter_revisions.fetch_metadata_json['transforms']."""
        return [
            {
                "name": a.name,
                "params": a.params,
                "chars_before": a.chars_before,
                "chars_after": a.chars_after,
            }
            for a in self.applied
        ]


def apply_steps(text: str, steps: Iterable[Step]) -> Normalized:
    applied: list[Applied] = []
    for s in steps:
        before = len(text)
        text = s.fn(text)
        applied.append(Applied(s.name, s.params, before, len(text)))
    return Normalized(text=text, applied=tuple(applied))


def count_markers(text: str, markers: Sequence[str] = TRUNCATION_MARKERS) -> dict[str, int]:
    return {m: text.count(m) for m in markers if m in text}


def watermark_hits(text: str, patterns: Sequence[str] | None = None) -> list[str]:
    pats = patterns or DEFAULT_WATERMARKS
    hits: list[str] = []
    for p in pats:
        hits += [m.group(0)[:80] for m in re.finditer(p, text)]
    return hits


#: A Chinese character is not a word, but once rendered it is about 0.7 English words, and the
#: fixtures are mixed: narration in Chinese, the occasional English word inside quoted speech.
CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
LATIN_WORD = re.compile(r"[A-Za-z0-9']+(?:[-'’][A-Za-z0-9']+)*")
CJK_WORDS = 0.7


def word_count(text: str) -> int:
    """How many English words this source will make, without translating it.

    The only honest use of this number is a budget for *prose an agent is asked to write* — a cast
    entry stays a card instead of becoming a log of agreement (`app/library/entries.py`). It is not a
    throttle: nothing in the translation path measures a chapter against a limit and then cuts it.
    """
    cjk = len(CJK.findall(text))
    latin = len(LATIN_WORD.findall(CJK.sub(" ", text)))
    return int(round(cjk * CJK_WORDS + latin))
