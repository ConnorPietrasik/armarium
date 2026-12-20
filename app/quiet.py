"""The dark period: hours a site is not asked, because a site asked at the same hour of every day
of the year is telling on itself.

Per host, and drawn from the host and the date rather than stored, so two scrape loops and a guest
rebuild agree about it without talking to each other.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, fields
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

HOUR = 3600.0

DEFAULT_START = "09:00"
DEFAULT_TZ = "America/Los_Angeles"
DEFAULT_MEAN_S = 9.0 * HOUR
DEFAULT_SPREAD_S = 1.0 * HOUR
DEFAULT_OPEN_JITTER_S = 1.0 * HOUR

# Bounds on the three drawn numbers. Mean and spread stay under a day so no window outlasts the two
# days `span` looks at, and the opening stays within a day of the date it is drawn for.
_BOUNDS = {"mean_s": (60.0, 11.0 * HOUR), "spread_s": (0.0, 11.0 * HOUR), "open_jitter_s": (0.0, 12.0 * HOUR)}


@dataclass(frozen=True)
class QuietWindow:
    """When a site is dark: an opening hour in `tz`, and a length long enough to shape the day.

    `spread_s` and `open_jitter_s` are half-widths, so the default window runs eight to ten hours
    opening around 09:00 — an opening at a fixed hour is a schedule, and a schedule is what a scraper
    looks like. Both draws are seeded on the host and the date, so nothing is stored.
    """

    enabled: bool = True
    start: str = DEFAULT_START
    tz: str = DEFAULT_TZ
    mean_s: float = DEFAULT_MEAN_S
    spread_s: float = DEFAULT_SPREAD_S
    open_jitter_s: float = DEFAULT_OPEN_JITTER_S

    @classmethod
    def from_settings(cls, raw: object) -> QuietWindow:
        """The stored window, or the default for anything missing or out of bounds.

        A settings row is operator-typed JSON read on every single ask, so a bad value degrades into
        a working window rather than raising inside the scrape loop; `rejected` is what tells the
        operator their value was not the one used.
        """
        d = raw if isinstance(raw, dict) else {}
        enabled = d.get("enabled")
        return cls(
            enabled=enabled if isinstance(enabled, bool) else True,
            start=_hhmm(d.get("start"), DEFAULT_START),
            tz=str(d.get("tz") or DEFAULT_TZ),
            mean_s=_seconds(d.get("mean_s"), DEFAULT_MEAN_S, "mean_s"),
            spread_s=_seconds(d.get("spread_s"), DEFAULT_SPREAD_S, "spread_s"),
            open_jitter_s=_seconds(d.get("open_jitter_s"), DEFAULT_OPEN_JITTER_S, "open_jitter_s"),
        )

    # --- the window --------------------------------------------------------

    def span(self, host: str, ts: float) -> tuple[float, float]:
        """The window in force at `ts`: today's once it has opened, otherwise yesterday's, so a
        window opening in the evening still has no hole at midnight."""
        today = datetime.fromtimestamp(ts, _zone(self.tz)).date()
        for day in (today, today - timedelta(days=1)):
            opened, closes = self.draw(host, day)
            if opened <= ts:
                return opened, closes
        return ts, ts

    def draw(self, host: str, day: date) -> tuple[float, float]:
        """(opens, closes) for one local date, drawn from the host and the date and nothing else."""
        rng = random.Random(f"quiet:{host}:{day.isoformat()}")
        hour, minute = _hh_parts(self.start)
        opened = datetime(day.year, day.month, day.day, hour, minute, tzinfo=_zone(self.tz)).timestamp()
        opened += rng.uniform(-self.open_jitter_s, self.open_jitter_s)
        length = max(0.0, self.mean_s + rng.uniform(-self.spread_s, self.spread_s))
        return opened, opened + length

    def dark_until(self, host: str, ts: float) -> float:
        """When this site's window ends, or 0.0 when the clock is outside it."""
        if not self.enabled:
            return 0.0
        closes = self.span(host, ts)[1]
        return closes if ts < closes else 0.0

    def wait_s(self, host: str, ts: float) -> float:
        """How much longer the site is dark, claiming nothing. 0.0 when it is not.

        Decided here rather than by subtracting from `dark_until`: that returns 0.0 to mean "not
        dark", and arithmetic on a sentinel is how a timestamp before 1970 comes back as a wait.
        """
        if not self.enabled:
            return 0.0
        closes = self.span(host, ts)[1]
        return closes - ts if ts < closes else 0.0

    def label(self, ts: float) -> str:
        """A close in the window's own zone, which is not necessarily the operator's."""
        return datetime.fromtimestamp(ts, _zone(self.tz)).strftime("%H:%M %Z")


