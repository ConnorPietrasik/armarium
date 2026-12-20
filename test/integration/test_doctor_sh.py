"""deploy/doctor.sh's edge probe, run for real — against a fake python and curl.

The python stub exits 0 for `app.doctor`, so the only thing under test is which
/healthz the shell half probes: the compose/app default (8790) when
ARMARIUM_PORT is unset, and no probe at all for an explicit 0.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent
DOCTOR = REPO / "deploy" / "doctor.sh"


def _run(tmp_path: Path, *, port: str | None) -> tuple[subprocess.CompletedProcess, list[str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl_log = tmp_path / "curl.log"
    (bin_dir / "curl").write_text(
        f"#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" >> {curl_log}\nexit 0\n",
        encoding="utf-8",
    )
    (bin_dir / "fakepy").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    for name in ("curl", "fakepy"):
        (bin_dir / name).chmod(0o755)

    repo = tmp_path / "repo"
    (repo / "deploy").mkdir(parents=True)
    shutil.copy(DOCTOR, repo / "deploy" / "doctor.sh")
    env = {k: v for k, v in os.environ.items() if not k.startswith("ARMARIUM_")}
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["PYTHON"] = str(bin_dir / "fakepy")
    if port is not None:
        env["ARMARIUM_PORT"] = port
    proc = subprocess.run(
        ["bash", str(repo / "deploy" / "doctor.sh")],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    curl_calls = curl_log.read_text(encoding="utf-8").splitlines() if curl_log.is_file() else []
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return proc, curl_calls


def test_edge_probe_defaults_to_8790_without_armarium_port(tmp_path: Path):
    proc, curl_calls = _run(tmp_path, port=None)
    assert curl_calls == ["-fsS -m 5 http://127.0.0.1:8790/healthz"], curl_calls
    assert "edge probe ok" in proc.stdout


def test_edge_probe_skipped_for_an_explicit_zero_port(tmp_path: Path):
    _, curl_calls = _run(tmp_path, port="0")
    assert curl_calls == [], curl_calls


def test_edge_probe_uses_an_explicit_port(tmp_path: Path):
    _, curl_calls = _run(tmp_path, port="9999")
    assert curl_calls == ["-fsS -m 5 http://127.0.0.1:9999/healthz"], curl_calls
