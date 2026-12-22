"""The Makefile `image`/`update` deps-age resolution, run for real against a stub docker.

`make image` must resolve ARMARIUM_DEPS_MAX_AGE_DAYS as command line > .env > shell
environment > 7. `make -e` does not change that: it only overrides makefile assignments, of
which there are none for this variable, so .env still beats the shell. `make update` forwards
only a command-line value to deploy/update.sh as --deps-max-age; a `make -e` or .env value is
left for deploy/update.sh to read itself. The stub docker records the bucket it was called
with, so a test can tell which source won.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent


def _bucket(days: int) -> int:
    return int(time.time()) // (days * 86400)


def _scratch(tmp_path: Path, *, deps_age_env: str | None) -> tuple[Path, Path]:
    """A checkout holding only the Makefile, deps_bucket.sh and a stub docker."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    bucket_log = tmp_path / "deps-bucket.log"
    (bin_dir / "docker").write_text(
        f"""#!/bin/sh
printf '%s\\n' "${{ARMARIUM_DEPS_BUCKET:-}}" >> {bucket_log}
""",
        encoding="utf-8",
    )
    (bin_dir / "docker").chmod(0o755)
    shutil.copy(REPO / "Makefile", tmp_path / "Makefile")
    (tmp_path / "deploy").mkdir()
    shutil.copy(REPO / "deploy" / "deps_bucket.sh", tmp_path / "deploy" / "deps_bucket.sh")
    env = "ARMARIUM_IMAGE_TAG=abc123\nARMARIUM_EDGE_KEY=xyz\n"
    if deps_age_env is not None:
        env += f"ARMARIUM_DEPS_MAX_AGE_DAYS={deps_age_env}\n"
    (tmp_path / ".env").write_text(env, encoding="utf-8")
    return tmp_path, bucket_log


def _run_make(tmp_path: Path, args: list[str], *, deps_age: str | None = None) -> subprocess.CompletedProcess:
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"}
    env.pop("ARMARIUM_DEPS_MAX_AGE_DAYS", None)
    if deps_age is not None:
        env["ARMARIUM_DEPS_MAX_AGE_DAYS"] = deps_age
    return subprocess.run(
        ["make", *args],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def _buckets(bucket_log: Path) -> list[int]:
    return [int(line) for line in bucket_log.read_text(encoding="utf-8").splitlines() if line]


def test_image_env_beats_shell_environment(tmp_path):
    _, bucket_log = _scratch(tmp_path, deps_age_env="14")
    before = _bucket(14)
    proc = _run_make(tmp_path, ["image"], deps_age="7")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _buckets(bucket_log)[0] in {before, _bucket(14)}
    assert _buckets(bucket_log)[0] != _bucket(7)


def test_image_make_e_does_not_beat_env(tmp_path):
    """`make -e` only overrides makefile assignments (there are none here), so .env still wins."""
    _, bucket_log = _scratch(tmp_path, deps_age_env="14")
    before = _bucket(14)
    proc = _run_make(tmp_path, ["-e", "image"], deps_age="3")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _buckets(bucket_log)[0] in {before, _bucket(14)}


def test_image_make_e_uses_shell_when_env_is_silent(tmp_path):
    _, bucket_log = _scratch(tmp_path, deps_age_env=None)
    before = _bucket(3)
    proc = _run_make(tmp_path, ["-e", "image"], deps_age="3")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _buckets(bucket_log)[0] in {before, _bucket(3)}


def test_image_command_line_beats_env(tmp_path):
    _, bucket_log = _scratch(tmp_path, deps_age_env="14")
    before = _bucket(21)
    proc = _run_make(tmp_path, ["image", "ARMARIUM_DEPS_MAX_AGE_DAYS=21"])
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _buckets(bucket_log)[0] in {before, _bucket(21)}


def test_image_shell_environment_when_env_is_silent(tmp_path):
    _, bucket_log = _scratch(tmp_path, deps_age_env=None)
    before = _bucket(3)
    proc = _run_make(tmp_path, ["image"], deps_age="3")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _buckets(bucket_log)[0] in {before, _bucket(3)}


def test_image_defaults_to_seven_days(tmp_path):
    _, bucket_log = _scratch(tmp_path, deps_age_env=None)
    before = _bucket(7)
    proc = _run_make(tmp_path, ["image"])
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _buckets(bucket_log)[0] in {before, _bucket(7)}


def test_update_forwards_command_line(tmp_path):
    _scratch(tmp_path, deps_age_env="14")
    proc = _run_make(tmp_path, ["-n", "update", "ARMARIUM_DEPS_MAX_AGE_DAYS=3"])
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "--deps-max-age 3" in proc.stdout


def test_update_make_e_is_not_forwarded(tmp_path):
    """Like `image`, `make -e` is still shell environment here; deploy/update.sh reads the
    inherited value (or .env) itself, so make must not forward it."""
    _scratch(tmp_path, deps_age_env="14")
    proc = _run_make(tmp_path, ["-n", "-e", "update"], deps_age="3")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "--deps-max-age" not in proc.stdout


def test_update_does_not_forward_env_file_value(tmp_path):
    """An .env value is read by deploy/update.sh itself; make must not double-forward it."""
    _scratch(tmp_path, deps_age_env="14")
    proc = _run_make(tmp_path, ["-n", "update"])
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "--deps-max-age" not in proc.stdout