#: What a caller with no opinion gets: no window at all, so an existing call site keeps its meaning.
OFF = QuietWindow(enabled=False)

_NAMES = {f.name for f in fields(QuietWindow)}


def _hhmm(value: object, default: str) -> str:
    parts = str(value or "").strip().split(":")
    if len(parts) == 2 and all(p.isdigit() for p in parts) and 0 <= int(parts[0]) < 24 and 0 <= int(parts[1]) < 60:
        return f"{int(parts[0]):02d}:{int(parts[1]):02d}"
    return default


def _hh_parts(value: str) -> tuple[int, int]:
    hour, minute = value.split(":")
    return int(hour), int(minute)


def _as_float(value: object) -> float | None:
    try:
        return float(value)  # type: ignore[arg-type]
    except TypeError, ValueError, OverflowError:
        return None


def _seconds(value: object, default: float, name: str) -> float:
    low, high = _BOUNDS[name]
    got = _as_float(value)
    if got is None or not math.isfinite(got) or not low <= got <= high:
        return default
    return got


def rejected(raw: object) -> list[str]:
    """What in a window an operator asked for would not be used, so they are told rather than
    quietly handed the default.

    `from_settings` has to fall back rather than raise — it runs on every ask — but a fallback the
    operator cannot see is how a quiet window ends up eight hours off the wrong window.
    """
    if not isinstance(raw, dict):
        return [f"{raw!r} is not a window: it has to be an object"]
    bad = [f"{name!r} is not part of a quiet window" for name in sorted(set(raw) - _NAMES)]
    if "enabled" in raw and not isinstance(raw["enabled"], bool):
        bad.append(f"enabled {raw['enabled']!r} is not true or false")
    if "start" in raw and not _hhmm(raw["start"], ""):
        bad.append(f"start {raw['start']!r} is not HH:MM")
    if "tz" in raw:
        try:
            ZoneInfo(str(raw["tz"]))
        except Exception:  # ZoneInfoNotFoundError, plus whatever a broken tzdata raises
            bad.append(f"tz {raw['tz']!r} is not a timezone this box has")
    for name, (low, high) in _BOUNDS.items():
        if name not in raw:
            continue
        value = raw[name]
        got = None if isinstance(value, bool) or not isinstance(value, (int, float)) else _as_float(value)
        if got is None or not math.isfinite(got):
            bad.append(f"{name} {value!r} is not a number of seconds")
        elif not low <= got <= high:
            bad.append(f"{name} {value!r} is outside {low:g}..{high:g} seconds, so the default is used")
    if _seconds(raw.get("spread_s"), DEFAULT_SPREAD_S, "spread_s") >= _seconds(raw.get("mean_s"), DEFAULT_MEAN_S, "mean_s"):
        bad.append("spread_s has to be under mean_s, or some windows are drawn with no length at all")
    return bad


def _zone(name: str):
    """The named zone, falling back to the default's and then to UTC.

    A misspelled timezone should cost the operator their intent and nothing more: the alternative
    is a bad setting taking the scrape loop down at the moment it is about to make an ask.
    """
    for candidate in (name, DEFAULT_TZ):
        try:
            return ZoneInfo(candidate)
        except Exception:  # ZoneInfoNotFoundError, plus whatever a broken tzdata raises
            continue
    return UTC
