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
