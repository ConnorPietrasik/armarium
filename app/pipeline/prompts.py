"""Prompt assembly.

languages/<lang>/ holds only the task contract (DESIGN: no language pedagogy — any
decent CN->EN model knows the language better than this repo can describe it). Chapter
number parsing and the CN pronoun-evidence analyzer are code, in app/text/ and
app/pipeline/pronouns.py.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

LANGUAGES = Path(__file__).resolve().parents[2] / "languages"

# "previous few chapters + their translations", for continuity and for catching a site
# that skipped/reordered/swapped chapters. Given in full by default: the router serves a
# 250k window, and clipping the neighbours is a capability cut, not a cost saving.
# Setting the `context_chars` pipeline setting brings the elision back.
PREV_CHAPTERS = 2
NEIGHBOUR_CHARS: int | None = None  # None = no elision

# A long chapter is translated in segments: the whole chapter goes in as context, and the
# markers say which paragraphs to render now. Their own lines, so nothing in a chapter can
# look like one by accident, and so the mock router can prove it was asked for a span
# (test/mocks/llm_server.py translates only what sits between them).
SEGMENT_BEGIN = "<<<TRANSLATE-BEGIN>>>"
SEGMENT_END = "<<<TRANSLATE-END>>>"


def mark(paragraphs, first: int, last: int) -> str:
    """The chapter with `paragraphs[first:last]` delimited. Built from indices rather than
    by replacing the segment text, because a web novel repeats short paragraphs for effect
    and `str.replace` would fence the wrong one."""
    marked = list(paragraphs)
    marked.insert(last, SEGMENT_END)
    marked.insert(first, SEGMENT_BEGIN)
    return "\n\n".join(marked)


def available() -> list[str]:
    return sorted(p.name for p in LANGUAGES.iterdir() if p.is_dir()) if LANGUAGES.exists() else []


def load_prompt(lang: str, role: str) -> str:
    p = LANGUAGES / lang / f"{role}.md"
    if not p.exists():
        raise FileNotFoundError(f"missing language contract: {p}")
    return p.read_text(encoding="utf-8")


def prompt_version(lang: str) -> str:
    """Content hash of the language's contract files — stored on every translation."""
    d = LANGUAGES / lang
    if not d.exists():
        return f"{lang}/missing"
    h = hashlib.sha256()
    for f in sorted(d.glob("*.md")):
        h.update(f.name.encode())
        h.update(f.read_bytes())
    return f"{lang}/{h.hexdigest()[:8]}"


def window(text: str, limit: int | None = NEIGHBOUR_CHARS) -> str:
    """Head + tail with an elision marker when a limit is set; in full when it is not
    (the default). When a limit is set the marker's own length is counted, or a 1600-char
    window quietly becomes 1635."""
    if limit is None or len(text) <= limit:
        return text
    half = max(1, limit // 2 - 24)
    while True:
        marker = f"\n[…{len(text) - 2 * half} chars elided for context…]\n"
        out = text[:half] + marker + text[-half:]
        if len(out) <= limit or half <= 1:
            return out[:limit]
        half -= 8


def glossary_block(rows: list[Any]) -> str:
    out = []
    for r in rows:
        aliases = json.loads(r["aliases_json"]) if r["aliases_json"] else []
        out.append(
            {
                "term": r["term"],
                "target": r["target"],
                "aliases": aliases,
                "gender": r["gender"],
                "role": r["role"],
                "notes": r["notes"],
                "locked": bool(r["locked"]),
            }
        )
    return json.dumps(out, ensure_ascii=False, indent=1) if out else "[]"


@dataclass
class Context:
    """Everything a translate/review/fix call sees besides its system contract."""

    source_text: str
    novel_title: str | None = None
    chapter_number: int | None = None
    chapter_title: str | None = None
    glossary: str = "[]"
    synopses: list[str] | None = None
    previous: list[tuple[str, str]] | None = None  # (source, translation) pairs
    pronoun_evidence: list[dict] | None = None
    translation: str | None = None
    findings: list[dict] | None = None
    annotations: list[dict] | None = None
    neighbour_chars: int | None = NEIGHBOUR_CHARS  # None = previous chapters in full
    # Set together when the chapter is being translated in segments: the span to render now,
    # the whole chapter with that span delimited, which segment this is, and the English
    # already produced earlier in the chapter. `segment=None` is the whole-chapter ask, and
    # it renders exactly as it always did.
    segment: str | None = None
    marked_source: str | None = None
    segment_label: str = ""
    translated: str | None = None

    def header(self) -> str:
        return json.dumps(
            {
                "novel": self.novel_title,
                "chapter": self.chapter_number,
                "chapter_title": self.chapter_title,
            },
            ensure_ascii=False,
        )

    def shared(self) -> str:
        parts = [f"### position\n{self.header()}"]
        if self.glossary and self.glossary != "[]":
            parts.append(f"### glossary (authoritative; locked entries are user decisions)\n{self.glossary}")
        if self.synopses:
            parts.append("### rolling synopsis so far\n" + "\n".join(self.synopses))
        for i, (src, tgt) in enumerate(self.previous or [], start=1):
            parts.append(f"### previous chapter {i} — source\n{window(src, self.neighbour_chars)}")
            parts.append(f"### previous chapter {i} — translation\n{window(tgt, self.neighbour_chars)}")
        if self.pronoun_evidence:
            parts.append(
                "### pronoun evidence (never resolve a conflict yourself)\n"
                + json.dumps(self.pronoun_evidence, ensure_ascii=False, indent=1)
            )
        return "\n\n".join(parts)

    def user_source(self) -> str:
        if self.segment is None:
            return f"{self.shared()}\n\n### source chapter (translate this)\n{self.source_text}"
        done = (
            f"### already translated in this chapter — continue from it, do not repeat or revise it\n"
            f"{self.translated}\n\n"
            if self.translated
            else ""
        )
        return (
            f"{self.shared()}\n\n"
            f"### source chapter — the whole chapter, for context; only the marked span is yours\n"
            f"{self.marked_source}\n\n{done}"
            f"Translate the paragraphs between {SEGMENT_BEGIN} and {SEGMENT_END} and nothing "
            f"else (segment {self.segment_label} of this chapter). Paragraph structure is 1:1 "
            f"with those paragraphs. Do not render the earlier paragraphs again, and never "
            f"emit a marker line."
        )

    def user_review(self) -> str:
        anns = json.dumps(self.annotations or [], ensure_ascii=False)
        return (
            f"{self.shared()}\n\n### source chapter\n{self.source_text}\n\n"
            f"### translation (review this)\n{self.translation}\n\n### annotations already emitted\n{anns}"
        )

    def user_fix(self) -> str:
        findings = json.dumps(self.findings or [], ensure_ascii=False, indent=1)
        return (
            f"{self.shared()}\n\n### source chapter\n{self.source_text}\n\n"
            f"### current translation\n{self.translation}\n\n### reviewer findings (fix exactly these)\n{findings}"
        )

    def user_synopsis(self) -> str:
        return f"### source chapter\n{self.source_text}\n\n### translation\n{self.translation}"


def messages(role: str, lang: str, ctx: Context) -> list[dict]:
    """One system turn (the language contract) + one user turn (the data)."""
    user = {
        "translator": Context.user_source,
        "reviewer": Context.user_review,
        "fixer": Context.user_fix,
        "synopsis": Context.user_synopsis,
    }[role]
    return [{"role": "system", "content": load_prompt(lang, role)}, {"role": "user", "content": user(ctx)}]
