"""Fixer mechanics: apply edits, never a rewritten chapter.

The loop converges because a fix round is an *edit operation* rather than a fresh
translation attempt: untouched text stays byte-identical, so a round can only close
findings, not churn the prose. Edits that overlap an already-applied edit are skipped
and reported, never guessed at.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class EditResult:
    text: str
    applied: list[dict] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.applied)


def apply_edits(text: str, edits: list[dict], *, key: str = "span") -> EditResult:
    """Apply (span -> replacement) edits. Overlaps and unresolved spans are skipped with
    the reason kept, so the reviewer's next round still sees them."""
    resolved: list[tuple[int, int, str, dict]] = []
    result = EditResult(text=text)
    for edit in edits or []:
        span = edit.get(key)
        replacement = edit.get("replacement")
        if not isinstance(span, str) or not span or not isinstance(replacement, str):
            result.skipped.append({**edit, "skip_reason": "missing span or replacement"})
            continue
        start = text.find(span)
        if start < 0:
            start = text.lower().find(span.lower())
        if start < 0:
            result.skipped.append({**edit, "skip_reason": "span not found"})
            continue
        resolved.append((start, start + len(span), replacement, edit))

    # Descending order keeps every earlier offset valid while replacing.
    resolved.sort(key=lambda r: r[0], reverse=True)
    out = text
    last_start = len(out) + 1
    for start, end, replacement, edit in resolved:
        if end > last_start:
            result.skipped.append({**edit, "skip_reason": "overlaps an applied edit"})
            continue
        out = out[:start] + replacement + out[end:]
        last_start = start
        result.applied.append(
            {
                **{k: v for k, v in edit.items() if k != key},
                "span_start": start,
                "span_end": end,
                "replacement": replacement,
            }
        )
    result.text = out
    result.applied.reverse()
    return result
