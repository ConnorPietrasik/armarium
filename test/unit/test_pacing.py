"""Politeness: the one pacing that is enforced, because the egress IP is the home
server's residential IP shared with every other service here."""

from __future__ import annotations

import pytest

from adapters.base import TIERS
from app.pacing import Pacer


class FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


@pytest.fixture
def pacer() -> Pacer:
    clock = FakeClock()
    return Pacer(politeness=TIERS["safe"], clock=clock)


def test_safe_tier_waits_60_to_180_seconds_once_the_domain_is_known(pacer):
    st = pacer.domain("shape-a.example")
    pacer.record_request("shape-a.example")
    st.requests = 25  # past the "first ~20 of a new domain" doubling
    st.next_allowed_at = 0
    assert 60 <= pacer.wait_seconds("shape-a.example") <= 180


def test_domains_are_independent(pacer):
    pacer.record_request("a.example")
    assert pacer.allow("b.example") is True
    assert pacer.allow("a.example") is False


def test_first_twenty_chapters_of_a_new_domain_are_doubled(pacer):
    assert 120 <= pacer.wait_seconds("new.example", ordinal=1) <= 360
    assert 120 <= pacer.wait_seconds("new.example", ordinal=20) <= 360
    st = pacer.domain("new.example")
    pacer.record_request("new.example", ordinal=20)
    st.next_allowed_at = 0
    assert 60 <= pacer.wait_seconds("new.example", ordinal=21) <= 180, (
        "past the first ~20 the tier interval applies again"
    )


def test_backoff_ladder_then_blocked(pacer):
    steps = TIERS["safe"].backoff_s
    for delay in steps:
        assert pacer.record_failure("slow.example") is False
        assert pacer.wait_seconds("slow.example") == pytest.approx(delay)
    assert pacer.record_failure("slow.example") is True, "the ladder exhausted -> novel is blocked"
    assert pacer.domain("slow.example").blocked is True
    assert pacer.wait_seconds("slow.example") == float("inf")
    assert pacer.allow("slow.example") is False


def test_resume_button_clears_a_block(pacer):
    blocked = False
    for _ in range(len(TIERS["safe"].backoff_s) + 1):
        blocked = pacer.record_failure("done.example")
    assert blocked is True
    pacer.reset("done.example")
    assert pacer.domain("done.example").blocked is False
    assert pacer.allow("done.example") is True


def test_success_resets_the_backoff_index(pacer):
    pacer.record_failure("x.example")
    pacer.record_failure("x.example")
    assert pacer.domain("x.example").backoff_index == 2
    pacer.record_request("x.example")
    assert pacer.domain("x.example").backoff_index == 0
    assert pacer.domain("x.example").consecutive_failures == 0


def test_state_survives_a_restart(tmp_path):
    clock = FakeClock()
    p = Pacer.load(tmp_path / "pacing.json", clock=clock)
    p.record_request("a.example")
    p.record_failure("a.example")
    p.save(tmp_path / "pacing.json")

    again = Pacer.load(tmp_path / "pacing.json", clock=clock)
    assert again.domain("a.example").requests == 1
    assert again.domain("a.example").backoff_index == 1


def test_jitter_is_random_but_bounded(pacer):
    waits = []
    for i in range(40):
        pacer.domain("j.example").next_allowed_at = 0
        pacer.rng.seed(i)
        waits.append(pacer.wait_seconds("j.example", ordinal=99))
    assert all(60 <= w <= 180 for w in waits)
    assert len(set(waits)) > 5, "jitter must actually jitter or the site sees a robot"


def test_a_named_tier_is_a_floor_and_never_a_speedup():
    """A scrape job's tier may slow a host down; it must never make one go faster.

    The pacer in the guest is a file in tmpfs and it outlives the database that asked for the scrape, so
    a box used for a scratch run at `aggressive` can still be holding that schedule hours later when a
    real novel configured `safe` arrives. Applying the named tier only to an unseen domain would let the
    leftover win, and every screen would keep reporting the configured tier while the requests went out at
    four-second intervals.
    """
    from app.scrape_contract import TIERS

    pace = Pacer(politeness=TIERS["aggressive"])
    pace.record_request("left.example")
    assert pace.domain("left.example").tier == "aggressive", "the box is carrying the stale schedule"

    pace.floor("left.example", "safe")
    assert pace.domain("left.example").tier == "safe", "the slower bound did not win"

    pace.floor("left.example", "aggressive")
    assert pace.domain("left.example").tier == "safe", "a faster tier sped up a domain the app had bounded"

    assert pace.floor("fresh.example", "normal").tier == "normal", "a new domain takes the named tier"
    pace.floor("left.example", "not-a-tier")
    assert pace.domain("left.example").tier == "safe", "an unknown tier name changes nothing"


def test_the_pace_report_names_the_host_that_was_asked():
    """A visit that walked one site must not report another one's schedule.

    The state dict is keyed by every domain this box has ever met, in insertion order, so "first entry"
    is a report about an unrelated site. That is not cosmetic: a real scrape of one site reported a
    leftover domain's tier and interval, with numbers plausible enough to believe.
    """
    from app.scrape_contract import TIERS, pacing_for

    pace = Pacer(politeness=TIERS["aggressive"])
    pace.record_request("leftover.example")
    pace.record_request("leftover.example")
    pace.record_request("book.example")

    state = pacing_for(pace, "https://book.example/read/1.html", {"book.example"})
    assert state["domain"] == "book.example", state
    assert state["requests"] == 1, state
    assert state["asked_hosts"] == ["book.example"], "the report says who was asked, not who is remembered"

    single = Pacer(politeness=TIERS["safe"])
    single.record_request("only.example")
    assert pacing_for(single, "https://elsewhere.example/", set())["domain"] == "only.example"

    blank = pacing_for(pace, "https://nowhere.example/", set())
    assert blank == {"asked_hosts": []}, "nothing was asked and two domains are known: say so, guess nothing"
