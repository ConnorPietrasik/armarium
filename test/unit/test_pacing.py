from __future__ import annotations

import statistics

import pytest

from adapters.base import NOMINAL_WORDS, PACE, WAIT_SHARE, Politeness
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
    return Pacer(politeness=PACE, clock=clock)


def test_the_gap_tracks_the_reading_time_of_what_was_just_fetched(pacer):
    """A 3k chapter is ten minutes of reading at 300 WPM; the gap is a share of that."""
    pacer.rng.seed(3)
    st = pacer.domain("shape-a.example")
    pacer.note_words("shape-a.example", 3_000)
    pacer.reserve("shape-a.example")
    base = PACE.gap_s(3_000)
    assert base == pytest.approx(600 * WAIT_SHARE)
    drawn = st.next_allowed_at - pacer.clock()
    assert base * PACE.band_low <= drawn <= base * PACE.band_high, "the draw left its band"


def test_the_gaps_are_skewed_like_a_reader_and_not_like_a_metronome(pacer):
    """Low variance is the tell. Most gaps sit near the reading time; a few run long."""
    st = pacer.domain("j.example")
    pacer.note_words("j.example", 3_000)
    base = PACE.gap_s(3_000)
    gaps = []
    for i in range(400):
        st.next_allowed_at = pacer.clock()
        pacer.rng.seed(i)
        pacer.reserve("j.example")
        gaps.append(st.next_allowed_at - pacer.clock())
    mean = statistics.fmean(gaps)
    cv = statistics.pstdev(gaps) / mean
    # Rejection sampling into a 0.625–1.5 band caps the CV at ~0.25 for any continuous draw
    # (the old clamp passed 0.3 only by piling draws onto the caps); 0.2 still rules out a metronome.
    assert cv > 0.2, f"the gaps are too even to read as a person: cv={cv:.3f}"
    assert base * PACE.band_low <= statistics.median(gaps) < base * 1.2, "the median should stay near the reading time"
    assert max(gaps) > base * 1.3, "nothing ever runs long, which is the other half of the tell"
    assert sum(g > base * 1.3 for g in gaps) * 10 > len(gaps), "a few gaps run long, not just one"
    assert max(gaps) <= base * PACE.band_high, "the band caps the draw at 1.2x a reading time"
    assert len(set(gaps)) > 50, "the gaps must actually vary or the site sees a robot"


def test_gaps_are_rejection_sampled_into_the_band_not_clamped_onto_it(pacer):
    """Clamping piled ~15% of draws onto each cap; rejection keeps every draw strictly inside."""
    st = pacer.domain("r.example")
    pacer.note_words("r.example", 3_000)
    base = PACE.gap_s(3_000)
    pacer.rng.seed(42)
    gaps = []
    for _ in range(400):
        st.next_allowed_at = pacer.clock()
        pacer.reserve("r.example")
        gaps.append(st.next_allowed_at - pacer.clock())
    assert all(base * PACE.band_low < g < base * PACE.band_high for g in gaps), "a draw landed on a cap"


def test_a_degenerate_band_still_terminates():
    """band_low above band_high can never accept; the attempt cap falls back instead of hanging."""
    pace = Pacer(politeness=Politeness(band_low=2.0, band_high=1.0), clock=FakeClock())
    pace.note_words("d.example", 3_000)
    st = pace.domain("d.example")
    pace.reserve("d.example")
    assert st.next_allowed_at - pace.clock() == pace.politeness.gap_s(3_000)


def test_a_bigger_chapter_earns_a_bigger_gap(pacer):
    """`reserve` draws, so the comparison is over many draws at one seed, not one."""
    pacer.rng.seed(7)
    means = []
    for words in (1_000, 3_000, 9_000):
        dom = f"w{words}.example"
        st = pacer.domain(dom)
        pacer.note_words(dom, words)
        gaps = []
        for _ in range(80):
            st.next_allowed_at = 0
            pacer.reserve(dom)
            gaps.append(st.next_allowed_at - pacer.clock())
        means.append(statistics.fmean(gaps))
    assert means[0] < means[1] < means[2], f"the gap did not track the word count: {means}"


def test_an_unmeasured_domain_falls_back_to_a_nominal_chapter(pacer):
    pacer.rng.seed(5)
    st = pacer.domain("fresh.example")
    pacer.reserve("fresh.example")
    assert st.last_words is None, "never weighed is not the same as weighed nothing"
    assert PACE.gap_s(None) == pytest.approx(PACE.reading_s(NOMINAL_WORDS) * WAIT_SHARE)
    assert st.next_allowed_at - pacer.clock() >= PACE.floor_s


