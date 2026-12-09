"""Does a router exception the app pushed ever get **lost**?

Live only. This is the test that exists because a bug was invisible to every offline gate: a booted
guest, two pushes about a fifth of a second apart, and the second one never reached the ruleset.

`/guest/router` answers when the intent file is written. The ruleset is installed afterwards by a
root-run unit that a `path` unit wakes, and that unit used to end by deleting *every* reload request
in the directory — including the one the second push had just left. So the box kept the first router,
the file held the second, `agents.router_sha256` disagreed with `firewall.egress.router_sha256` for
the rest of the boot, and nothing intended to fix it because the app had made the push and believed
it. Measured on a live guest on 2026-12-09: two of four sequences ended on the wrong router. The fix
in `deploy/guest/guest/armarium-nftables.sh` converges (re-read the file, keep the request that names
a decision still outstanding, re-run while there is budget, leave it armed when there is none) and
lost nought of eight.

Nothing here can be stubbed faithfully. `test/mocks/vm_stub.py` models the delay between intent and
ruleset (`router_lag_s`) so the *app's* waiting is proved offline, but the race is between two
activations of a root-run unit inside the box, and a mock that reproduced it would have to be the
unit. This file is the cheapest thing that can be the unit's replacement, and it is deliberately the
last thing `make test-live` does rather than something that runs on a laptop.

The second router is a TEST-NET address (RFC 5737: reserved, unroutable), the exception is scoped to
the agent's own uid and one port, and the real decision is restored in a `finally` — the guest must
end this file with the hole the app actually wants open, whatever the assertions did on the way.
"""

from __future__ import annotations

import os
import time

import pytest

from app import scrape_contract
from app.db import DB
from app.env import Config
from app.vm_client import VMClient

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("ARMARIUM_LIVE") != "1", reason="set ARMARIUM_LIVE=1 to drive the real guest"
    ),
]

#: Unroutable by reservation, so the temporary exception opens nothing a process could use.
PROBE_HOST = "router.invalid.test"
PROBE_ADDR = "203.0.113.7"
#: The bug reproduced on two of four attempts, so three is not a test and thirty is a night. Four
#: catches a regression without making `make test-live` a firewall benchmark.
TRIALS = 4


def _digests(vm: VMClient) -> tuple[str, str]:
    """`(digest of the file the app pushed, digest of the ruleset)` — the two facts, kept apart.

    The first is intent written by the same request that wakes the installer; the second is written by
    the root-run installer out of what `nft` accepted. Everything this file tests is the difference.
    """
    health = vm.healthz()
    pushed = str((health.get("agents") or {}).get("router_sha256") or "").strip().lower()
    return pushed, scrape_contract.installed_router_sha(health)


def test_a_burst_of_router_push_ends_on_the_router_that_was_pushed_last(tmp_path):
    cfg = Config.from_env()
    if not cfg.vm_ip:
        pytest.skip("ARMARIUM_VM_IP is not set")
    vm = VMClient(cfg.vm_ip, cfg.vm_port or cfg.port, cfg.submit_token, timeout=8.0)
    try:
        vm.healthz()
    except Exception as e:  # a live test may skip on an absent box; nothing here catches a real fault
        pytest.skip(f"no scraper VM answering on {vm.base}: {e}")

    if not os.path.exists(cfg.db_path):
        pytest.skip(f"{cfg.db_path} does not exist: the provider settings live there, and this test must not create it")
    db = DB.open(cfg.db_path)
    from app.agent_dispatch import router_exception

    try:
        host, addrs, port = router_exception(dict(db.setting("provider") or {}))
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
            # A, B, A: the second push is the one the old unit swallowed, and the third is what the
            # ruleset must end on — a lost push is only visible as the *last* one not landing.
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
