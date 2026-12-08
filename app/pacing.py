"""Per-domain politeness: the one pacing the app does enforce.

Everything else that looks like a limit in this design is a setting; this is not. The
scraping egress IP is the home server's residential IP — the one every other
self-hosted service is behind — so being blocked by a site is worse than being slow.

State lives on the scraper VM's state disk (a JSON file, `to_dict`/`from_dict`) because
the VM is what issues the requests; the app mirrors the derived numbers for the UI.
"""

from __future__ import annotations

import json
import random
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from adapters.base import TIERS, Politeness


@dataclass
class DomainState:
    domain: str
    tier: str = "safe"
    first_seen: float = 0.0
    last_request_at: float = 0.0
    next_allowed_at: float = 0.0
    requests: int = 0  # ordinal used for the "first ~20 of a new domain" doubling
    backoff_index: int = 0
    consecutive_failures: int = 0
    blocked: bool = False

    @property
    def seen_before(self) -> bool:
        return self.requests > 0


@dataclass
class Pacer:
    politeness: Politeness = field(default_factory=lambda: TIERS["safe"])
    clock: object = time.monotonic
    rng: random.Random = field(default_factory=random.Random)
    state: dict[str, DomainState] = field(default_factory=dict)

    # --- state ------------------------------------------------------------

    def domain(self, domain: str, tier: str | None = None) -> DomainState:
        st = self.state.get(domain)
        if st is None:
            st = DomainState(domain=domain, tier=tier or self.politeness.tier, first_seen=float(self.clock()))
            self.state[domain] = st
        elif tier and st.tier != tier:
            st.tier = tier
        return st

    def floor(self, host: str, tier: str | None) -> DomainState:
        """The state for `host`, with `tier` applied as a floor: slower is allowed, faster is not.

        A scrape job names the tier the *novel's operator* chose, while the pacer in the box may be
        carrying a schedule it learned for something else — the state file lives in tmpfs and outlives
        databases, so a scratch run at `aggressive` can still be setting the pace for a real book hours
        later. Applying the named tier only to a domain the pacer has never met would let that leftover
        win, which is how a novel configured `safe` ended up crawled at four-second intervals while every
        screen reported the configured value. Retuning a domain the pacer has already had words with is
        still refused in the other direction: this can only ever slow a host down.
        """
        st = self.domain(host)
        if tier and tier in TIERS:
            want = TIERS[tier]
            have = TIERS.get(st.tier, self.politeness)
            if want.min_interval_s > have.min_interval_s:
                st.tier = tier
        return st

    def to_dict(self) -> dict:
        return {d: asdict(st) for d, st in self.state.items()}

    def save(self, path: str | Path) -> None:
        Path(path).write_text(json.dumps(self.to_dict(), indent=1), encoding="utf-8")

    @classmethod
    def load(cls, path: str | Path, **kw) -> Pacer:
        p = cls(**kw)
        raw = Path(path)
        if raw.exists():
            p.state = {d: DomainState(**v) for d, v in json.loads(raw.read_text(encoding="utf-8")).items()}
        return p

    # --- decisions --------------------------------------------------------

    def _politeness(self, st: DomainState) -> Politeness:
        return TIERS.get(st.tier, self.politeness)

    def wait_seconds(self, domain: str, ordinal: int | None = None) -> float:
        """Seconds to sleep before the next request to this domain (0 = go now)."""
        st = self.domain(domain)
        if st.blocked:
            return float("inf")
        now = float(self.clock())
        if st.next_allowed_at > now:
            return st.next_allowed_at - now
        pol = self._politeness(st)
        lo, hi = pol.interval(ordinal if ordinal is not None else st.requests + 1, st.seen_before)
        return max(0.0, min(lo, hi) + self.rng.random() * max(0.0, hi - lo))

    def allow(self, domain: str, ordinal: int | None = None) -> bool:
        st = self.domain(domain)
        return not st.blocked and float(self.clock()) >= st.next_allowed_at

    # --- bookkeeping ------------------------------------------------------

    def record_request(self, domain: str, ordinal: int | None = None) -> None:
        st = self.domain(domain)
        now = float(self.clock())
        pol = self._politeness(st)
        lo, hi = pol.interval(ordinal if ordinal is not None else st.requests + 1, st.seen_before)
        gap = min(lo, hi) + self.rng.random() * max(0.0, hi - lo)
        st.requests += 1
        st.last_request_at = now
        st.next_allowed_at = now + gap
        st.backoff_index = 0
        st.consecutive_failures = 0

    def record_failure(self, domain: str, status: int | None = None) -> bool:
        """Returns True when the domain has exhausted its backoff ladder (novel -> blocked)."""
        del status  # 403/429/timeout all walk the same ladder
        st = self.domain(domain)
        pol = self._politeness(st)
        st.consecutive_failures += 1
        idx = st.backoff_index
        if idx >= len(pol.backoff_s):
            if pol.block_after_backoff:
                st.blocked = True
                return True
            st.backoff_index = len(pol.backoff_s) - 1
            st.next_allowed_at = float(self.clock()) + pol.backoff_s[-1]
            return False
        delay = pol.backoff_s[idx]
        st.backoff_index = idx + 1
        st.next_allowed_at = float(self.clock()) + delay
        return False

    def reset(self, domain: str) -> None:
        """The human 'resume' button after a block."""
        st = self.domain(domain)
        st.blocked = False
        st.backoff_index = 0
        st.consecutive_failures = 0
        st.next_allowed_at = float(self.clock())
