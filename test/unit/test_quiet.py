"""The dark period: when a site may not be asked, and what the draws look like."""

from __future__ import annotations

import datetime as dt
import statistics
from zoneinfo import ZoneInfo

from app.quiet import HOUR, OFF, QuietWindow, _zone, rejected

TZ = ZoneInfo("America/Los_Angeles")
HOST = "site.example"


def _at(year: int, month: int, day: int, hour: int, minute: int = 0) -> float:
    return dt.datetime(year, month, day, hour, minute, tzinfo=TZ).timestamp()


def _draws(q: QuietWindow, host: str, count: int) -> list[tuple[float, float]]:
    day = dt.date(2026, 3, 1)
    return [q.draw(host, day + dt.timedelta(days=i)) for i in range(count)]


def _arcs(minutes: set[int]) -> int:
    """How many unbroken runs a set of minutes-of-the-day makes on a clock that wraps."""
    return sum(1 for m in minutes if (m - 1) % 1440 not in minutes)


def test_the_drawn_window_is_eight_to_ten_hours_round_a_nine_hour_mean():
    """The spread matters as much as the mean: nine hours every day is a schedule, and a
    schedule is what a scraper looks like."""
    lengths = [(c - o) / HOUR for o, c in _draws(QuietWindow(), HOST, 400)]
    assert all(8.0 <= n <= 10.0 for n in lengths), f"out of band: {min(lengths)}..{max(lengths)}"
    assert abs(statistics.mean(lengths) - 9.0) < 0.1, statistics.mean(lengths)


def test_the_opening_moves_too():
    """A window that opens at 09:00 every day keeps the tell while looking like it has jitter."""
    opens = []
    for o, _ in _draws(QuietWindow(), HOST, 400):
        local = dt.datetime.fromtimestamp(o, TZ)
        opens.append(local.hour + local.minute / 60)
    assert all(8.0 <= h <= 10.0 for h in opens), f"out of band: {min(opens)}..{max(opens)}"
    assert abs(statistics.mean(opens) - 9.0) < 0.1, statistics.mean(opens)


def test_a_window_is_the_same_on_every_box_and_after_a_restart():
    """Seeded on the host and the date, so nothing about it is stored and two scrape loops on two
    boxes agree about when a site goes dark without talking to each other."""
    day = dt.date(2026, 3, 15)
    first = QuietWindow()
    assert first.draw(HOST, day) == QuietWindow.from_settings(None).draw(HOST, day)
    assert first.draw(HOST, day) == QuietWindow.from_settings(first.__dict__).draw(HOST, day)


def test_one_hosts_window_is_not_another_hosts():
    mine, theirs = _draws(QuietWindow(), HOST, 60), _draws(QuietWindow(), "other.example", 60)
    assert sum(1 for a, b in zip(mine, theirs, strict=True) if a != b) > 50


def test_darkness_is_a_band_and_not_the_whole_day():
    q = QuietWindow(open_jitter_s=0.0)
    opened, closes = q.draw(HOST, dt.date(2026, 3, 15))
    assert q.wait_s(HOST, opened) == closes - opened
    assert q.dark_until(HOST, (opened + closes) / 2) == closes
    assert q.dark_until(HOST, closes) == 0.0, "the moment it closes it is not dark"
    assert q.dark_until(HOST, closes + 3600) == 0.0
    assert q.dark_until(HOST, _at(2026, 3, 15, 1)) == 0.0, "before the opening it is not dark yet"


def test_the_widest_window_the_settings_allow_still_draws_a_window_of_one_day():
    """`span` looks at today and yesterday, so a window longer than a day, or an opening drawn a day
    away from its date, would resolve to a draw nobody asked for."""
    q = QuietWindow.from_settings({"mean_s": 11 * HOUR, "spread_s": 11 * HOUR, "open_jitter_s": 12 * HOUR})
    for i in range(90):
        day = dt.date(2026, 1, 1) + dt.timedelta(days=i)
        opened, closes = q.draw(HOST, day)
        assert closes - opened < 86400, (day, closes - opened)
        assert abs(opened - _at(day.year, day.month, day.day, 9)) <= 12 * 3600


def test_a_window_opening_in_the_evening_has_no_hole_at_midnight():
    q = QuietWindow(start="22:00", open_jitter_s=0.0, mean_s=8 * HOUR, spread_s=0.0)
    midnight = _at(2026, 3, 16, 0, 30)
    assert q.dark_until(HOST, midnight) > midnight, "yesterday's window is still running"
    day = _at(2026, 3, 15, 0)
    dark = {m for m in range(1440) if q.dark_until(HOST, day + m * 60) > 0}
    assert _arcs(set(range(1440)) - dark) == 1, "the hours we do scrape are one unbroken block"


