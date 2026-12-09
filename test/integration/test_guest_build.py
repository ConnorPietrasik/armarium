"""A piece of the image build, run for real — against a fake images directory.

`deploy/guest/build.sh` cannot be exercised offline: it needs root, a loop mount, ten minutes and a
network. The pruning step at the end can, and it is the one part of the build that *destroys* something,
so it is extracted from the script by its heredoc marker and executed here. Extraction rather than
duplication matters: a test of a copy of the prune logic passes while the real one deletes the wrong
image.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent.parent
BUILD = REPO / "deploy" / "guest" / "build.sh"
MARKER = "PYPRUNE"

# The build script's own tool list, checked so that a machine without qemu answers `skip` rather than
# passing or failing a test that never got as far as the thing it is testing.
BUILD_TOOLS = (
    "qemu-img",
    "rsync",
    "curl",
    "losetup",
    "mkfs.ext4",
    "blkid",
    "chroot",
    "tar",
    "zstd",
    "python3",
)

VERSIONS = ("0.2.0", "0.2.1", "0.2.2", "0.2.3", "0.2.4")


def build_env(tmp_path: Path, **overrides) -> Path:
    """A guest-build env file with the four wiring names present and the two secrets as given."""
    values = {
        "ARMARIUM_VM_IP": "192.0.2.91",  # TEST-NET-3: an address a test is allowed to name
        "ARMARIUM_OPS_SUBNET": "192.0.2.0/24",
        "ARMARIUM_GUEST_PORT": "8790",
        "ARMARIUM_SUBMIT_PORT": "8791",
        "ARMARIUM_SUBMIT_URL": "http://192.0.2.1:8791",
        "ARMARIUM_SUBMIT_TOKEN": "a-token-long-enough-to-satisfy-the-guard",
        "ARMARIUM_LLM_API_KEY": "a-model-key-long-enough",
    }
    values.update(overrides)
    env = tmp_path / "build.env"
    env.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
    return env


def run_build(env: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(BUILD)],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
        env={**os.environ, "ARMARIUM_ENV_FILE": str(env)},
    )


@pytest.mark.skipif(
    not all(shutil.which(t) for t in BUILD_TOOLS), reason="the build script's tools are absent"
)
def test_the_build_refuses_to_bake_an_empty_machine_token(tmp_path):
    """A blank secret in a fresh .env is the default state, and an image baked with it is a brick.

    The machine token cannot be pushed into a running guest the way the allowlist and the router exception
    are: it is the credential those pushes are authenticated with. So a guest built with `ARMARIUM_SUBMIT_TOKEN=`
    blank exits at startup, the app's submit listener answers 403 to everything, and the only repair is a
    full rebuild — which is why the build says no rather than the doctor saying it afterwards.
    """
    out = run_build(build_env(tmp_path, ARMARIUM_SUBMIT_TOKEN=""))
    assert out.returncode != 0
    assert "ARMARIUM_SUBMIT_TOKEN" in out.stderr and "FATAL" in out.stderr, out.stderr


@pytest.mark.skipif(
    not all(shutil.which(t) for t in BUILD_TOOLS), reason="the build script's tools are absent"
)
def test_the_build_refuses_to_bake_an_empty_model_key(tmp_path):
    """Same shape for the model key, which is the panel's `LLM_API_KEY` copied by deploy/setup.sh."""
    out = run_build(build_env(tmp_path, ARMARIUM_LLM_API_KEY=""))
    assert out.returncode != 0
    assert "ARMARIUM_LLM_API_KEY" in out.stderr and "LLM_API_KEY" in out.stderr, out.stderr


@pytest.mark.skipif(
    not all(shutil.which(t) for t in BUILD_TOOLS), reason="the build script's tools are absent"
)
def test_a_complete_env_reaches_the_privilege_check_not_the_secret_check(tmp_path):
    """The ordering is the point: configuration faults are found before root is demanded.

    A script that checks `EUID` first makes an operator become root to learn their .env was blank, and it
    cannot be tested from an ordinary shell at all. With every secret present an unprivileged run gets
    exactly one complaint, and it is the one about loop devices.
    """
    out = run_build(build_env(tmp_path))
    assert "FATAL" not in out.stderr, out.stderr
    if os.geteuid() != 0:
        assert "run as root" in out.stderr, out.stderr


