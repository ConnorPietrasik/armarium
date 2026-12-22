"""deploy/update.sh's judgement, run for real — against fake docker/curl/doctor.

Each scenario is a two-commit checkout (v1 = the image .env says is running, v2 = HEAD)
with stubbed deploy/doctor.sh and bin/ stubs for docker, curl and the host python. The
stubs record what update.sh asked for, so a test can tell a precondition that was skipped
from one that passed, and a build failure from a rollback.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent.parent
UPDATE = REPO / "deploy" / "update.sh"
DEPS_BUCKET = REPO / "deploy" / "deps_bucket.sh"


def _git(repo: Path, *args: str) -> str:
    out = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return out.stdout.strip()


def _doctor_stub(style: str, count_file: Path) -> str:
    """'ok' always passes, 'fail' always fails, 'first_ok' passes once then fails."""
    if style == "ok":
        return "#!/usr/bin/env bash\nexit 0\n"
    if style == "fail":
        return "#!/usr/bin/env bash\nexit 2\n"
    if style == "first_ok":
        return f"""#!/usr/bin/env bash
n=$(cat {count_file} 2>/dev/null || echo 0); n=$((n + 1)); echo $n > {count_file}
[ "$n" -eq 1 ] && exit 0
exit 2
"""
    if style == "ok_fail_warn":
        return f"""#!/usr/bin/env bash
n=$(cat {count_file} 2>/dev/null || echo 0); n=$((n + 1)); echo $n > {count_file}
case "$n" in 1) exit 0 ;; 2) exit 2 ;; *) exit 1 ;; esac
"""
    raise ValueError(style)


def _commit(repo: Path, *, message: str, doctor: str, deps_bucket: bool = True) -> str:
    (repo / "deploy").mkdir(parents=True, exist_ok=True)
    shutil.copy(UPDATE, repo / "deploy" / "update.sh")
    if deps_bucket:
        shutil.copy(DEPS_BUCKET, repo / "deploy" / "deps_bucket.sh")
    elif (repo / "deploy" / "deps_bucket.sh").exists():
        (repo / "deploy" / "deps_bucket.sh").unlink()
    doctor_path = repo / "deploy" / "doctor.sh"
    doctor_path.write_text(doctor, encoding="utf-8")
    doctor_path.chmod(0o755)
    (repo / "f").write_text(message + "\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", message)
    return _git(repo, "rev-parse", "--short", "HEAD")


@pytest.fixture
def host(tmp_path: Path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker_log = tmp_path / "docker.log"
    bucket_log = tmp_path / "deps-bucket.log"
    curl_log = tmp_path / "curl.log"
    docker_behaviour = tmp_path / "docker.behaviour"
    doctor_count = tmp_path / "doctor.count"
    docker_behaviour.write_text("ok", encoding="utf-8")

    (bin_dir / "docker").write_text(
        f"""#!/usr/bin/env bash
printf '%s\\n' "$*" >> {docker_log}
if [ "$1" = compose ] && [ "$2" = build ]; then printf '%s\\n' "${{ARMARIUM_DEPS_BUCKET:-}}" >> {bucket_log}; fi
if [ "$1" = compose ] && [ "$2" = build ] && [ "$(cat {docker_behaviour})" = build_fail ]; then
  exit 1
fi
exit 0
""",
        encoding="utf-8",
    )
    (bin_dir / "curl").write_text(
        f"#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" >> {curl_log}\nexit 0\n",
        encoding="utf-8",
    )
    (bin_dir / "fakepy").write_text(
        """#!/usr/bin/env bash
