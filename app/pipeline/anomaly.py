"""Anomaly detection: the site lied, or the site changed."""

from __future__ import annotations

import statistics
from collections.abc import Sequence
from dataclasses import dataclass

from app.db import DB
from app.text.normalize import TRUNCATION_MARKERS, count_markers, watermark_hits
from app.text.numerals import parse_chapter_title

WORD_FLOOR_RATIO = 0.35
WORD_CEIL_RATIO = 3.0
MIN_WORDS = 60
NAME_COVERAGE_FLOOR = 0.15
WATERMARK_SPIKE_RATIO = 3.0

PARK = "park"
FLAG = "flag"

PARK_PREFIX = "anomaly: "
FLAG_PREFIX = "flagged: "


@dataclass(frozen=True)
class Anomaly:
    kind: str
    detail: str
    severity: str = PARK

    def as_dict(self) -> dict:
        return {"kind": self.kind, "detail": self.detail, "severity": self.severity}


def check_word_count(word_count: int, history: Sequence[int]) -> list[Anomaly]:
    """`word_count` is `app.text.normalize.word_count`, an estimate of English words, not a character count."""
    if word_count < MIN_WORDS:
        return [Anomaly("empty_chapter", f"only {word_count} words of text extracted")]
    if len(history) < 5:
        return []
    med = statistics.median(history[-10:])
    if med <= 0:
        return []
    if word_count < med * WORD_FLOOR_RATIO:
        return [
            Anomaly(
                "short_chapter",
                f"{word_count} words vs median {int(med)} (< {WORD_FLOOR_RATIO:.0%}) — paywall truncation?",
            )
        ]
    if word_count > med * WORD_CEIL_RATIO:
        return [
            Anomaly(
                "oversized_chapter",
                f"{word_count} words vs median {int(med)} (> {WORD_CEIL_RATIO}x) — several chapters merged?",
            )
        ]
    return []


def check_markers(text: str) -> list[Anomaly]:
    found = count_markers(text, TRUNCATION_MARKERS)
    return [Anomaly("truncation_marker", f"missing-text markers: {found}") for found in found]


def check_duplicates(content_hash: str, own_id: int, others: list[tuple[int, str]]) -> list[Anomaly]:
    hits = [oid for oid, h in others if h == content_hash and oid != own_id]
    return [Anomaly("duplicate_content", f"content hash already seen in chapter(s) {hits}")] if hits else []


def check_order(pairs: Sequence[tuple[int | None, str]]) -> list[Anomaly]:
    """Titles parsed from the site's own list, in the site's own order."""
    out: list[Anomaly] = []
    nums = [n for n, _ in pairs if n is not None]
    for a, b in zip(nums, nums[1:], strict=False):
        if b <= a:
            out.append(Anomaly("out_of_order", f"chapter numbers go {a} -> {b} in list order"))
    gaps = [n for n in range(min(nums), max(nums) + 1) if n not in set(nums)] if nums else []
    if gaps:
        out.append(Anomaly("missing_numbers", f"numbers absent from the list: {gaps[:20]}"))
    for n, title in pairs:
        if n is None and title.strip() and parse_chapter_title(title).number is not None:
            out.append(Anomaly("unparsed_heading", f"heading parsed as a number but stored empty: {title!r}"))
    return [Anomaly(a.kind, a.detail, FLAG) for a in out]


def check_identity(expected: dict, got: dict) -> list[Anomaly]:
    """The site's own claim about *which book this is*, against what the row already says."""
    out: list[Anomaly] = []
    e_t, g_t = (expected.get("title") or "").strip(), (got.get("title") or "").strip()
    if e_t and g_t and e_t != g_t and e_t not in g_t and g_t not in e_t:
        out.append(Anomaly("title_changed", f"title changed: {e_t!r} -> {g_t!r}", FLAG))
    e_a, g_a = (expected.get("author") or "").strip(), (got.get("author") or "").strip()
    if e_a and g_a and e_a != g_a:
        out.append(Anomaly("author_changed", f"author changed: {e_a!r} -> {g_a!r}", FLAG))
    return out


def check_name_coverage(text: str, terms: Sequence[str]) -> list[Anomaly]:
    names = [t for t in terms if t]
    if len(names) < 6:
        return []
    present = sum(1 for t in names if t in text)
    ratio = present / len(names)
    if ratio < NAME_COVERAGE_FLOOR:
        return [
            Anomaly(
                "name_set_diverged",
                f"only {present}/{len(names)} known names appear ({ratio:.0%}) — different novel or wrong chapter?",
            )
        ]
    return []


def check_watermarks(text: str, baseline: float) -> list[Anomaly]:
    hits = len(watermark_hits(text))
    if baseline and hits > max(4, baseline * WATERMARK_SPIKE_RATIO):
        return [Anomaly("watermark_spike", f"{hits} site-junk hits vs baseline {baseline:.1f} — cleaning rules stale")]
    return []


def check_chapter(
    text: str,
    *,
    word_count: int,
    content_hash: str,
    chapter_id: int,
    history: Sequence[int] = (),
    others: list[tuple[int, str]] | None = None,
    known_names: Sequence[str] = (),
    watermark_baseline: float = 0.0,
) -> list[Anomaly]:
    return [
        *check_word_count(word_count, history),
        *check_markers(text),
        *check_duplicates(content_hash, chapter_id, others or []),
        *check_name_coverage(text, known_names),
        *check_watermarks(text, watermark_baseline),
    ]


def classify(error: str | None) -> str | None:
    """What a stored `novels.error` is: `park`, `flag`, `failure`, or None for nothing at all."""
    text = (error or "").strip()
    if not text:
        return None
    if text.startswith(PARK_PREFIX):
        return "park"
    if text.startswith(FLAG_PREFIX):
        return "flag"
    return "failure"


def clear(db: DB, novel_id: int) -> bool:
    """Forget an anomaly note a later visit has moved past; report whether anything was forgotten."""
    row = db.conn.execute("select error from novels where id = ?", (novel_id,)).fetchone()
    if row is None or classify(row["error"]) not in ("park", "flag"):
        return False
    db.write("update novels set error = null where id = ?", (novel_id,))
    return True


def park(db: DB, chapter_id: int, novel_id: int, anomalies: Sequence[Anomaly], *, state: str = "rejected") -> None:
    from app import repo

    detail = "; ".join(f"{a.kind}: {a.detail}" for a in anomalies) or "unspecified anomaly"
    repo.set_chapter_state(db, chapter_id, state, detail)
    db.event("anomaly", detail, novel_id=novel_id, chapter_id=chapter_id)
    row = db.conn.execute("select state from novels where id = ?", (novel_id,)).fetchone()
    if row and row["state"] not in ("blocked",):
        db.conn.execute("update novels set error = ? where id = ?", (f"{PARK_PREFIX}{detail[:400]}", novel_id))


def flag_novel(db: DB, novel_id: int, anomalies: Sequence[Anomaly]) -> None:
    detail = "; ".join(f"{a.kind}: {a.detail}" for a in anomalies) or "unspecified signal"
    for a in anomalies:
        db.event("anomaly", f"{a.kind}: {a.detail}", novel_id=novel_id)
    row = db.conn.execute("select state from novels where id = ?", (novel_id,)).fetchone()
    if row is None or row["state"] == "blocked":
        return
    db.conn.execute("update novels set error = ? where id = ?", (f"{FLAG_PREFIX}{detail[:400]}", novel_id))
