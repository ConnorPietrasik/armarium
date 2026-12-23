"""compose.yaml's timing contract, checked statically (no docker in the gate).

A rebuild must be marked healthy promptly, not after retries x interval of `starting`, and a
recreate must not burn the worker's 180s stop window on the listeners. The healthcheck anchor
probes fast during the start period and keeps the one-minute steady state, and the 180s grace
lives on the worker alone.
"""

from __future__ import annotations

from pathlib import Path

COMPOSE = Path(__file__).resolve().parent.parent.parent / "compose.yaml"


def _text() -> str:
    return COMPOSE.read_text(encoding="utf-8")


def _block(text: str, start: str, end: str) -> str:
    return text[text.index(start) : text.index(end, text.index(start))]


def _service(text: str, name: str) -> str:
    return _block(text, f"  {name}:", "\n  armarium-" if name != "armarium-worker" else "\nnetworks:")


def test_start_period_probes_fast_and_steady_state_stays_one_minute():
    healthcheck = _block(_text(), "x-healthcheck:", "x-app:")
    assert "interval: 1m" in healthcheck
    assert "start_period: 1m" in healthcheck
    assert "start_interval: 10s" in healthcheck
    assert "retries: 3" in healthcheck


def test_stop_grace_180s_is_worker_only():
    text = _text()
    assert text.count("stop_grace_period: 180s") == 1
    assert "stop_grace_period: 180s" in _service(text, "armarium-worker")
    # The shared anchor must not re-impose it on every service.
    assert "stop_grace_period" not in _block(text, "x-app:", "\nservices:")
    for listener in ("armarium-ui", "armarium-submit"):
        assert "stop_grace_period: 30s" in _service(text, listener)