input=$(cat)
case "$input" in *agent_runs*) echo 0 ;; *) exit 0 ;; esac
""",
        encoding="utf-8",
    )
    for name in ("docker", "curl", "fakepy"):
        (bin_dir / name).chmod(0o755)

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "test")

    def run(
        *,
        v1_doctor: str,
        v2_doctor: str,
        args: tuple[str, ...] = (),
        build_fails: bool = False,
        with_previous: bool = True,
        with_port: bool = True,
        dirty: bool = False,
        queue_fails: bool = False,
        env_readonly: bool = False,
        deps_max_age_env: str | None = None,
        v1_deps_bucket: bool = True,
    ) -> dict:
        v1 = _commit(repo, message="v1", doctor=_doctor_stub(v1_doctor, doctor_count), deps_bucket=v1_deps_bucket)
        v2 = _commit(repo, message="v2", doctor=_doctor_stub(v2_doctor, doctor_count))
        if dirty:
            (repo / "f").write_text("dirty\n", encoding="utf-8")
        (repo / "db.sqlite3").touch()
        env = f"ARMARIUM_DB={repo / 'db.sqlite3'}\n"
        if with_previous:
            env += f"ARMARIUM_IMAGE_TAG={v1}\n"
        if with_port:
            env += "ARMARIUM_PORT=8790\n"
        if deps_max_age_env is not None:
            env += f"ARMARIUM_DEPS_MAX_AGE_DAYS={deps_max_age_env}\n"
        (repo / ".env").write_text(env, encoding="utf-8")
        if env_readonly:
            (repo / ".env").chmod(0o444)
        if queue_fails:
            (bin_dir / "fakepy").write_text(
                '#!/usr/bin/env bash\ninput=$(cat)\ncase "$input" in *agent_runs*) exit 1 ;; *) exit 0 ;; esac\n',
                encoding="utf-8",
            )
        docker_behaviour.write_text("build_fail" if build_fails else "ok", encoding="utf-8")
        env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "PYTHON": str(bin_dir / "fakepy")}
        # An ambient deps-age value would mask the .env/default behaviour under test.
        env.pop("ARMARIUM_DEPS_MAX_AGE_DAYS", None)
        env.pop("ARMARIUM_DEPS_BUCKET", None)
        proc = subprocess.run(
            ["bash", str(repo / "deploy" / "update.sh"), *args],
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )
        return {
            "proc": proc,
            "repo": repo,
            "v1": v1,
            "v2": v2,
            "head": _git(repo, "rev-parse", "--short", "HEAD"),
            "docker": docker_log.read_text(encoding="utf-8").splitlines() if docker_log.is_file() else [],
            "buckets": bucket_log.read_text(encoding="utf-8").splitlines() if bucket_log.is_file() else [],
            "curl": curl_log.read_text(encoding="utf-8").splitlines() if curl_log.is_file() else [],
            "doctor_calls": int(doctor_count.read_text(encoding="utf-8")) if doctor_count.is_file() else 0,
        }

    return run


def test_a_ref_to_an_older_sha_skips_the_precondition(host):
    """--ref <previous> must not be gated on the doctor of the stack it replaces."""
    out = host(v1_doctor="first_ok", v2_doctor="first_ok", args=("--ref", "HEAD~1"))
    assert out["proc"].returncode == 0, out["proc"].stdout + out["proc"].stderr
    assert out["head"] == out["v1"]
    assert out["doctor_calls"] == 1, "only the final doctor ran: the precondition was skipped"


def test_a_rollback_whose_doctor_fails_is_exit_5_not_4(host):
    """Health + heartbeat after a rollback is not verification: the doctor must pass too."""
    out = host(v1_doctor="first_ok", v2_doctor="first_ok")
    # precondition (v1 worktree) passes once, final doctor fails, rollback doctor fails too.
    assert out["proc"].returncode == 5, out["proc"].stdout + out["proc"].stderr
    assert out["head"] == out["v1"]
    assert out["doctor_calls"] == 3


def test_the_precondition_runs_the_running_images_doctor_not_the_checkouts(host):
    """HEAD already moved to v2 whose doctor fails; v1's doctor (the running image) passes."""
    out = host(v1_doctor="ok", v2_doctor="fail")
    # Precondition from v1 passes, final doctor (v2) fails, rollback to v1 verifies.
    assert out["proc"].returncode == 4, out["proc"].stdout + out["proc"].stderr
    assert out["head"] == out["v1"]


def test_a_build_failure_is_exit_2_and_leaves_the_stack_untouched(host):
    out = host(v1_doctor="ok", v2_doctor="ok", build_fails=True)
    assert out["proc"].returncode == 2, out["proc"].stdout + out["proc"].stderr
    assert out["head"] == out["v2"]
    assert not any(call.startswith("compose up") for call in out["docker"])


def test_a_build_failure_with_no_previous_image_is_exit_2_not_5(host):
    out = host(v1_doctor="ok", v2_doctor="ok", build_fails=True, with_previous=False)
    assert out["proc"].returncode == 2, out["proc"].stdout + out["proc"].stderr
    assert out["head"] == out["v2"]
    assert not any(call.startswith("compose up") for call in out["docker"])


