"""HTML -> block extraction with stdlib only.

All scraped HTML is untrusted input (DESIGN trust boundary #1): tags are dropped
here and only the extracted text is ever rendered by the UI. The "view raw" screen
is served text/plain by the app for the same reason.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from html.parser import HTMLParser

from app.text.normalize import AUTHOR_NOTE_MARKERS, Step

_BLOCK_KINDS = ("para", "author_note")


@dataclass(frozen=True)
class Block:
    kind: str  # para | author_note
    text: str


@dataclass(frozen=True)
class ExtractedBody:
    blocks: tuple[Block, ...]
    title: str | None = None
    signals: dict = field(default_factory=dict)

    @property
    def paragraphs(self) -> list[str]:
        return [b.text for b in self.blocks]

    @property
    def author_notes(self) -> list[str]:
        return [b.text for b in self.blocks if b.kind == "author_note"]

    @property
    def char_count(self) -> int:
        return sum(len(b.text) for b in self.blocks)

    def markdown(self) -> str:
        """The stored extracted text. Author notes are markdown-quoted, which is both
        what the reader renders distinctly and what the translator contract says to
        preserve paragraph-for-paragraph."""
        out = []
        for b in self.blocks:
            body = "\n".join(f"> {ln}" if ln else ">" for ln in b.text.split("\n"))
            out.append(body if b.kind == "author_note" else b.text)
        return "\n\n".join(out) + "\n"


def parse_markdown(md: str) -> list[Block]:
    """Inverse of ExtractedBody.markdown() (round-trip is under test)."""
    blocks: list[Block] = []
    for chunk in re.split(r"\n\s*\n", md.strip()):
        lines = chunk.split("\n")
        if lines and all(ln.startswith(">") for ln in lines):
            blocks.append(Block("author_note", "\n".join(ln[1:].lstrip() for ln in lines)))
        elif chunk.strip():
            blocks.append(Block("para", chunk.strip()))
    return blocks


class _TargetExtractor(HTMLParser):
    """Captures the inner content of one element (matched by tag + attribute subset).

    Nesting is tracked for the target tag only — enough for the <span id="Content">
    shape this site family uses, and it keeps <p>/<br> as paragraph boundaries.
    """

    def __init__(self, tag: str, attrs: dict[str, str]) -> None:
        super().__init__(convert_charrefs=True)
        self._tag, self._attrs = tag, attrs
        self._depth = 0
        self._skip = 0
        self.found = False
        self.paras: list[str] = []
        self._buf: list[str] = []

    def _match(self, tag: str, attrs: list[tuple[str, str | None]]) -> bool:
        if tag != self._tag:
            return False
        have = {k.lower(): (v or "") for k, v in attrs}
        return all(have.get(k.lower()) == v for k, v in self._attrs.items())

    def handle_starttag(self, tag, attrs):
        if not self.found and self._match(tag, attrs):
            self.found, self._depth = True, 1
            return
        if not self.found:
            return
        if tag == self._tag:
            self._depth += 1
        elif tag == "p" or tag == "br":
            self._flush()
        elif tag in ("script", "style"):
            self._skip = 1

    def handle_endtag(self, tag):
        if not self.found:
            return
        if tag in ("script", "style"):
            self._skip = 0
            return
        if tag == self._tag:
            self._depth -= 1
            if self._depth == 0:
                self._flush()
                self.found = -1  # done; stop capturing, keep parsing harmlessly
            return
        if self._depth > 0 and self._skip == 0 and tag in ("p", "div", "li", "h1", "blockquote"):
            self._flush()

    def handle_data(self, data):
        if self.found is True and self._depth > 0 and not self._skip:
            self._buf.append(data)

    def _flush(self):
        text = re.sub(r"[ \t\u00a0]+", " ", "".join(self._buf)).strip()
        self._buf = []
        if text:
            self.paras.append(text)


def extract_blocks(
    html: str,
    *,
    tag: str = "span",
    attrs: Sequence[tuple[str, str]] = (("id", "Content"),),
    heading_attrs: Sequence[tuple[str, str]] = (("id", "BookName"),),
    author_note_markers: Sequence[str] = AUTHOR_NOTE_MARKERS,
    note_policy: str = "to_end",  # to_end | para | none
) -> ExtractedBody:
    """Pull the chapter body out of a page. title comes from the heading element when
    there is one (the pilot page repeats it as the first <p>, which is a declared
    strip_duplicate_title transform, not something to fix by hand here)."""
    p = _TargetExtractor(tag, dict(attrs))
    p.feed(html)
    paras = p.paras if p.found == -1 else []
    if p.found is False:
        # Selector absent: a site change or a bot wall, never a silent empty chapter.
        raise ExtractError(f"no <{tag} {' '.join(f'{k}={v!r}' for k, v in attrs)}> in page")

    title = _heading(html, heading_attrs) or _heading(html, (("id", "BookName"),))

    blocks: list[Block] = []
    seen_note = False
    for i, text in enumerate(paras):
        if title and i == 0 and text.replace("　", "").strip() == title.replace("　", "").strip():
            continue  # duplicated title <p>
        if note_policy != "none" and any(text.replace("　", "").startswith(m) for m in author_note_markers):
            seen_note = True
        if (
            seen_note
            and note_policy == "to_end"
            or seen_note
            and note_policy == "para"
            and i
            and _is_note_only(text, author_note_markers)
        ):
            blocks.append(Block("author_note", text))
        else:
            blocks.append(Block("para", text))
    return ExtractedBody(tuple(blocks), title)


def _is_note_only(text: str, markers: Sequence[str]) -> bool:
    return any(text.replace("　", "").startswith(m) for m in markers)


def blocks_from_text(
    text: str,
    *,
    author_note_markers: Sequence[str] = AUTHOR_NOTE_MARKERS,
    note_policy: str = "to_end",
) -> ExtractedBody:
    """Same block shape as extract_blocks(), from already-plain text (a bulk TXT chapter).

    Both fetch tiers must produce identical shapes or the bulk/per-chapter cross-check
    compares a quote-marked note against an unmarked one and reports a false anomaly.
    """
    paras = [ln.strip() for ln in text.split("\n") if ln.strip()]
    blocks: list[Block] = []
    seen_note = False
    for text_ in paras:
        if note_policy != "none" and _is_note_only(text_, author_note_markers):
            seen_note = True
        kind = "author_note" if seen_note and note_policy == "to_end" else "para"
        blocks.append(Block(kind, text_))
    return ExtractedBody(tuple(blocks))


class ExtractError(RuntimeError):
    """The page did not contain the expected body element."""


def _heading(html: str, attrs: Sequence[tuple[str, str]]) -> str | None:
    want = dict(attrs)
    for m in re.finditer(r"<(h[1-3])\b([^>]*)>(.*?)</\1>", html, re.S | re.I):
        if want.get("id") and f'id="{want["id"]}"' not in m.group(2):
            continue
        return re.sub(r"<[^>]+>", "", m.group(3)).strip()
    m = re.search(r"<h1\b[^>]*>(.*?)</h1>", html, re.S | re.I)
    return re.sub(r"<[^>]+>", "", m.group(1)).strip() if m else None


def normalize_body(body: ExtractedBody, steps: Sequence[Step]) -> tuple[ExtractedBody, list[dict]]:
    """Apply an adapter's declared transforms to an extracted body.

    Transforms are declared against the extracted text (the stored artifact), and the
    applied list is what goes into chapter_revisions.fetch_metadata_json, so a chapter
    can always be re-derived and a cleaning bug is auditable.
    """
    from app.text.normalize import apply_steps

    norm = apply_steps(body.markdown(), steps)
    return ExtractedBody(tuple(parse_markdown(norm.text)), body.title, body.signals), norm.metadata()


def page_text(html: str) -> str:
    """Tag-stripped text of a whole page (probe/diagnostics only)."""
    stripped = re.sub(r"<(script|style)\b.*?</\1>", "", html, flags=re.S | re.I)
    return re.sub(r"\s*\n\s*", "\n", re.sub(r"<[^>]+>", "\n", stripped)).strip()


def page_signals(html: str) -> dict:
    """Cheap shape fingerprints, kept in revision metadata so an adapter breakage is
    visible as a signal delta instead of a mysterious empty chapter."""
    return {
        "p_count": len(re.findall(r"<p\b", html, re.I)),
        "has_content_span": 'id="Content"' in html,
        "guard_scripts": sorted(set(re.findall(r"/js/([A-Za-z0-9_\-]+)\.js", html))),
        "ua_markers": sorted(set(re.findall(r"JiujiuApp|[A-Z][a-z]{4,}App", html))),
        "charset_meta": bool(re.search(r"charset=", html, re.I)),
    }
