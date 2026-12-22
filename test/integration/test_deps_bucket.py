"""deploy/deps_bucket.sh: the one place the deps age floor is validated and bucketed.

Both `make image` and `deploy/update.sh` call it, so its contract is the contract:
digits only, positive, leading zeros fine, and the bucket is epoch // (days * 86400).
"""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent.parent
HELPER = REPO / "deploy" / "deps_bucket.sh"


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["sh", str(HELPER), *args], capture_output=True, text=True, check=False)


@pytest.mark.parametrize(
    "days,expected", [("7", 7), ("07", 7), ("007", 7), ("0000000007", 7), ("14", 14), ("1", 1), ("999999999", 999999999)]
)
def test_valid_days_print_the_epoch_bucket(days: str, expected: int):
    before = int(time.time()) // (expected * 86400)
    proc = _run(days)
    after = int(time.time()) // (expected * 86400)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert int(proc.stdout.strip()) in {before, after}


@pytest.mark.parametrize("bad", ["", "+7", "0", "00", "000", "7.0", "abc", "-1", " 7", "7 ", "7x", "1000000000", "999999999999999999999"])
def test_invalid_days_are_exit_2(bad: str):
    proc = _run(bad)
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "must be a positive integer" in proc.stderr


def test_wrong_argument_count_is_exit_2():
    assert _run().returncode == 2
    assert _run("7", "14").returncode == 2