def test_healthz_probe_defaults_to_8790_without_armarium_port(host):
    """No ARMARIUM_PORT in .env: probe the compose/app default, not port 0."""
    out = host(v1_doctor="ok", v2_doctor="ok", with_port=False)
    assert out["proc"].returncode == 0, out["proc"].stdout + out["proc"].stderr
    assert out["curl"], "wait_healthz never probed /healthz"
    assert all(":8790/healthz" in call for call in out["curl"]), out["curl"]


def test_a_rollback_whose_doctor_warns_is_exit_4(host):
    """Rollback doctor WARN (exit 1) still verifies: exit 4, and the message says WARN only."""
    out = host(v1_doctor="ok_fail_warn", v2_doctor="ok_fail_warn")
    # precondition ok, final doctor fails, rollback doctor warns only.
    assert out["proc"].returncode == 4, out["proc"].stdout + out["proc"].stderr
    assert out["head"] == out["v1"]
    assert out["doctor_calls"] == 3
    assert "WARN only" in out["proc"].stderr


def test_a_build_failure_with_a_ref_is_exit_2_and_leaves_the_stack_untouched(host):
    """--ref moves the checkout, but a failed build still leaves the running stack alone."""
    out = host(v1_doctor="ok", v2_doctor="ok", args=("--ref", "HEAD~1"), build_fails=True)
    assert out["proc"].returncode == 2, out["proc"].stdout + out["proc"].stderr
    assert out["head"] == out["v1"], "the checkout moved; only the stack is untouched"
    assert not any(call.startswith("compose up") for call in out["docker"])


def test_a_dirty_checkout_is_exit_2_not_1(host):
    """A checkout refused for a dirty tree is preflight (2), not the in-flight gate (1)."""
    out = host(v1_doctor="ok", v2_doctor="ok", args=("--ref", "HEAD~1"), dirty=True)
    assert out["proc"].returncode == 2, out["proc"].stdout + out["proc"].stderr
    assert out["head"] == out["v2"]
    assert not out["docker"]


def test_a_queue_read_failure_is_exit_2_not_1(host):
    """A queue query that fails is preflight (2), not the in-flight gate (1)."""
    out = host(v1_doctor="ok", v2_doctor="ok", queue_fails=True)
    assert out["proc"].returncode == 2, out["proc"].stdout + out["proc"].stderr
    assert out["head"] == out["v2"]
    assert not out["docker"]


def test_an_unwritable_env_is_exit_2_not_1(host):
    """Writing ARMARIUM_IMAGE_TAG before the up failing is preflight (2), before any up."""
    if os.geteuid() == 0:
        pytest.skip("root bypasses file permissions, so chmod 0444 does not make .env unwritable")
    out = host(v1_doctor="ok", v2_doctor="ok", env_readonly=True)
    assert out["proc"].returncode == 2, out["proc"].stdout + out["proc"].stderr
    assert not any(call.startswith("compose up") for call in out["docker"])


def test_ref_without_a_value_is_exit_2(host):
    out = host(v1_doctor="ok", v2_doctor="ok", args=("--ref",))
    assert out["proc"].returncode == 2, out["proc"].stdout + out["proc"].stderr
    assert out["head"] == out["v2"]
    assert not out["docker"]


def test_ref_to_a_non_commit_is_exit_2(host):
    out = host(v1_doctor="ok", v2_doctor="ok", args=("--ref", "HEAD^{tree}"))
    assert out["proc"].returncode == 2, out["proc"].stdout + out["proc"].stderr
    assert out["head"] == out["v2"]
    assert not out["docker"]


def test_ref_to_an_unknown_revision_is_exit_2(host):
    out = host(v1_doctor="ok", v2_doctor="ok", args=("--ref", "nope"))
    assert out["proc"].returncode == 2, out["proc"].stdout + out["proc"].stderr
    assert out["head"] == out["v2"]
    assert not out["docker"]


def _bucket(days: int) -> int:
    return int(time.time()) // (days * 86400)


def test_deps_max_age_flag_beats_env_for_the_build_bucket(host):
    """--deps-max-age (the `make update` command-line channel) wins over .env."""
    before = _bucket(14)
    out = host(
        v1_doctor="ok",
        v2_doctor="ok",
        args=("--deps-max-age", "14"),
        deps_max_age_env="7",
    )
    assert out["proc"].returncode == 0, out["proc"].stdout + out["proc"].stderr
    assert out["buckets"] and int(out["buckets"][0]) in {before, _bucket(14)}
    assert int(out["buckets"][0]) != _bucket(7)