@pytest.fixture(scope="module")
def prune_script(tmp_path_factory) -> Path:
    """The prune program, lifted out of the build script verbatim."""
    text = BUILD.read_text(encoding="utf-8")
    blocks = re.findall(rf"<<'{MARKER}'\n(.*?)\n{MARKER}\n", text, re.S)
    assert len(blocks) == 1, f"expected exactly one {MARKER} heredoc in build.sh, found {len(blocks)}"
    out = tmp_path_factory.mktemp("prune") / "prune.py"
    out.write_text(blocks[0], encoding="utf-8")
    return out


def publish(images: Path, version: str, *, age_days: float = 0.0) -> Path:
    """One published image set, as build.sh leaves it: disk, kernel, initrd, all named after the version."""
    stem = f"armarium-guest-{version}-20261207"
    for suffix in (".qcow2", ".vmlinuz", ".initramfs.img"):
        path = images / f"{stem}{suffix}"
        path.write_bytes(b"x" * 64)
        stamp = time.time() - age_days * 86400
        os.utime(path, (stamp, stamp))
    return images / f"{stem}.qcow2"


def run(prune_script: Path, images: Path, domain: Path, keep: int, registered: str = "") -> str:
    proc = subprocess.run(
        [sys.executable, str(prune_script), str(images), str(domain), str(keep), registered],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def test_the_newest_two_survive_and_the_rest_go_together(tmp_path, prune_script):
    images = tmp_path / "images"
    images.mkdir()
    for i, v in enumerate(VERSIONS):
        publish(images, v, age_days=float(len(VERSIONS) - i))
    newest = max(images.glob("*.qcow2"), key=lambda p: p.stat().st_mtime)
    domain = tmp_path / "domain.xml"
    domain.write_text(f"<disk><source file='{newest}'/></disk>", encoding="utf-8")

    out = run(prune_script, images, domain, 2)
    left = sorted(p.name for p in images.glob("*.qcow2"))
    assert len(left) == 2, out
    assert newest.name in left
    assert "images pruned: " in out and out.count("armarium-guest") >= 3, out
    # a disk is never left without its kernel: the whole set goes, or none of it
    for disk in images.glob("*.qcow2"):
        stem = disk.name[: -len(".qcow2")]
        assert (images / f"{stem}.vmlinuz").exists(), f"{stem} lost its kernel but kept its disk"
    for gone in (p for p in VERSIONS[:3]):
        assert not list(images.glob(f"*{gone}*")), f"{gone} should have been pruned with its boot files"


def test_an_image_a_domain_still_names_is_never_deleted(tmp_path, prune_script):
    """Rule 26's stale registered definition is exactly the case: the operator has not undefined it yet,
    and pruning the file it points at turns the next `virsh start` into 'Cannot access storage file'."""
    images = tmp_path / "images"
    images.mkdir()
    disks = [publish(images, v, age_days=float(len(VERSIONS) - i)) for i, v in enumerate(VERSIONS)]
    oldest = disks[0]
    domain = tmp_path / "domain.xml"
    domain.write_text(f"<disk><source file='{disks[-1]}'/></disk>", encoding="utf-8")

    out = run(prune_script, images, domain, 2, f"<domain><source file='{oldest}'/></domain>")
    left = sorted(p.name for p in images.glob("*.qcow2"))
    assert oldest.name in left, out
    assert disks[-1].name in left
    assert len(left) == 3, f"newest two plus the one the registered definition names: {left}"


def test_the_script_tolerates_no_domain_xml_and_no_registered_guest(tmp_path, prune_script):
    """The build runs on a box with no guest defined at all, and it must not fail at the last step after
    spending ten minutes building the disk."""
    images = tmp_path / "images"
    images.mkdir()
    for i, v in enumerate(VERSIONS):
        publish(images, v, age_days=float(i))
    out = run(prune_script, images, tmp_path / "domain.xml", 1)
    assert len(list(images.glob("*.qcow2"))) == 1, out
    assert "images kept: " in out
