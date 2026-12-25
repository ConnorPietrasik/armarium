"""register.sh's judgement about the domain, run for real — against a fake virsh that reports one state."""

from __future__ import annotations

import os
import pty
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent.parent
REGISTER = REPO / "deploy" / "guest" / "register.sh"


@pytest.fixture
def host(tmp_path: Path):
    """A bin/ whose virsh reports one state and fails for a domain that does not exist, logging
    every call, next to a copy of the script."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "virsh.log"

    def stub(*, defined: bool, state: str, fail_destroy: bool = False, state_after_destroy: str | None = None) -> Path:
        # state_after_destroy, when given, is what domstate reports once a destroy has been
        # attempted (the marker file), so a failed destroy can leave the domain dead or up.
        marker = tmp_path / "virsh.destroyed"
        (bin_dir / "virsh").write_text(
            "\n".join(
                [
                    "#!/usr/bin/env bash",
                    f"printf '%s\\n' \"$*\" >> {log}",
                    "# Match on the verb ($3, after -c <conn>), never a substring of $*: the domain.xml path",
                    '# carries the test name, which contains "destroy".',
                    'case "${3:-}" in',
                    f'  dominfo) [ "{int(defined)}" = 1 ] || exit 1 ;;',
                    "  domstate)",
                    f'    [ "{int(defined)}" = 1 ] || exit 1',
                    f'    if [ -n "{state_after_destroy or ""}" ] && [ -f {marker} ]; then echo "{state_after_destroy or ""}"; else echo "{state}"; fi',
                    "    ;;",
                    f'  destroy) touch {marker}; [ "{int(fail_destroy)}" = 1 ] && exit 1 || true ;;\n',
                    "esac",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        # The script's own root gate: this suite runs as whoever ran pytest.
        (bin_dir / "id").write_text("#!/usr/bin/env bash\necho 0\n", encoding="utf-8")
        for name in ("virsh", "id"):
            (bin_dir / name).chmod(0o755)

        here = tmp_path / "guest"
        here.mkdir(exist_ok=True)
        shutil.copy(REGISTER, here / "register.sh")
        return here

    def run(here: Path, *, with_xml: bool = True, args: tuple[str, ...] = (), stdin_data: str | None = None) -> subprocess.CompletedProcess:
        if with_xml:
            (here / "domain.xml").write_text("<domain type='kvm'><name>armarium-guest</name></domain>", encoding="utf-8")
        master = slave = None
        # DEVNULL, never the inherited stdin: a test run from a terminal would otherwise be a TTY
        # the prompt reads from, and the refusal cases would block on it.
        stdin = subprocess.DEVNULL
        if stdin_data is not None:
            # A pty slave as stdin: the script's prompt gate is `[ -t 0 ]`, and the answer is already
            # buffered in the line discipline when the child reads it.
            master, slave = pty.openpty()
            os.write(master, stdin_data.encode())
            stdin = slave
        try:
            return subprocess.run(
                ["bash", str(here / "register.sh"), *args],
                capture_output=True,
                text=True,
                check=False,
                stdin=stdin,
                env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
            )
        finally:
            for fd in (slave, master):
                if fd is not None:
                    os.close(fd)

    def calls() -> list[str]:
        return log.read_text(encoding="utf-8").splitlines() if log.is_file() else []

    return stub, run, calls


def test_a_domain_that_does_not_exist_is_defined_and_started(host):
    stub, run, calls = host
    out = run(stub(defined=False, state=""))
    assert out.returncode == 0, out.stderr
    assert any(" define " in f" {c} " for c in calls()), calls()
    assert any(" start armarium-guest" in c for c in calls()), calls()
    # The stub's define and start are no-ops, so the domain still does not exist: the final
    # domstate fails and must read as unreadable, not as a state.
    assert "state unreadable" in out.stdout, out.stdout


def test_a_shut_off_domain_is_repointed_onto_the_image_just_built(host):
    stub, run, calls = host
    out = run(stub(defined=True, state="shut off"))
    assert out.returncode == 0, out.stderr
    # domain.xml has no <uuid>: define against the persistent definition's uuid is refused,
    # so undefine must come first, then define, then start.
    seen = calls()  # each entry is the full `-c qemu:///system <verb> …` line
    assert any(" undefine armarium-guest" in c for c in seen), seen
    assert any(" define " in c for c in seen), seen
    assert any(" start armarium-guest" in c for c in seen), seen
    assert next(i for i, c in enumerate(seen) if " undefine " in c) < next(i for i, c in enumerate(seen) if " define " in c), seen


@pytest.mark.parametrize(
    "state",
    ("running", "paused", "blocked", "crashed", "idle", "pmsuspended", "in shutdown", "unknown"),
)
def test_a_domain_that_is_up_is_left_up_and_the_operator_is_told(host, state):
    """define under a running domain rewrites the config without touching the disk it booted."""
    stub, run, calls = host
    out = run(stub(defined=True, state=state))
    assert out.returncode == 1
    assert not [c for c in calls() if "define" in c or " start " in f" {c} " or "undefine" in c], calls()
    assert f"armarium-guest is {state}" in out.stderr
    # destroy alone leaves the persistent definition, and define against its uuid is refused:
    # the printed recipe has to undefine between the two.
    assert "destroy" in out.stderr and "undefine" in out.stderr and "define" in out.stderr
    assert "--replace" in out.stderr


def destructive_calls(calls: list[str]) -> list[str]:
    return [c for c in calls if any(v in c for v in ("destroy", "undefine", "define", "start"))]


@pytest.mark.parametrize(
    "state",
    ("running", "paused", "blocked", "crashed", "idle", "pmsuspended", "in shutdown", "unknown"),
)
def test_replace_destroys_a_domain_that_is_up_onto_the_image_just_built(host, state):
    # --replace never refuses on the reported state: whatever domstate says, the move is
    # attempted, and a real failure surfaces from undefine/define/start instead.
    stub, run, calls = host
    out = run(stub(defined=True, state=state), args=("--replace",))
    assert out.returncode == 0, out.stderr
    seen = calls()
    order = []
    for verb in (" destroy ", " undefine ", " define ", " start "):
        hits = [i for i, c in enumerate(seen) if verb in f" {c} "]
        assert hits, (verb, seen)
        order.append(hits[0])
    assert order == sorted(order), seen
    if state == "pmsuspended":
        # A pmsuspended guest has to be woken before it can be destroyed.
        assert next(i for i, c in enumerate(seen) if " dompmwakeup " in c) < order[0], seen


def test_replace_tolerates_a_domain_already_dead_enough_that_destroy_fails(host):
    stub, run, calls = host
    out = run(stub(defined=True, state="crashed", fail_destroy=True), args=("--replace",))
    assert out.returncode == 0, out.stderr
    seen = calls()
    assert any(" undefine armarium-guest" in c for c in seen), seen
    assert any(" define " in c for c in seen), seen
    assert any(" start armarium-guest" in c for c in seen), seen


def test_replace_proceeds_when_destroy_fails_but_the_domain_is_now_shut_off(host):
    # The destroy reported failure, but the re-probe says the domain is dead: undefine is safe.
    stub, run, calls = host
    out = run(stub(defined=True, state="running", fail_destroy=True, state_after_destroy="shut off"), args=("--replace",))
    assert out.returncode == 0, out.stderr
    seen = calls()
    assert any(" undefine armarium-guest" in c for c in seen), seen
    assert any(" start armarium-guest" in c for c in seen), seen


@pytest.mark.parametrize("state", ("running", "paused", "pmsuspended"))
def test_replace_aborts_without_undefining_when_destroy_fails_and_the_domain_is_still_up(host, state):
    # Undefining a domain that is still up only makes it transient; the move must stop before
    # undefine, leaving the persistent definition (and the guest) alone.
    stub, run, calls = host
    out = run(stub(defined=True, state=state, fail_destroy=True), args=("--replace",))
    assert out.returncode == 1, out.stderr
    assert "destroy failed" in out.stderr and f"still {state}" in out.stderr, out.stderr
    seen = calls()
    assert any(" destroy armarium-guest" in c for c in seen), seen
    assert not any(" undefine " in c or " define " in c or " start " in f" {c} " for c in seen), seen


def test_a_yes_at_the_prompt_aborts_without_undefining_when_destroy_fails(host):
    stub, run, calls = host
    out = run(stub(defined=True, state="running", fail_destroy=True), stdin_data="y\n")
    assert out.returncode == 1, out.stderr
    assert not any(" undefine " in c or " define " in c or " start " in f" {c} " for c in calls()), calls()


def test_replace_on_a_shut_off_domain_does_not_destroy(host):
    stub, run, calls = host
    out = run(stub(defined=True, state="shut off"), args=("--replace",))
    assert out.returncode == 0, out.stderr
    seen = calls()
    assert not any(" destroy " in f" {c} " for c in seen), seen
    assert any(" undefine armarium-guest" in c for c in seen), seen
    assert any(" start armarium-guest" in c for c in seen), seen


def test_replace_on_a_domain_that_does_not_exist_does_not_destroy(host):
    stub, run, calls = host
    out = run(stub(defined=False, state=""), args=("--replace",))
    assert out.returncode == 0, out.stderr
    seen = calls()
    assert not any(" destroy " in f" {c} " or " undefine " in f" {c} " for c in seen), seen
    assert any(" define " in f" {c} " for c in seen), seen


@pytest.mark.parametrize("answer", ("y\n", "Y\n", "yes\n", "Yes\n", "yES\n"))
def test_a_yes_at_the_prompt_moves_a_running_guest(host, answer):
    stub, run, calls = host
    out = run(stub(defined=True, state="running"), stdin_data=answer)
    assert out.returncode == 0, out.stderr
    assert "[y/N]" in out.stderr, out.stderr
    seen = calls()
    assert any(" destroy armarium-guest" in c for c in seen), seen
    assert any(" undefine armarium-guest" in c for c in seen), seen
    assert any(" define " in c for c in seen), seen
    assert any(" start armarium-guest" in c for c in seen), seen


def test_a_no_at_the_prompt_leaves_a_running_guest_up(host):
    stub, run, calls = host
    out = run(stub(defined=True, state="running"), stdin_data="n\n")
    assert out.returncode == 1
    assert "is running" in out.stderr
    assert not destructive_calls(calls()), calls()


def test_a_yes_terminated_by_eof_rather_than_a_newline_moves_a_running_guest(host):
    # y, then Ctrl-D: the canonical line discipline only signals EOF on an empty buffer, so
    # the answer takes repeated ^D to reach read — and read must keep the partial line it got
    # instead of wiping it on the non-zero EOF status.
    stub, run, calls = host
    out = run(stub(defined=True, state="running"), stdin_data="y\x04\x04\x04")
    assert out.returncode == 0, out.stderr
    assert any(" destroy armarium-guest" in c for c in calls()), calls()


def test_a_silent_prompt_is_a_refusal_rather_than_a_destroy(host):
    stub, run, calls = host
    out = run(stub(defined=True, state="running"), stdin_data="\n")
    assert out.returncode == 1
    assert not destructive_calls(calls()), calls()


def test_an_unknown_argument_is_a_refusal_rather_than_a_guess(host):
    stub, run, calls = host
    out = run(stub(defined=False, state=""), args=("--replase",))
    assert out.returncode == 2 and "unknown argument" in out.stderr
    assert not calls(), calls()


def test_an_unknown_argument_is_refused_before_the_domain_xml_check(host):
    # Argument validation comes first, so a typo is reported as a typo, not as a missing build.
    stub, run, calls = host
    out = run(stub(defined=False, state=""), with_xml=False, args=("--replase",))
    assert out.returncode == 2 and "unknown argument" in out.stderr
    assert not calls(), calls()


@pytest.fixture
def make_tree(tmp_path: Path):
    """A checkout skeleton whose build.sh/register.sh record their arguments instead of acting."""
    tree = tmp_path / "checkout"
    (tree / "deploy" / "guest").mkdir(parents=True)
    shutil.copy(REPO / "Makefile", tree / "Makefile")
    log = tmp_path / "make.log"
    for name in ("build.sh", "register.sh"):
        script = tree / "deploy" / "guest" / name
        script.write_text(f"#!/usr/bin/env bash\nprintf '%s %s\\n' {name} \"$*\" >> {log}\n", encoding="utf-8")
        script.chmod(0o755)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "id").write_text("#!/usr/bin/env bash\necho 0\n", encoding="utf-8")
    (bin_dir / "id").chmod(0o755)
    return tree, log, bin_dir


def make_guest(tree: Path, log: Path, bin_dir: Path, replace: str | None) -> subprocess.CompletedProcess:
    cmd = ["make", "-C", str(tree), "guest"]
    if replace is not None:
        cmd.append(f"REPLACE={replace}")
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
    )


@pytest.mark.parametrize("value", ("1", "yes", "Yes", "TRUE", "on"))
def test_make_guest_replace_forwards_replace_to_build_and_register(make_tree, value):
    # build.sh needs it too: a same-day rebuild over a live guest is refused unless the build
    # destroys the guest once the replacement image is proven, before register.sh runs.
    tree, log, bin_dir = make_tree
    out = make_guest(tree, log, bin_dir, value)
    assert out.returncode == 0, out.stderr
    lines = log.read_text(encoding="utf-8").splitlines()
    assert lines == ["build.sh --replace", "register.sh --replace"], lines


@pytest.mark.parametrize("value", ("0", "no", "false", ""))
def test_make_guest_without_replace_passes_no_flag(make_tree, value):
    tree, log, bin_dir = make_tree
    out = make_guest(tree, log, bin_dir, value)
    assert out.returncode == 0, out.stderr
    lines = log.read_text(encoding="utf-8").splitlines()
    assert lines == ["build.sh ", "register.sh "], lines


def test_make_guest_with_an_unknown_replace_value_refuses_before_building(make_tree):
    tree, log, bin_dir = make_tree
    out = make_guest(tree, log, bin_dir, "banana")
    assert out.returncode == 2 and "unknown REPLACE value" in out.stderr
    assert not log.exists(), log.read_text(encoding="utf-8") if log.exists() else ""


def test_no_domain_xml_is_a_refusal_rather_than_a_crash(host):
    stub, run, _ = host
    out = run(stub(defined=False, state=""), with_xml=False)
    assert out.returncode == 2 and "domain.xml" in out.stderr and "build.sh" in out.stderr