def test_deps_max_age_defaults_to_env_for_the_build_bucket(host):
    """A non-default .env value must win over the hardcoded 7, or this test proves nothing."""
    before = _bucket(14)
    out = host(v1_doctor="ok", v2_doctor="ok", deps_max_age_env="14")
    assert out["proc"].returncode == 0, out["proc"].stdout + out["proc"].stderr
    assert out["buckets"] and int(out["buckets"][0]) in {before, _bucket(14)}
    assert int(out["buckets"][0]) != _bucket(7)


def test_deps_max_age_without_a_value_is_exit_2(host):
    out = host(v1_doctor="ok", v2_doctor="ok", args=("--deps-max-age",))
    assert out["proc"].returncode == 2, out["proc"].stdout + out["proc"].stderr
    assert "--deps-max-age needs a value" in out["proc"].stderr
    assert not out["docker"]


def test_invalid_deps_max_age_is_exit_2_before_any_build(host):
    out = host(v1_doctor="ok", v2_doctor="ok", args=("--deps-max-age", "+7"))
    assert out["proc"].returncode == 2, out["proc"].stdout + out["proc"].stderr
    assert "must be a positive integer" in out["proc"].stderr
    assert not out["docker"]
    assert out["head"] == out["v2"]
    assert out["doctor_calls"] == 0, "the deps age is validated before the precondition doctor runs"


def test_invalid_deps_max_age_is_not_masked_by_a_failing_precondition(host):
    """A bad --deps-max-age is exit 2, not the precondition doctor's exit 6."""
    out = host(v1_doctor="fail", v2_doctor="ok", args=("--deps-max-age", "bogus"))
    assert out["proc"].returncode == 2, out["proc"].stdout + out["proc"].stderr
    assert "must be a positive integer" in out["proc"].stderr
    assert out["doctor_calls"] == 0
    assert not out["docker"]


def test_invalid_deps_max_age_is_not_masked_by_an_unreadable_queue(host):
    """The deps age is validated before the DB/in-flight preflight, not after it."""
    out = host(v1_doctor="ok", v2_doctor="ok", args=("--deps-max-age", "bogus"), queue_fails=True)
    assert out["proc"].returncode == 2, out["proc"].stdout + out["proc"].stderr
    assert "must be a positive integer" in out["proc"].stderr
    assert "cannot read agent_runs" not in out["proc"].stderr
    assert out["doctor_calls"] == 0
    assert not out["docker"]


def test_invalid_deps_max_age_is_not_masked_by_a_bad_ref(host):
    """A bad --ref must not hide a bad --deps-max-age (nor the other way round)."""
    out = host(v1_doctor="ok", v2_doctor="ok", args=("--ref", "no-such-sha", "--deps-max-age", "bogus"))
    assert out["proc"].returncode == 2, out["proc"].stdout + out["proc"].stderr
    assert "must be a positive integer" in out["proc"].stderr
    assert "is not a commit" not in out["proc"].stderr
    assert not out["docker"]


def test_ref_to_a_sha_without_deps_bucket_still_builds(host):
    """The bucket is computed from the executing checkout, before the --ref checkout, so a
    rollback to a sha that predates deps_bucket.sh still builds."""
    out = host(v1_doctor="ok", v2_doctor="ok", args=("--ref", "HEAD~1"), v1_deps_bucket=False)
    assert out["proc"].returncode == 0, out["proc"].stdout + out["proc"].stderr
    assert out["head"] == out["v1"]
    assert out["buckets"], "no build ran"
    assert int(out["buckets"][0]) in {_bucket(7), int(time.time()) // (7 * 86400)}


def test_unknown_argument_is_not_masked_by_a_bad_deps_age(host):
    """Argument errors are reported as themselves, not as a deps-age error."""
    out = host(v1_doctor="ok", v2_doctor="ok", args=("--bogus",), deps_max_age_env="bogus")
    assert out["proc"].returncode == 2, out["proc"].stdout + out["proc"].stderr
    assert "unknown argument: --bogus" in out["proc"].stderr
    assert "must be a positive integer" not in out["proc"].stderr
    assert not out["docker"]


def test_dry_run_does_not_validate_the_deps_age(host):
    """--dry-run builds nothing, so a bad ARMARIUM_DEPS_MAX_AGE_DAYS cannot fail it."""
    out = host(v1_doctor="ok", v2_doctor="ok", args=("--dry-run",), deps_max_age_env="bogus")
    assert out["proc"].returncode == 0, out["proc"].stdout + out["proc"].stderr
    assert not out["docker"]