def test_a_page_nobody_reads_does_not_size_the_next_wait(pacer):
    """A chapter list is skimmed. Weighing it as prose put a half-hour debt in front of the first
    chapter of a book, because the pacer sized the next wait off 90KB of chapter titles."""
    pacer.rng.seed(5)
    pacer.note_words("toc.example", 0)
    pacer.record_sent("toc.example")
    st = pacer.domain("toc.example")
    assert st.last_words == 0
    assert PACE.gap_s(0) == pytest.approx(PACE.floor_s)
    wait = pacer.reserve("toc.example")  # books the next slot
    wait = pacer.reserve("toc.example")  # and this is the wait the skim bought
    assert wait >= PACE.floor_s * PACE.band_low, f"the skim drew too short a wait: {wait}"
    assert wait < PACE.reading_s(NOMINAL_WORDS) * WAIT_SHARE * PACE.band_high, "it was still sized off a chapter"


def test_a_tiny_chapter_still_gets_the_floor(pacer):
    pacer.rng.seed(5)
    st = pacer.domain("tiny.example")
    pacer.note_words("tiny.example", 20)
    pacer.reserve("tiny.example")
    assert st.next_allowed_at - pacer.clock() >= PACE.floor_s


def test_record_sent_counts_only_what_actually_went_out(pacer):
    """A slot claimed and then abandoned mid-wait is a hole in the schedule, not an ask."""
    pacer.reserve("ghost.example")
    assert pacer.domain("ghost.example").requests == 0
    pacer.record_sent("ghost.example")
    assert pacer.domain("ghost.example").requests == 1
    assert pacer.domain("ghost.example").last_request_at == pacer.clock()


def test_reserve_if_refuses_a_wait_that_would_blow_the_budget(pacer):
    """The budget check and the claim are one step: a refused claim moves nothing."""
    pacer.rng.seed(2)
    st = pacer.domain("budget.example")
    pacer.note_words("budget.example", 3_000)
    pacer.reserve("budget.example")
    reserved = st.next_allowed_at
    assert pacer.reserve_if("budget.example", by=1.0) < 0, "a wait past the budget must not be claimed"
    assert st.next_allowed_at == reserved and st.requests == 0, "a refused claim leaves the schedule alone"
    pacer.clock.advance(reserved - pacer.clock())
    assert pacer.reserve_if("budget.example", by=60.0) >= 0


def test_last_request_at_is_when_the_request_would_actually_go(pacer):
    """Claiming a slot minutes ahead must not stamp the claim time as the request time."""
    pacer.rng.seed(11)
    st = pacer.domain("when.example")
    pacer.note_words("when.example", 3_000)
    pacer.reserve("when.example")  # the first ask goes now; the next slot sits a gap out
    wait = pacer.reserve("when.example")  # this one waits that gap before it goes
    pacer.clock.advance(wait)
    pacer.record_sent("when.example")
    assert wait > 0
    assert st.last_request_at == pytest.approx(1000.0 + wait), "the claim time is not the request time"
    assert st.next_allowed_at > st.last_request_at


def test_domains_are_independent(pacer):
    pacer.reserve("a.example")
    pacer.record_sent("a.example")
    assert pacer.reserve("a.example") > 0
    assert pacer.domain("b.example").requests == 0


def test_state_survives_a_restart(tmp_path):
    clock = FakeClock()
    p = Pacer.load(tmp_path / "pacing.json", clock=clock)
    p.note_words("a.example", 3_000)
    p.reserve("a.example")
    p.record_sent("a.example")
    p.save(tmp_path / "pacing.json")

    again = Pacer.load(tmp_path / "pacing.json", clock=clock)
    assert again.domain("a.example").requests == 1
    assert again.domain("a.example").last_words == 3_000


def test_state_from_an_older_schema_is_ignored(tmp_path):
    path = tmp_path / "pacing.json"
    path.write_text('{"a.example": {"domain": "a.example", "tier": "safe", "requests": 1}}')
    p = Pacer.load(path, clock=FakeClock())
    assert p.state == {}
    assert path.exists(), "a read does not destroy the file; the next save overwrites it"


