"""register.sh's judgement about the domain, run for real — against a fake virsh that reports one state."""

from __future__ import annotations

import os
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

    def stub(*, defined: bool, state: str) -> Path:
        (bin_dir / "virsh").write_text(
            f"""#!/usr/bin/env bash
printf '%s\\n' "$*" >> {log}
case "$*" in
  *dominfo*) [ "{int(defined)}" = 1 ] || exit 1 ;;
  *domstate*) [ "{int(defined)}" = 1 ] && echo "{state}" || exit 1 ;;
esac
""",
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

    def run(here: Path, *, with_xml: bool = True) -> subprocess.CompletedProcess:
        if with_xml:
            (here / "domain.xml").write_text("<domain type='kvm'><name>armarium-guest</name></domain>", encoding="utf-8")
        return subprocess.run(
            ["bash", str(here / "register.sh")],
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
        )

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


@pytest.mark.parametrize("state", ("running", "paused", "unknown"))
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


def test_no_domain_xml_is_a_refusal_rather_than_a_crash(host):
    stub, run, _ = host
    out = run(stub(defined=False, state=""), with_xml=False)
    assert out.returncode == 2 and "domain.xml" in out.stderr and "build.sh" in out.stderr
