"""CN pronoun evidence (他/她/它) — the analyzer, not the decision.

Chinese often does not commit and web novels even more often leave it unspecified, while
English must commit. So the app records which pronoun appears around which name, in which
chapter, and hands the reviewer the citations. A conflict is flagged with citations and
never resolved silently (DESIGN: 他/她/它, glossary gender 'unknown'/'evidence' states).
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field

PRONOUNS = ("他", "她", "它")
# 其他/其它 ("other") is not a pronoun. 他们/她们/它们 plural is a real signal, keep it.
_FALSE_PREV = frozenset("其")
WINDOW = 60
EXCERPT = 28


@dataclass(frozen=True)
class Hit:
    term: str
    token: str
    excerpt: str
    offset: int


@dataclass
class Conflict:
    term: str
    counts: dict[str, int]
    excerpts: list[str] = field(default_factory=list)

    @property
    def detail(self) -> str:
        parts = ", ".join(f"{t}×{n}" for t, n in sorted(self.counts.items()))
        cites = " | ".join(f"“{e}”" for e in self.excerpts[:3])
        return f"{self.term}: pronouns {parts}. {cites}"


def attribute(text: str, terms: dict[str, int | None]) -> list[Hit]:
    """Attribute each pronoun to the nearest preceding name within a window.

    `terms` maps a name/alias -> glossary id (id only used by callers for storage).
    """
    if not text or not terms:
        return []
    names: list[tuple[int, str]] = []
    for term in terms:
        if not term:
            continue
        names += [(m.start(), term) for m in re.finditer(re.escape(term), text)]
    names.sort()
    if not names:
        return []

    hits: list[Hit] = []
    for m in re.finditer("[" + "".join(PRONOUNS) + "]", text):
        p = m.start()
        token = m.group(0)
        if text[max(0, p - 1) : p] in _FALSE_PREV:
            continue
        prior = [(pos, name) for pos, name in names if pos < p and p - pos <= WINDOW + len(name)]
        if not prior:
            continue
        pos, name = prior[-1]
        lo, hi = max(0, p - EXCERPT), min(len(text), p + EXCERPT)
        hits.append(Hit(term=name, token=token, excerpt=text[lo:hi].replace("\n", " "), offset=p))
    return hits


def conflicts(hits: list[Hit]) -> list[Conflict]:
    """Same name seen with different pronouns -> one Conflict per name."""
    by_term: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for h in hits:
        by_term[h.term][h.token].append(h.excerpt)
    out: list[Conflict] = []
    for term, tokens in sorted(by_term.items()):
        if len(tokens) < 2:
            continue
        counts = {t: len(v) for t, v in tokens.items()}
        excerpts = [e for v in tokens.values() for e in v]
        out.append(Conflict(term=term, counts=counts, excerpts=excerpts))
    return out


def index(hits: list[Hit]) -> dict[str, Counter]:
    out: dict[str, Counter] = defaultdict(Counter)
    for h in hits:
        out[h.term][h.token] += 1
    return out


def evidence_rows(hits: list[Hit]) -> list[dict]:
    return [{"term": h.term, "token": h.token, "excerpt": h.excerpt} for h in hits]


# --- the English side ------------------------------------------------------
# English has no free ride: he/she/it must be chosen, and a translation that alternates
# within a chapter is a defect the code can see without a model. Same attribution rule as
# the Chinese side, nearest preceding name, so the reviewer gets the same shape of
# evidence for both languages.

EN_PRONOUNS = {
    "he": "he",
    "him": "he",
    "his": "he",
    "himself": "he",
    "she": "she",
    "her": "she",
    "hers": "she",
    "herself": "she",
    "it": "it",
    "its": "it",
    "itself": "it",
}
EN_WINDOW = 90


def attribute_english(text: str, names: dict[str, int | None]) -> list[Hit]:
    if not text or not names:
        return []
    occ: list[tuple[int, str]] = []
    for name in names:
        if not name:
            continue
        occ += [(m.start(), name) for m in re.finditer(rf"\b{re.escape(name)}\b", text, re.I)]
    occ.sort()
    if not occ:
        return []
    hits: list[Hit] = []
    for m in re.finditer(r"\b([A-Za-z]+)\b", text):
        token = EN_PRONOUNS.get(m.group(1).lower())
        if not token:
            continue
        p = m.start()
        prior = [(pos, name) for pos, name in occ if pos < p and p - pos <= EN_WINDOW + len(name)]
        if not prior:
            continue
        _, name = prior[-1]
        lo, hi = max(0, p - EXCERPT), min(len(text), p + EXCERPT)
        hits.append(Hit(term=name, token=token, excerpt=text[lo:hi].replace("\n", " "), offset=p))
    return hits