def test_disabled_is_no_window_at_all():
    q = QuietWindow(enabled=False)
    opened, _ = q.draw(HOST, dt.date(2026, 3, 15))
    assert q.dark_until(HOST, opened + 1) == 0.0
    assert q.wait_s(HOST, opened + 1) == 0.0


def test_off_is_the_neutral_value_a_caller_with_no_opinion_gets():
    assert OFF.enabled is False
    assert OFF.dark_until(HOST, _at(2026, 3, 15, 4)) == 0.0


def test_wait_is_zero_exactly_when_the_site_is_not_dark():
    """`dark_until` returns 0.0 to mean "not dark". A wait computed by subtracting from that
    sentinel turns a timestamp before 1970 into a nine-hour wait."""
    q = QuietWindow()
    for ts in (0.0, 1000.0, -89286.0, 1e9):
        dark = q.dark_until(HOST, ts)
        assert bool(dark) == (ts < q.span(HOST, ts)[1]), ts
        assert (q.wait_s(HOST, ts) > 0) == (dark != 0.0), ts


def test_the_default_is_nine_hours_from_nine_in_the_pacific():
    """What the operator gets before they have said anything."""
    q = QuietWindow.from_settings(None)
    assert (q.enabled, q.start, q.tz) == (True, "09:00", "America/Los_Angeles")
    assert (q.mean_s, q.spread_s, q.open_jitter_s) == (9 * HOUR, HOUR, HOUR)


def test_the_window_follows_pacific_rather_than_utc():
    """9am Pacific in July is 16:00 UTC. A window pinned to UTC would open at 9am UTC and land in
    the site's afternoon, which is the opposite of the point."""
    q = QuietWindow(open_jitter_s=0.0)
    for month in (1, 7):
        opened = q.draw(HOST, dt.date(2026, month, 15))[0]
        assert dt.datetime.fromtimestamp(opened, TZ).strftime("%H:%M") == "09:00"
    assert int(q.draw(HOST, dt.date(2026, 7, 15))[0]) % 86400 == 16 * 3600, "and the utc hour moves"


def test_a_bad_setting_degrades_to_a_working_window_rather_than_raising():
    """`from_settings` runs on every single ask, so it cannot be the thing a typo breaks."""
    q = QuietWindow.from_settings({"start": "4pm", "tz": "Mars/Olympus", "mean_s": "seven", "enabled": "yes"})
    assert q.start == "09:00" and q.mean_s == 9 * HOUR
    assert QuietWindow.from_settings({"mean_s": 10**400}).mean_s == 9 * HOUR, (
        "a number too big for a float is still a bad value, not a crash"
    )
    # The zone the operator typed is kept and resolved where it is used, so saving the setting
    # back out does not quietly rewrite it.
    assert q.tz == "Mars/Olympus" and _zone(q.tz).key == "America/Los_Angeles"
    assert QuietWindow.from_settings("not a dict").mean_s == 9 * HOUR


def test_only_a_boolean_is_an_opinion_about_enabled():
    """`"no"` is not off and `null` is not on; both fall back, and both are reported."""
    assert QuietWindow.from_settings({"enabled": "no"}).enabled is True
    assert QuietWindow.from_settings({"enabled": None}).enabled is True
    assert QuietWindow.from_settings({"enabled": False}).enabled is False
    assert rejected({"enabled": "no"}) and rejected({"enabled": None})


def test_an_unknown_zone_costs_the_operator_their_intent_and_no_more():
    assert _zone("Mars/Olympus").key == "America/Los_Angeles"
    assert _zone("UTC").key == "UTC"


def test_the_operator_is_told_what_would_not_be_used():
    """A silent fallback is how a quiet window ends up eight hours off the wrong window."""
    assert rejected({}) == []
    assert rejected({"start": "09:00", "tz": "America/Los_Angeles", "mean_s": 32400.0}) == []
    bad = rejected({"start": "4pm", "tz": "Mars/Olympus", "mean_s": "seven"})
    assert len(bad) == 3
    assert any("start" in b for b in bad) and any("tz" in b for b in bad) and any("mean_s" in b for b in bad)

    assert rejected("not a dict") and rejected(None), "a window is an object, not a value"
    assert rejected({"hours": 3}) and "hours" in rejected({"hours": 3})[0], "a misspelling is not a setting"
    assert rejected({"mean_s": 30}), "below the floor, so the default is what runs"
    assert rejected({"mean_s": 40 * 3600}), "above the ceiling, same"
    assert rejected({"mean_s": 10**400}), "and a number too big for a float is not a number of seconds"
    assert rejected({"spread_s": 9 * 3600}), "equal to the mean: some windows would be drawn with no length"
    assert rejected({"mean_s": 60}), "under the default spread: same, all the way down"
