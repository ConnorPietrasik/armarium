"""Per-domain pacing: the one the app enforces."""

from __future__ import annotations

import json
import math
import os
import random
import threading
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from adapters.base import PACE, Politeness


@dataclass
class DomainState:
    domain: str
    first_seen: float = 0.0
    last_request_at: float = 0.0
    next_allowed_at: float = 0.0
    requests: int = 0
    #: what the last fetch weighed. None is "nobody has weighed this site yet", 0 is "this page
    #: weighed nothing a reader would read" — a table of contents, an author index. They are not the
    #: same thing and the gap they draw is not the same gap.
    last_words: int | None = None


_DOMAIN_FIELDS = frozenset(f.name for f in fields(DomainState))
_NUMERIC_FIELDS = frozenset(_DOMAIN_FIELDS - {"domain"})


@dataclass
class Pacer:
    politeness: Politeness = field(default_factory=lambda: PACE)
    clock: object = time.monotonic
    rng: random.Random = field(default_factory=random.Random)
    state: dict[str, DomainState] = field(default_factory=dict)
    # Two loops can be fetching two novels off the same pacer at once, and the guest serves them
    # on threads. RLock: `reserve` calls `domain`, and both need the one lock.
    lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    # --- state ------------------------------------------------------------

    def domain(self, domain: str) -> DomainState:
        with self.lock:
            st = self.state.get(domain)
            if st is None:
                st = DomainState(domain=domain, first_seen=float(self.clock()))
                self.state[domain] = st
            return st

    def to_dict(self) -> dict:
        with self.lock:
            return {d: asdict(st) for d, st in self.state.items()}

    def save(self, path: str | Path) -> None:
        """Written through a temp file under the lock: two savers sharing one temp path can
        interleave into a ledger the next load cannot read."""
        p = Path(path)
        with self.lock:
            tmp = p.with_suffix(p.suffix + ".tmp")
            tmp.write_text(json.dumps(self.to_dict(), indent=1), encoding="utf-8")
            os.replace(tmp, p)

    @classmethod
    def load(cls, path: str | Path, **kw) -> Pacer:
        p = cls(**kw)
        raw = Path(path)
        if raw.exists():
            p.state = {d: DomainState(**v) for d, v in _read_state(raw).items()}
        return p

    # --- decisions --------------------------------------------------------

    def _gap(self, st: DomainState) -> float:
        """One wait, drawn log-normal around the reading time and rejection-sampled into the band.

        Skewed on purpose: a reader is on time most gaps and occasionally much later. A tight
        band round the same average has the same mean and reads as automation. The band stops the
        tail from running away — an unbounded draw can outlast `scrape_visit_budget_s` by itself.
        Rejection, not clamping: clamping piles a third of the draws onto the two cap values,
        which is its own tell. The attempt cap only guards a degenerate band (low above high,
        or a spread of zero outside it), where it falls back to the clamped draw.
        """
        pol = self.politeness
        base = pol.gap_s(st.last_words)
        for _ in range(100):
            mult = math.exp(self.rng.gauss(0.0, pol.spread))
            if pol.band_low <= mult <= pol.band_high:
                return max(pol.floor_s, base * mult)
        return max(pol.floor_s, base * min(pol.band_high, max(pol.band_low, mult)))

    def note_words(self, domain: str, words: int | None) -> None:
        """What the last fetch weighed. It is what the next gap is shaped by.

        Pass the prose. A page with no article on it — a chapter list, an author index — weighed
        nothing a reader read, and sizing the next wait off its markup puts a half-hour debt in front
        of the first chapter of a book.
        """
        with self.lock:
            self.domain(domain).last_words = None if words is None else int(words)

    def reserve(self, domain: str) -> float:
        """Claim this domain's next slot: how long to wait before it opens.

        Waiting and claiming have to be one step. Split, two loops fetching two novels off the
        same site both read a free slot, both fetch, and the site sees double its rate. Claiming
        does not count the request — that is `record_sent`, which happens when the wait is over
        and the request is actually going out, so a caller that dies mid-wait leaves no phantom
        ask in the ledger.
        """
        return self.reserve_if(domain, by=float("inf"))

    def reserve_if(self, domain: str, *, by: float) -> float:
        """`reserve`, but only if the wait fits inside `by` seconds; negative when it does not.

        A visit-budget check and the claim are one step here, so a slot another loop takes in
        between cannot push the real wait past what the budget was checked against. A refused
        claim moves nothing.
        """
        with self.lock:
            st = self.domain(domain)
            now = float(self.clock())
            due = max(now, st.next_allowed_at)
            wait = due - now
            if wait > by:
                return -1.0
            st.next_allowed_at = due + self._gap(st)
            return wait

    # --- bookkeeping ------------------------------------------------------

    def owed(self, domain: str) -> float:
        """How long this domain's slot is still owed, without claiming it."""
        with self.lock:
            st = self.state.get(domain)
            return max(0.0, st.next_allowed_at - float(self.clock())) if st else 0.0

    def settle(self, domain: str) -> None:
        """Count an ask whose wait already happened, and hold this domain's next slot past it.

        For a fetch that waited on a schedule of its own rather than on a claim: the charge belongs
        to the host that answered, and only to it. A slot already reserved further out is kept, not
        shortened — that debt was drawn before this ask, and an ask does not cancel it.
        """
        with self.lock:
            st = self.domain(domain)
            at = float(self.clock())
            st.requests += 1
            st.last_request_at = at
            st.next_allowed_at = max(st.next_allowed_at, at + self._gap(st))

    def record_sent(self, domain: str) -> None:
        """Count a request that is actually going out now: the counter and the ledger stamp."""
        with self.lock:
            st = self.domain(domain)
            st.requests += 1
            st.last_request_at = float(self.clock())


def _read_state(path: Path) -> dict:
    """The saved entries that are this schema's. Anything else is ignored, not carried forward —
    and not deleted either: the next save overwrites it, and a read has no business destroying the
    operator's file. One unreadable entry does not take the rest with it; throwing away a site that
    *was* paced puts the next ask to it out with no wait at all."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {d: v for d, v in data.items() if _is_state(d, v)}


def _is_state(domain: str, v: object) -> bool:
    if not isinstance(v, dict) or set(v) - _DOMAIN_FIELDS or v.get("domain") != domain:
        return False
    for k in _NUMERIC_FIELDS:
        if k not in v:
            continue
        if v[k] is None and k == "last_words":
            continue  # an unweighed site, which is a state and not a corrupt one
        if not isinstance(v[k], (int, float)) or isinstance(v[k], bool):
            return False
    return True
