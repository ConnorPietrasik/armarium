"""Anomaly detection: the site lied, or the site changed.

Sites skip chapters, publish out of order, truncate at a paywall, change the title, or
serve a completely different novel. Every check here parks a chapter (`rejected`) and
flags the novel — nothing is silently averaged away, and the raw is kept so the decision
is re-auditable.

Thresholds are tunable data, not ceilings: they decide what gets *surfaced*, never what
is allowed.
"""

from __future__ import annotations

import statistics
from collections.abc import Sequence
from dataclasses import dataclass

from app.db import DB
from app.text.normalize import TRUNCATION_MARKERS, count_markers, watermark_hits
from app.text.numerals import parse_chapter_title

# Tunables.
WORD_FLOOR_RATIO = 0.35  # paywalling truncates: a chapter far under the running median
WORD_CEIL_RATIO = 3.0
MIN_WORDS = 60
NAME_COVERAGE_FLOOR = 0.15  # share of known character names that should show up
WATERMARK_SPIKE_RATIO = 3.0

PARK = "park"  # park this chapter (state -> rejected), flag the novel
FLAG = "flag"  # novel-level signal only

#: The two sentences this module writes into `novels.error`, and the only two it is allowed to
#: forget. They are data, not cosmetics: `novels.error` is one column shared by three systems - the
#: adapter pipeline, the blocked-site path and this module - and a clean scrape visit can only tell
#: "the site flagged something two hundred chapters ago" apart from "the adapter pipeline failed this
#: novel an hour ago" by who wrote it. Clearing the wrong one hides a failure nobody else recorded.
#: `classify` is the one reader of these prefixes; do not compare against them by hand elsewhere.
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
    if word_count < MIN_WORDS:
        return [Anomaly("empty_chapter", f"only {word_count} chars of text extracted")]
    if len(history) < 5:
        return []
    med = statistics.median(history[-10:])
    if med <= 0:
        return []
    if word_count < med * WORD_FLOOR_RATIO:
        return [
            Anomaly(
                "short_chapter",
                f"{word_count} chars vs median {int(med)} (< {WORD_FLOOR_RATIO:.0%}) — paywall truncation?",
            )
        ]
    if word_count > med * WORD_CEIL_RATIO:
        return [
            Anomaly(
                "oversized_chapter",
                f"{word_count} chars vs median {int(med)} (> {WORD_CEIL_RATIO}x) — several chapters merged?",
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
    """The site's own claim about *which book this is*, against what the row already says.

    `specs.md` names three ways a site lies - a skipped chapter, chapters out of order, "suddenly
    giving a totally different novel" - and this is the check for the third. It is the only one of the
    three that can fire on the first visit: `check_name_coverage` needs six known names before it may
    judge anything, so a swap during the opening bulk crawl - exactly when a swap costs the most - is
    invisible to it.

    A title is allowed to **grow**. Sites append 完结 / (Completed) / a volume marker to the same book,
    and a check that lights up every time a book finishes is a flag nobody reads twice, which is worse
    than no flag. A title that becomes something the old one is not contained in is a different book,
    an SEO rewrite, or a probe that parsed an interstitial page instead of the novel page - all three
    are worth a person looking at, and none of them is worth parking a chapter over, so both verdicts
    here are FLAG.

    Author is a strict comparison: it acquires no suffixes, and 甲 -> 乙 means the page is not the
    page it was.
    """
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
    if len(names) < 6:  # too early in the novel for a meaningful set
        return []
    present = sum(1 for t in names if t in text)
    ratio = present / len(names)
    if ratio < NAME_COVERAGE_FLOOR:
        return [
            Anomaly(
                "name_set_diverged",
                f"only {present}/{len(names)} known names appear ({ratio:.0%}) "
                "— different novel or wrong chapter?",
            )
        ]
    return []


def check_watermarks(text: str, baseline: float) -> list[Anomaly]:
    hits = len(watermark_hits(text))
    if baseline and hits > max(4, baseline * WATERMARK_SPIKE_RATIO):
        return [
            Anomaly(
                "watermark_spike", f"{hits} site-junk hits vs baseline {baseline:.1f} — cleaning rules stale"
            )
        ]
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
    """What a stored `novels.error` is: `park`, `flag`, `failure`, or None for nothing at all.

    One owner because two readers need the same answer and must not disagree: the library card shows a
    quiet "flag" chip for a site quirk and a red "error" chip for a failure (a book whose index has
    bonus chapter numbers is not an *error*, and once every novel on the shelf is red the colour means
    nothing), and `clear` refuses to forget anything it did not write.
    """
    text = (error or "").strip()
    if not text:
        return None
    if text.startswith(PARK_PREFIX):
        return "park"
    if text.startswith(FLAG_PREFIX):
        return "flag"
    return "failure"


def clear(db: DB, novel_id: int) -> bool:
    """Forget an anomaly note a later visit has moved past; report whether anything was forgotten.

    Without this the column is a one-way flag and the badge on the library card is permanent: a scrape
    that flagged a site's own index once (`missing_numbers`, which a site with bonus chapters trips
    every time) would be reported as broken forever, through two hundred clean chapters and a finished
    book. That is the failure this repo has already been taught twice about a signal nobody can
    believe, and here the signal is on the screen `specs.md` asks for - the list of novels and their
    translation status.

    Only a note this module wrote is ever cleared, so an adapter-pipeline failure or a blocked site
    keeps its reason until the thing that owns it says otherwise.
    """
    row = db.conn.execute("select error from novels where id = ?", (novel_id,)).fetchone()
    if row is None or classify(row["error"]) not in ("park", "flag"):
        return False
    db.write("update novels set error = null where id = ?", (novel_id,))
    return True


def park(
    db: DB, chapter_id: int, novel_id: int, anomalies: Sequence[Anomaly], *, state: str = "rejected"
) -> None:
    """Park the chapter, flag the novel, write the events. Reversible by hand; the raw
    and the extracted text stay on disk."""
    from app import repo

    detail = "; ".join(f"{a.kind}: {a.detail}" for a in anomalies) or "unspecified anomaly"
    repo.set_chapter_state(db, chapter_id, state, detail)
    db.event("anomaly", detail, novel_id=novel_id, chapter_id=chapter_id)
    row = db.conn.execute("select state from novels where id = ?", (novel_id,)).fetchone()
    if row and row["state"] not in ("blocked",):
        db.conn.execute(
            "update novels set error = ? where id = ?", (f"{PARK_PREFIX}{detail[:400]}", novel_id)
        )


def flag_novel(db: DB, novel_id: int, anomalies: Sequence[Anomaly]) -> None:
    """Novel-level signal: nothing is parked, but the library row says why. The reader
    still gets chapters; the list shows the warning.

    The events are always written; the note on the row is not. `park` already refuses to write over a
    blocked novel's reason and this follows it: "the site blocked us, waiting for a person" is a fact
    somebody has to act on, while "its index has a gap at 7" is a site quirk, and letting the quirk
    paper over the thing that needs a human is how a blocked novel starts looking merely flagged.
    """
    detail = "; ".join(f"{a.kind}: {a.detail}" for a in anomalies) or "unspecified signal"
    for a in anomalies:
        db.event("anomaly", f"{a.kind}: {a.detail}", novel_id=novel_id)
    row = db.conn.execute("select state from novels where id = ?", (novel_id,)).fetchone()
    if row is None or row["state"] == "blocked":
        return
    db.conn.execute("update novels set error = ? where id = ?", (f"{FLAG_PREFIX}{detail[:400]}", novel_id))