def test_state_with_unreadable_entries_is_ignored(tmp_path):
    """An entry missing its domain or carrying wrong-typed numbers is ignored, not loaded to crash later."""
    path = tmp_path / "pacing.json"
    path.write_text(
        '{"a.example": {"first_seen": 1.0}, '
        '"b.example": {"domain": "b.example", "requests": "lots"}, '
        '"c.example": {"domain": "other.example"}}'
    )
    p = Pacer.load(path, clock=FakeClock())
    assert p.state == {}
    assert path.exists()
    p.note_words("a.example", 3_000)
    p.save(path)
    assert Pacer.load(path, clock=FakeClock()).domain("a.example").last_words == 3_000


def test_one_unreadable_entry_does_not_throw_away_the_sites_that_were_paced(tmp_path):
    """Dropping the whole ledger because one entry is garbled puts the next ask to *every* site out
    with no wait at all, which is the one thing the ledger exists to prevent."""
    path = tmp_path / "pacing.json"
    path.write_text(
        '{"good.example": {"domain": "good.example", "requests": 9, "last_words": 3000, '
        '"first_seen": 1.0, "last_request_at": 2.0, "next_allowed_at": 3.0}, '
        '"bad.example": {"domain": "bad.example", "requests": "lots"}}'
    )
    p = Pacer.load(path, clock=FakeClock())
    assert p.domain("good.example").requests == 9
    assert "bad.example" not in p.state
    assert path.exists()


def test_owed_peeks_and_moves_nothing():
    """The bulk download waits on whichever of several hosts is owed longest before it knows which
    one will serve, so it has to be able to ask without claiming."""
    pace = Pacer(clock=FakeClock())
    assert pace.owed("never.example") == 0
    assert "never.example" not in pace.state, "a peek does not invent a domain nobody asked"

    pace.note_words("one.example", 3_000)
    pace.settle("one.example")
    before = pace.domain("one.example").next_allowed_at
    owed = pace.owed("one.example")
    assert 0 < owed <= PACE.gap_s(3_000) * PACE.band_high
    assert pace.domain("one.example").next_allowed_at == before


def test_only_the_host_that_answered_is_charged_a_gap():
    """A chapter list and a download file, and the file comes from one of several hosts. The one that
    never served a byte must not carry a wait it never earned."""
    clock = FakeClock()
    pace = Pacer(clock=clock)
    candidates = ("toc.example", "cdn.example")
    for host in candidates:
        pace.note_words(host, 3_000)

    wait = max((pace.owed(host) for host in candidates), default=0.0)
    assert wait == 0, "a site nobody has asked is owed nothing"
    clock.advance(wait)
    pace.settle("toc.example")

    assert pace.domain("cdn.example").requests == 0 and pace.domain("cdn.example").next_allowed_at == 0
    assert pace.domain("toc.example").requests == 1
    assert pace.owed("toc.example") > 0, "the file it did serve is charged"


def test_the_pace_report_names_the_host_that_was_asked():
    """A visit that walked one site must not report another one's schedule."""
    from app.scrape_contract import pacing_for

    def ask(pace: Pacer, host: str) -> None:
        pace.reserve(host)
        pace.record_sent(host)

    pace = Pacer()
    ask(pace, "leftover.example")
    ask(pace, "leftover.example")
    ask(pace, "book.example")

    state = pacing_for(pace, "https://book.example/read/1.html", {"book.example"})
    assert state["domain"] == "book.example", state
    assert state["requests"] == 1, state
    assert state["asked_hosts"] == ["book.example"], "the report says who was asked, not who is remembered"

    single = Pacer(politeness=PACE)
    ask(single, "only.example")
    assert pacing_for(single, "https://elsewhere.example/", set())["domain"] == "only.example"

    blank = pacing_for(pace, "https://nowhere.example/", set())
    assert blank == {"asked_hosts": []}, "nothing was asked and two domains are known: say so, guess nothing"


def test_two_loops_are_never_told_go_now_for_the_same_site():
    """Split wait-then-count, both loops read a free slot and both fetch. One step, or double rate."""
    from app.scrape_contract import polite_request

    pacer = Pacer(clock=FakeClock())
    slept: list[float] = []
    for _ in range(6):
        polite_request(pacer, "one.example", slept.append)
    assert len(slept) == 5, "the first request to a domain goes at once, the rest queue behind it"
    assert all(w > 0 for w in slept), f"a loop was told to go immediately twice: {slept}"

    other = Pacer(clock=FakeClock())
    polite_request(other, "two.example", slept.append)
    assert pacer.domain("one.example").requests == 6 and other.domain("two.example").requests == 1
