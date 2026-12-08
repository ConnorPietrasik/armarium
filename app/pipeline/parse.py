"""Model output parsing.

Models are asked for one JSON object; they sometimes wrap it in fences or add a
sentence. Anything that cannot be read is a *retryable failure*, never a silent
"assume it was fine": a chapter whose translation cannot be parsed must not be
published. Spans come back as exact substrings and are resolved to character offsets
here, because offsets are what the DB and the reader need and what models get wrong.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)


class ParseError(ValueError):
    pass


def _brackets(prefix: str) -> tuple[list[str], bool]:
    """Unmatched {/[ characters in `prefix`, and whether it ends inside a string.

    Written by hand rather than with a regex because the thing being scanned is JSON with
    model-written prose inside it: quotes appear inside strings, backslashes escape quotes,
    and the source spans a reviewer quotes can contain any of it.
    """
    stack: list[str] = []
    in_str = esc = False
    for ch in prefix:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append(ch)
        elif ch in "}]" and stack:
            stack.pop()
    return stack, in_str


def _salvage(body: str) -> tuple[dict, str] | None:
    """Read a document that was cut off: keep everything up to the last complete member
    and close what is still open.

    Only the tail is dropped, so a review clipped mid-list still yields the findings the
    model actually finished — and the note says how much was dropped, because a salvaged
    answer is an incomplete one and the chapter has to show that.
    """
    ends = [j for j, ch in enumerate(body) if ch in "}]"]
    for i in reversed(ends):  # longest candidate first: keep as much as the model wrote
        # No "only if most of it survived" floor. A review cut at 60% by the model's own output limit
        # still contains every finding it finished writing, and the alternative is throwing the whole
        # answer away and failing a chapter that had, until the cut, a usable review. What is lost is
        # said out loud in the note, which the chapter log shows.
        if i < 20:
            break  # a two-character prefix is not a document, whatever it parses into
        prefix = body[: i + 1]
        stack, in_str = _brackets(prefix)
        if in_str:
            continue
        cand = prefix + "".join("}" if ch == "{" else "]" for ch in reversed(stack))
        try:
            data = json.loads(cand, strict=False)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and data:
            return data, (
                f"model output was cut off: kept the first {i + 1} of {len(body)} characters "
                "and closed the open structures, so whatever the model had not finished is missing"
            )
    return None


def extract_json_detailed(text: str) -> tuple[dict, str]:
    """Parse one model answer, returning (data, note). A non-empty note means the answer
    needed a rescue to be read at all; callers put it on the record.

    The rescues are ordered from "the model was merely untidy" to "the model did not
    finish": fences and prose around the object, literal control characters inside a
    quoted source span (json's strict mode rejects those, and reviewers quote raw Chinese
    with real newlines in them), and finally a document that was cut off mid-write.
    """
    t = (text or "").strip()
    if not t:
        raise ParseError("empty model output")
    candidates = [t]
    candidates += [m.strip() for m in FENCE.findall(t)]
    start, end = t.find("{"), t.rfind("}")
    if start != -1 and end > start:
        candidates.append(t[start : end + 1])
    for c in candidates:
        if not c.startswith("{"):
            continue
        try:
            data = json.loads(c)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data, ""
    for c in candidates:
        if not c.startswith("{"):
            continue
        try:
            data = json.loads(c, strict=False)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data, (
                "model output contained raw control characters inside strings "
                "(quoted text with real newlines in it); parsed in non-strict mode"
            )
    if start != -1:
        salvaged = _salvage(t[start:])
        if salvaged:
            return salvaged
        # The answer began a JSON object and never closed it, and there was no complete member to
        # fall back on. Say which of the two failure shapes this is: "cut off mid-write" is something
        # an operator can act on (the model ran out of room), "no JSON" is something else entirely.
        stack, in_str = _brackets(t[start:])
        raise ParseError(
            f"model output starts a JSON object at character {start} and never closes it "
            f"({len(t)} characters, {len(stack)} structure(s) still open"
            f"{', inside a string' if in_str else ''}): the answer was most likely cut off by the "
            f"model's own output limit before it wrote anything whole (head: {t[:120]!r})"
        )
    raise ParseError(f"no JSON object in model output (head: {t[:120]!r})")


def extract_json(text: str) -> dict:
    """The simple form, for callers that do not record a note."""
    data, _ = extract_json_detailed(text)
    return data


@dataclass
class SpanResolution:
    items: list[dict] = field(default_factory=list)
    dropped: list[dict] = field(default_factory=list)


def resolve_spans(
    items: list[dict], text: str, *, allow_null: bool = False, key: str = "span"
) -> SpanResolution:
    """Exact substring -> (span_start, span_end). Case-insensitive retry, then dropped
    with the reason kept so the reviewer's finding is not silently lost."""
    res = SpanResolution()
    for item in items or []:
        span = item.get(key)
        if span is None:
            if allow_null:
                res.items.append(
                    {**{k: v for k, v in item.items() if k != key}, "span_start": None, "span_end": None}
                )
            else:
                res.dropped.append({**item, "drop_reason": "no span"})
            continue
        if not isinstance(span, str):
            res.dropped.append({**item, "drop_reason": f"span is {type(span).__name__}"})
            continue
        start = text.find(span)
        if start < 0:
            low = text.lower().find(span.lower())
            if low >= 0:
                start = low
        if start < 0:
            res.dropped.append({**item, "drop_reason": "span not found in text"})
            continue
        res.items.append(
            {
                **{k: v for k, v in item.items() if k != key},
                "span": span,
                "span_start": start,
                "span_end": start + len(span),
            }
        )
    return res


def parse_translation(raw: str) -> dict[str, Any]:
    data, note = extract_json_detailed(raw)
    text = data.get("translation")
    if not isinstance(text, str) or not text.strip():
        raise ParseError("translation output has no 'translation' text")
    return {
        "text": text,
        "annotations": data.get("annotations") or [],
        "glossary_candidates": data.get("glossary_candidates") or [],
        "notes_for_reviewer": data.get("notes_for_reviewer") or "",
        "parse_note": note,
    }


SEVERITIES = ("blocking", "cosmetic")
KINDS_ACCURACY = (
    "omission",
    "addition",
    "hallucination",
    "wrong_referent",
    "wrong_name",
    "wrong_gender",
    "wrong_count",
    "misalignment",
)
KINDS_FIDELITY = (
    "domestication",
    "register",
    "dropped_cultural",
    "unannotated_wordplay",
    "missing_gender_annotation",
    "locked_glossary",
)
FINDING_KINDS = (*KINDS_ACCURACY, *KINDS_FIDELITY, "typo", "formatting", "other")


def parse_review(raw: str) -> dict[str, Any]:
    data, note = extract_json_detailed(raw)
    findings = data.get("findings") or []
    if not isinstance(findings, list):
        raise ParseError("reviewer output 'findings' is not a list")
    out = []
    for f in findings:
        if not isinstance(f, dict):
            continue
        kind = str(f.get("kind") or "other")
        severity = str(f.get("severity") or "blocking")
        out.append(
            {
                "severity": severity if severity in SEVERITIES else "blocking",
                "kind": kind if kind in FINDING_KINDS else "other",
                "span": f.get("span"),
                "detail": str(f.get("detail") or ""),
                "declared_kind": kind,
            }
        )
    ratio = data.get("completeness_ratio")
    ratio = float(ratio) if isinstance(ratio, (int, float)) and 0 <= float(ratio) <= 1 else None
    verdict = str(data.get("verdict") or ("clean" if not out else "issues"))
    blocking = [f for f in out if f["severity"] == "blocking"]
    if verdict == "clean" and blocking:
        # A model that says "clean" while listing blocking findings said "issues".
        verdict = "issues"
    return {
        "verdict": verdict,
        "completeness_ratio": ratio,
        "findings": out,
        "blocking": len(blocking),
        "parse_note": note,
    }


def parse_fix(raw: str) -> dict[str, Any]:
    data = extract_json(raw)
    edits = data.get("edits") or []
    if not isinstance(edits, list):
        raise ParseError("fixer output 'edits' is not a list")
    out = []
    for e in edits:
        if isinstance(e, dict) and isinstance(e.get("span"), str) and isinstance(e.get("replacement"), str):
            out.append({"finding": e.get("finding"), "span": e["span"], "replacement": e["replacement"]})
    return {
        "edits": out,
        "annotations_added": data.get("annotations_added") or [],
        "unfixable": data.get("unfixable") or [],
    }
