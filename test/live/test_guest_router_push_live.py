"""Does a router exception the app pushed ever get **lost**?"""

from __future__ import annotations

import json
import os
import sqlite3
import time

import pytest

from app import scrape_contract
from app.env import Config
from app.vm_client import VMClient
from test.live.live_provider import VM_READ_S

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(os.environ.get("ARMARIUM_LIVE") != "1", reason="set ARMARIUM_LIVE=1 to drive the real guest"),
]

PROBE_HOST = "router.invalid.test"
PROBE_ADDR = "203.0.113.7"
TRIALS = 4


def _digests(vm: VMClient) -> tuple[str, str]:
    """`(digest of the file the app pushed, digest of the ruleset)` — the two facts, kept apart."""
    health = vm.healthz()
    pushed = str((health.get("agents") or {}).get("router_sha256") or "").strip().lower()
    return pushed, scrape_contract.installed_router_sha(health)


def test_a_burst_of_router_push_ends_on_the_router_that_was_pushed_last(tmp_path):
    cfg = Config.from_env()
    if not cfg.vm_ip:
        pytest.skip("ARMARIUM_VM_IP is not set")
    vm = VMClient(cfg.vm_ip, cfg.vm_port or cfg.port, cfg.submit_token, timeout=VM_READ_S)
    try:
        vm.healthz()
    except Exception as e:
        pytest.skip(f"no scraper VM answering on {vm.base}: {e}")

    if not os.path.exists(cfg.db_path):
        pytest.skip(f"{cfg.db_path} does not exist: the provider settings live there, and this test must not create it")
    # Read-only, like live_provider: this test only reads the provider row, and a read-write
    # open (WAL pragma) fails for anyone but the uid that owns the store.
    try:
        con = sqlite3.connect(f"file:{cfg.db_path}?mode=ro", uri=True)
        try:
            row = con.execute("select value_json from settings where key = 'provider'").fetchone()
        finally:
            con.close()
    except sqlite3.Error as e:
        pytest.skip(f"cannot read the provider row from {cfg.db_path}: {e}")
    provider = json.loads(row[0]) if row else {}
    from app.agent_dispatch import router_exception

    try:
        host, addrs, port = router_exception(dict(provider or {}))
    except Exception as e:
        pytest.skip(f"the app has no router configured to restore afterwards: {e}")
    real = scrape_contract.router_sha256(host, addrs, port)
    probe = scrape_contract.router_sha256(PROBE_HOST, [PROBE_ADDR], port)
    assert real != probe

    def settled(want: str, limit_s: float = 12.0) -> bool:
        """Wait for the **ruleset** to say `want` — never for the push's own reply."""
        deadline = time.monotonic() + limit_s
        while time.monotonic() < deadline:
            if _digests(vm)[1] == want:
                return True
            time.sleep(0.05)
        return False

    lost: list[str] = []
    try:
        for trial in range(TRIALS):
            for want, args in (
                (real, (host, addrs, port)),
                (probe, (PROBE_HOST, [PROBE_ADDR], port)),
                (real, (host, addrs, port)),
            ):
                vm.push_router(args[0], args[1], args[2], note=f"live race, trial {trial}")
                if not settled(want):
                    seen = _digests(vm)[1][:12] or "nothing"
                    lost.append(f"trial {trial}: ruleset stayed on {seen}, wanted {want[:12]}")
    finally:
        vm.push_router(host, addrs, port, note="restored by test/live/test_guest_router_push_live.py")
        settled(real)

    assert not lost, "router pushes were lost: " + "; ".join(lost)
    pushed, installed = _digests(vm)
    assert installed == real and pushed == real, (
        f"the guest ends this test disagreeing with itself: file {pushed[:12]}, ruleset {installed[:12]}"
    )
