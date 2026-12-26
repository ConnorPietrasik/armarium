"""deploy/update.sh's judgement, run for real — against fake docker/curl/doctor.

Each scenario is a two-commit checkout (v1 = the image .env says is running, v2 = HEAD)
with stubbed deploy/doctor.sh and bin/ stubs for docker, curl and the host python. The
stubs record what update.sh asked for, so a test can tell a precondition that was skipped
from one that passed, and a build failure from a rollback.
"""

from __future__ import annotations

import os
import shutil
import signal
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


def _doctor_stub(style: str, count_file: Path, seq_file: Path) -> str:
    """'ok' always passes, 'fail' always fails, 'first_ok' passes once then fails.

    Every stub logs itself to `seq_file`, in the same stream as the drain calls, so a test can
    tell whether a hold was still set when a doctor ran."""
    head = f"#!/usr/bin/env bash\nprintf 'doctor\\n' >> {seq_file}\n"
    if style == "ok":
        return head + "exit 0\n"
    if style == "fail":
        return head + "exit 2\n"
    if style == "first_ok":
        return (
            head
            + f"n=$(cat {count_file} 2>/dev/null || echo 0); n=$((n + 1)); echo $n > {count_file}\n"
            + '[ "$n" -eq 1 ] && exit 0\nexit 2\n'
        )
    if style == "ok_fail_warn":
        return (
            head
            + f"n=$(cat {count_file} 2>/dev/null || echo 0); n=$((n + 1)); echo $n > {count_file}\n"
            + 'case "$n" in 1) exit 0 ;; 2) exit 2 ;; *) exit 1 ;; esac\n'
        )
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
    seq_log = tmp_path / "seq.log"
    queue_behaviour_file = tmp_path / "queue.behaviour"
    py_log = tmp_path / "py.log"
    stack_up = tmp_path / "stack.up"
    counters_dir = tmp_path / "counters"
    counters_dir.mkdir()
    docker_behaviour.write_text("ok", encoding="utf-8")
    queue_behaviour_file.write_text("ok", encoding="utf-8")

    (bin_dir / "docker").write_text(
        f"""#!/usr/bin/env bash
printf '%s\\n' "$*" >> {docker_log}
if [ "$1" = compose ] && [ "$2" = build ]; then printf '%s\\n' "${{ARMARIUM_DEPS_BUCKET:-}}" >> {bucket_log}; fi
if [ "$1" = compose ] && [ "$2" = build ] && [ "$(cat {docker_behaviour})" = build_fail ]; then
  exit 1
fi
if [ "$1" = compose ] && [ "$2" = build ] && [ "$(cat {docker_behaviour})" = build_slow ]; then
  sleep 2
fi
if [ "$1" = info ] && [ "$(cat {docker_behaviour})" = daemon_down ]; then
  exit 1
fi
if [ "$1" = compose ] && [ "$2" = up ]; then
  # An `up` brings the stack up for the rest of the run, whatever it was before.
  echo 1 > {stack_up}
  exit 0
fi
if [ "$1" = compose ] && [ "$2" = config ] && [ "$3" = --services ]; then
  printf 'armarium-ui\narmarium-submit\narmarium-worker\n'
  exit 0
fi
if [ "$1" = compose ] && [ "$2" = ps ]; then
  # Running containers only while the stack is up; a service argument gets its own id.
  [ "$(cat {stack_up} 2>/dev/null || echo 0)" = 1 ] || exit 0
  svc=""; for a in "$@"; do case "$a" in armarium-*) svc="$a" ;; esac; done
  if [ -n "$svc" ] && [ "$(cat {docker_behaviour})" = missing_then_healthy ]; then
    f="{counters_dir}/ps-$svc"; n=$(cat "$f" 2>/dev/null || echo 0); n=$((n + 1)); echo $n > "$f"
    [ "$n" -le 1 ] && exit 0
  fi
  if [ -n "$svc" ]; then printf 'container-%s\n' "$svc"; else printf 'container-armarium-ui\ncontainer-armarium-submit\ncontainer-armarium-worker\n'; fi
  exit 0
fi
if [ "$1" = inspect ] && [ "$2" = -f ]; then
  # Per-container health: healthy by default, starting/unhealthy for the first reads of
  # that container when the behaviour says so.
  f="{counters_dir}/inspect-$3"; n=$(cat "$f" 2>/dev/null || echo 0); n=$((n + 1)); echo $n > "$f"
  case "$(cat {docker_behaviour})" in
    health_starting_then_healthy) [ "$n" -le 1 ] && printf 'starting\n' || printf 'healthy\n' ;;
    health_unhealthy_then_healthy) [ "$n" -le 1 ] && printf 'unhealthy\n' || printf 'healthy\n' ;;
    *) printf 'healthy\n' ;;
  esac
  exit 0
fi
exit 0
""",
        encoding="utf-8",
    )
    (bin_dir / "curl").write_text(
        f"#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" >> {curl_log}\nexit 0\n",
        encoding="utf-8",
    )
    # The python the script borrows: it answers `app.drain` the way the real one does — a line
    # saying what it did, and 2 when it cannot read the queue — and records every call, so a test
    # can tell a hold from a release.
    (bin_dir / "fakepy").write_text(
        f"""#!/usr/bin/env bash
if [ "$1" = "-m" ] && [ "$2" = "app.drain" ]; then
  shift 2
  printf 'drain %s\\n' "$*" >> {py_log}
  printf 'drain %s\\n' "$*" >> {seq_log}
  printf 'drain-timeout=%s\n' "${{ARMARIUM_DRAIN_TIMEOUT_S:-<unset>}}" >> {py_log}
  behaviour=$(cat {queue_behaviour_file})
  [ "$behaviour" = fail ] && {{ echo "cannot drain the queue" >&2; exit 2; }}
  case " $* " in *" --release "*) exit 0 ;; esac
  case " $* " in *" --hold "*) exit 0 ;; esac
  case " $* " in *--dry-run*)
    case " $* " in
      *--kill*) echo "  would ask the guest to stop 1 run and hand 1 chapter back" ;;
      *)
        echo "  would hold the queue for up to 1m: 1 run out to the guest, 0 jobs in hand"
        echo "    then close and re-queue whatever the guest does not answer for (1 run and 0 jobs now)" ;;
    esac
    exit 0 ;;
  esac
  case " $* " in *--kill*)
    case "$behaviour" in
      kill_refused)
        echo "  not killed: the guest is not answering (the scraper VM is not reachable); the runs are left to their bound" >&2
        exit 3 ;;
      kill_fail)
        echo "cannot kill what is out in $ARMARIUM_DB: no such queue" >&2
        exit 2 ;;
    esac
    echo "  killed 1 run the guest was running"
    echo "  killed: 1 chapter back in the queue"
    exit 0 ;;
  esac
  case "$behaviour" in
    drain_never)
      echo "  going on with 1 run still out and 0 jobs in hand"
      echo "    an answer that posts later is still applied; a job in hand is reclaimed by the new"
      echo "    worker; a run the guest never answers for is closed and re-queued"
      ;;
    drain_once)
      echo "  draining: 1 run out to the guest, 0 jobs in hand — waiting up to 1m for the guest to post back"
      echo "  drained: the guest has posted back and no queue job is in hand"
      ;;
    *) echo "  drained: the guest has posted back and no queue job is in hand" ;;
  esac
  exit 0
fi
input=$(cat)
printf '%s\\n---\\n' "$input" >> {py_log}
exit 0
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

    def _prepare(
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
        queue_behaviour: str = "ok",
        drain_timeout: str | None = None,
        drain_timeout_env: str | None = None,
        docker_behaviour_override: str | None = None,
    ) -> tuple[dict, Path, str, str]:
        v1 = _commit(repo, message="v1", doctor=_doctor_stub(v1_doctor, doctor_count, seq_log), deps_bucket=v1_deps_bucket)
        v2 = _commit(repo, message="v2", doctor=_doctor_stub(v2_doctor, doctor_count, seq_log))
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
        if drain_timeout_env is not None:
            env += f"ARMARIUM_DRAIN_TIMEOUT_S={drain_timeout_env}\n"
        (repo / ".env").write_text(env, encoding="utf-8")
        if env_readonly:
            (repo / ".env").chmod(0o444)
        queue_behaviour_file.write_text("fail" if queue_fails else queue_behaviour, encoding="utf-8")
        py_log.write_text("", encoding="utf-8")
        seq_log.write_text("", encoding="utf-8")
        shutil.rmtree(counters_dir, ignore_errors=True)
        counters_dir.mkdir()
        behaviour = docker_behaviour_override or ("build_fail" if build_fails else "ok")
        docker_behaviour.write_text(behaviour, encoding="utf-8")
        # Only `down` starts with the stack down; every other behaviour starts running.
        stack_up.write_text("0" if behaviour == "down" else "1", encoding="utf-8")
        env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "PYTHON": str(bin_dir / "fakepy")}
        # An ambient deps-age value would mask the .env/default behaviour under test.
        env.pop("ARMARIUM_DEPS_MAX_AGE_DAYS", None)
        env.pop("ARMARIUM_DEPS_BUCKET", None)
        env.pop("ARMARIUM_DRAIN_TIMEOUT_S", None)
        if drain_timeout is not None:
            env["ARMARIUM_DRAIN_TIMEOUT_S"] = drain_timeout
        return env, repo, v1, v2

    def _collect(*, proc, repo: Path, v1: str, v2: str) -> dict:
        return {
            "proc": proc,
            "repo": repo,
            "v1": v1,
            "v2": v2,
            "head": _git(repo, "rev-parse", "--short", "HEAD"),
            # Read-only probes (`docker info`, `docker compose ps`, `docker compose config`)
            # don't touch the stack, so they don't count as docker calls here: every
            # assertion on this list is about builds, ups and inspects.
            "docker": [
                line
                for line in (docker_log.read_text(encoding="utf-8").splitlines() if docker_log.is_file() else [])
                if line != "info" and not line.startswith(("compose ps", "compose config"))
            ],
            "buckets": bucket_log.read_text(encoding="utf-8").splitlines() if bucket_log.is_file() else [],
            "curl": curl_log.read_text(encoding="utf-8").splitlines() if curl_log.is_file() else [],
            "doctor_calls": int(doctor_count.read_text(encoding="utf-8")) if doctor_count.is_file() else 0,
            "py": py_log.read_text(encoding="utf-8") if py_log.is_file() else "",
            "seq": seq_log.read_text(encoding="utf-8").splitlines() if seq_log.is_file() else [],
        }

    def run(**kwargs) -> dict:
        env, repo, v1, v2 = _prepare(**kwargs)
        proc = subprocess.run(
            ["bash", str(repo / "deploy" / "update.sh"), *kwargs.get("args", ())],
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )
        return _collect(proc=proc, repo=repo, v1=v1, v2=v2)

    def start(*, v1_doctor: str, v2_doctor: str, sig: int, **kwargs) -> dict:
        """Run with a slow build, signal the script once the build starts, and collect."""
        env, repo, v1, v2 = _prepare(v1_doctor=v1_doctor, v2_doctor=v2_doctor, docker_behaviour_override="build_slow", **kwargs)
        proc = subprocess.Popen(
            ["bash", str(repo / "deploy" / "update.sh"), *kwargs.get("args", ())],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        deadline = time.time() + 10
        while time.time() < deadline and not (docker_log.is_file() and "compose build" in docker_log.read_text(encoding="utf-8")):
            time.sleep(0.05)
        if proc.poll() is not None or not docker_log.is_file():
            proc.kill()
            raise AssertionError("the update never reached the build")
        os.kill(proc.pid, sig)
        stdout, stderr = proc.communicate(timeout=30)
        done = subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr)
        return _collect(proc=done, repo=repo, v1=v1, v2=v2)

    run.start = start  # type: ignore[attr-defined]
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
    # The hold stays through the final doctor, so the rollback re-holds (refreshing it) before its
    # `up` and releases again once it has beaten.
    assert "drain --hold" in out["py"], out["py"]
    assert out["py"].index("drain --hold") < out["py"].rindex("drain --release"), out["py"]
    assert sum(1 for call in out["docker"] if call.startswith("compose up")) == 2, out["docker"]


def test_a_build_failure_is_exit_2_and_leaves_the_stack_untouched(host):
    out = host(v1_doctor="ok", v2_doctor="ok", build_fails=True)
    assert out["proc"].returncode == 2, out["proc"].stdout + out["proc"].stderr
    assert out["head"] == out["v2"]
    assert not any(call.startswith("compose up") for call in out["docker"])
    assert "drain --release" in out["py"], "a failed build left the queue held"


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
    assert "drain --release" in out["py"], "the rollback left the queue held for its doctor"


def test_a_build_failure_with_a_ref_is_exit_2_and_leaves_the_stack_untouched(host):
    """--ref moves the checkout, but a failed build still leaves the running stack alone."""
    out = host(v1_doctor="ok", v2_doctor="ok", args=("--ref", "HEAD~1"), build_fails=True)
    assert out["proc"].returncode == 2, out["proc"].stdout + out["proc"].stderr
    assert out["head"] == out["v1"], "the checkout moved; only the stack is untouched"
    assert not any(call.startswith("compose up") for call in out["docker"])


def test_a_dirty_checkout_is_exit_2_not_1(host):
    """A checkout refused for a dirty tree is preflight (2), not the in-flight gate (1) — and it is
    refused before any drain, so the queue is never held or reaped on a rejected update."""
    out = host(v1_doctor="ok", v2_doctor="ok", args=("--ref", "HEAD~1"), dirty=True)
    assert out["proc"].returncode == 2, out["proc"].stdout + out["proc"].stderr
    assert out["head"] == out["v2"]
    assert not out["docker"]
    assert "drain" not in out["py"], out["py"]


def test_the_hold_stays_through_the_final_doctor(host):
    """Releasing after the heartbeat would let the new worker claim work the rollback recreate
    orphans if the final doctor fails, so the first release comes after the last doctor."""
    out = host(v1_doctor="ok", v2_doctor="ok")
    assert out["proc"].returncode == 0, out["proc"].stdout + out["proc"].stderr
    seq = out["seq"]
    initial = next(i for i, line in enumerate(seq) if line.startswith("drain") and not line.startswith("drain --"))
    last_doctor = len(seq) - 1 - seq[::-1].index("doctor")
    assert initial < last_doctor, seq
    assert seq.index("drain --release") > last_doctor, seq


def test_a_queue_read_failure_is_exit_2(host):
    """A queue this cannot read is preflight (2): nothing was touched, and not because of a drain."""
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


def test_an_in_flight_run_drains_instead_of_refusing(host):
    """One run out, then the guest posts back: the queue is held, waited for, and released."""
    out = host(v1_doctor="ok", v2_doctor="ok", queue_behaviour="drain_once", drain_timeout="60")
    assert out["proc"].returncode == 0, out["proc"].stdout + out["proc"].stderr
    assert out["head"] == out["v2"]
    assert any(call.startswith("compose build") for call in out["docker"])
    assert any(call.startswith("compose up") for call in out["docker"])
    assert "drain " in out["py"], "the queue was never held"
    assert "drain --release" in out["py"], "the queue was never let go"
    assert "draining: 1 run out" in out["proc"].stdout, "the fake never simulated an in-flight run"
    assert "drained" in out["proc"].stdout


def test_a_drain_that_never_finishes_goes_on_rather_than_refusing(host):
    """A run that never posts back is settled and the update carries on: the work goes back to the
    queue either way, so a queue that will not empty is not a reason to stop."""
    out = host(v1_doctor="ok", v2_doctor="ok", queue_behaviour="drain_never", drain_timeout="1")
    assert out["proc"].returncode == 0, out["proc"].stdout + out["proc"].stderr
    assert out["head"] == out["v2"]
    assert any(call.startswith("compose build") for call in out["docker"])
    assert "going on with" in out["proc"].stdout
    assert "drain --release" in out["py"], "the queue was left held by an update that finished"


def test_dry_run_reports_a_drain_without_holding_the_queue(host):
    """--dry-run touches nothing: it says what a drain would do and sets no flag."""
    out = host(v1_doctor="ok", v2_doctor="ok", args=("--dry-run",), queue_behaviour="drain_once")
    assert out["proc"].returncode == 0, out["proc"].stdout + out["proc"].stderr
    assert not out["docker"]
    assert "drain --dry-run" in out["py"]
    assert "drain --release" not in out["py"], "a dry run held the queue and let it go"
    assert "would hold the queue" in out["proc"].stdout


def test_force_kills_what_is_out_instead_of_waiting_for_it(host):
    """--force asks the guest to stop its runs: the update goes on under the hold without the wait."""
    out = host(v1_doctor="ok", v2_doctor="ok", args=("--force",))
    assert out["proc"].returncode == 0, out["proc"].stdout + out["proc"].stderr
    assert out["head"] == out["v2"]
    assert "drain --kill --keep-hold" in out["py"], out["py"]
    assert not [call for call in out["py"].splitlines() if call == "drain "], "a force still waited the bound out"
    assert "killed: 1 chapter back in the queue" in out["proc"].stdout
    assert "drain --release" in out["py"], "the queue was left held by an update that finished"


def test_a_force_whose_kill_cannot_confirm_goes_on_under_the_hold(host):
    """A box that will not say what it is running settles nothing, and the update carries on under
    the hold rather than orphaning a run the kill could not stop."""
    out = host(v1_doctor="ok", v2_doctor="ok", args=("--force",), queue_behaviour="kill_refused")
    assert out["proc"].returncode == 0, out["proc"].stdout + out["proc"].stderr
    assert out["head"] == out["v2"]
    assert "drain --kill --keep-hold" in out["py"], out["py"]
    assert any(call.startswith("compose build") for call in out["docker"])
    assert "the kill could not settle the queue" in out["proc"].stdout + out["proc"].stderr
    assert "drain --release" in out["py"], "the queue was left held by an update that finished"


def test_a_force_whose_kill_cannot_read_the_queue_aborts_before_the_build(host):
    """Exit 2 from a kill is preflight, not an unconfirmed kill: a queue the kill never
    saw must not be built over. Only exit 3 goes on under the hold."""
    out = host(v1_doctor="ok", v2_doctor="ok", args=("--force",), queue_behaviour="kill_fail")
    assert out["proc"].returncode == 2, out["proc"].stdout + out["proc"].stderr
    assert "drain --kill --keep-hold" in out["py"], out["py"]
    assert not out["docker"], "an unreadable queue aborted the update before any build"
    assert "cannot kill the queue" in out["proc"].stdout + out["proc"].stderr


def test_a_dry_run_with_force_reports_a_kill_and_touches_nothing(host):
    out = host(v1_doctor="ok", v2_doctor="ok", args=("--dry-run", "--force"))
    assert out["proc"].returncode == 0, out["proc"].stdout + out["proc"].stderr
    assert not out["docker"]
    assert "drain --dry-run --kill" in out["py"]
    assert "drain --release" not in out["py"], "a dry run held the queue and let it go"
    assert "would ask the guest to stop 1 run" in out["proc"].stdout


def test_a_caller_drain_timeout_beats_the_env_file(host):
    """The panel's per-invocation 60s must survive an .env that sets a longer wait."""
    out = host(v1_doctor="ok", v2_doctor="ok", drain_timeout="60", drain_timeout_env="1800")
    assert out["proc"].returncode == 0, out["proc"].stdout + out["proc"].stderr
    assert "drain-timeout=60" in out["py"], out["py"]
    assert "drain-timeout=1800" not in out["py"], out["py"]


def test_the_env_drain_timeout_is_used_when_the_caller_sets_none(host):
    out = host(v1_doctor="ok", v2_doctor="ok", drain_timeout_env="1800")
    assert out["proc"].returncode == 0, out["proc"].stdout + out["proc"].stderr
    assert "drain-timeout=1800" in out["py"], out["py"]


def test_a_down_stack_updates_without_the_precondition_doctor(host):
    """No container running: the edge probe would FAIL the precondition on a stopped stack, so
    the update skips it and lets the final doctor gate — a down stack is a recovery, not a
    pre-existing fault. The v1 doctor would fail if it ever ran."""
    out = host(v1_doctor="fail", v2_doctor="first_ok", docker_behaviour_override="down")
    assert out["proc"].returncode == 0, out["proc"].stdout + out["proc"].stderr
    assert out["head"] == out["v2"]
    assert out["doctor_calls"] == 1, "only the final doctor ran: the precondition was skipped"
    assert "no container is running" in out["proc"].stderr
    assert any(call.startswith("compose up") for call in out["docker"]), out["docker"]
    # The `up` brought the stack up, so the health wait after it sees healthy containers
    # rather than the down state the precondition saw.
    assert "all containers healthy" in out["proc"].stdout, out["proc"].stdout


def test_a_down_daemon_is_exit_2_not_a_doctor_fail(host):
    """The daemon not answering is not a doctor FAIL: say so, and touch nothing."""
    out = host(v1_doctor="ok", v2_doctor="ok", docker_behaviour_override="daemon_down")
    assert out["proc"].returncode == 2, out["proc"].stdout + out["proc"].stderr
    assert "docker daemon is not answering" in out["proc"].stderr
    assert not any(call.startswith("compose build") for call in out["docker"]), out["docker"]
    assert out["head"] == out["v2"]


def test_starting_containers_wait_until_healthy_before_the_final_doctor(host):
    """A just-recreated container sits in `starting` until its first probe lands: the update
    polls Docker health before the final doctor instead of warning on every update."""
    out = host(v1_doctor="ok", v2_doctor="ok", docker_behaviour_override="health_starting_then_healthy")
    assert out["proc"].returncode == 0, out["proc"].stdout + out["proc"].stderr
    assert out["head"] == out["v2"]
    assert "all containers healthy" in out["proc"].stdout, out["proc"].stdout
    # Two rounds over all three containers: round one `starting`, round two `healthy`.
    inspected = [call.rsplit(" ", 1)[-1] for call in out["docker"] if call.startswith("inspect -f")]
    assert len(inspected) == 6, out["docker"]
    assert {"container-armarium-ui", "container-armarium-submit", "container-armarium-worker"} <= set(inspected), out["docker"]


def test_unhealthy_containers_are_retried_until_healthy(host):
    """An `unhealthy` reading retries the round like `starting` does, instead of bailing
    to the doctor on the first sight of it: the second round reads healthy."""
    out = host(v1_doctor="ok", v2_doctor="ok", docker_behaviour_override="health_unhealthy_then_healthy")
    assert out["proc"].returncode == 0, out["proc"].stdout + out["proc"].stderr
    assert out["head"] == out["v2"]
    assert "all containers healthy" in out["proc"].stdout, out["proc"].stdout
    # Two rounds, three containers each: round one unhealthy, round two healthy.
    assert sum(1 for call in out["docker"] if call.startswith("inspect -f")) == 6, out["docker"]
    assert out["seq"].count("doctor") == 2, "precondition and final doctor both ran"


def test_a_container_not_yet_running_is_retried(host):
    """A service with no running container yet retries instead of failing the wait: the
    second round finds it and the update says so."""
    out = host(v1_doctor="ok", v2_doctor="ok", docker_behaviour_override="missing_then_healthy")
    assert out["proc"].returncode == 0, out["proc"].stdout + out["proc"].stderr
    assert out["head"] == out["v2"]
    assert "all containers healthy" in out["proc"].stdout, out["proc"].stdout
    assert "containers not all healthy yet" not in out["proc"].stderr, out["proc"].stderr
    # Only the second round inspects: the first found no container for any service.
    assert sum(1 for call in out["docker"] if call.startswith("inspect -f")) == 3, out["docker"]


@pytest.mark.parametrize("sig, code", [(signal.SIGTERM, 143), (signal.SIGINT, 130)])
def test_a_signal_during_the_build_releases_and_aborts(host, sig, code):
    """A kill mid-build lets the queue go and stops the update, instead of resuming into the up."""
    out = host.start(v1_doctor="ok", v2_doctor="ok", sig=sig)
    assert out["proc"].returncode == code, out["proc"].stdout + out["proc"].stderr
    assert any(call.startswith("compose build") for call in out["docker"])
    assert not any(call.startswith("compose up") for call in out["docker"]), out["docker"]
    assert "drain --release" in out["py"], out["py"]
