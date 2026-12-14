"""A piece of the image build, run for real — against a fake images directory."""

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
PINS = REPO / "deploy" / "guest" / "pins.json"
MARKER = "PYPRUNE"
PKGATE_MARKER = "PYGATE"


def heredocs(marker: str) -> list[str]:
    """Every quoted heredoc with this tag, lifted out of build.sh verbatim."""
    return re.findall(rf"<<'{marker}'\n(.*?)\n{marker}\n", BUILD.read_text(encoding="utf-8"), re.S)


def heredoc(marker: str) -> str:
    """One quoted heredoc lifted out of build.sh, verbatim — and only one."""
    blocks = heredocs(marker)
    assert len(blocks) == 1, f"expected exactly one {marker} heredoc in build.sh, found {len(blocks)}"
    return blocks[0]


def outside(marker: str, text: str) -> str:
    """build.sh with one quoted heredoc's body and every comment line removed — the shell that runs."""
    body = re.sub(rf"<<'{marker}'\n.*?\n{marker}\n", "", text, flags=re.S)
    return "\n".join(line for line in body.splitlines() if not line.lstrip().startswith("#"))


def run_gate(pkglist: Path) -> subprocess.CompletedProcess:
    script = pkglist.parent / "pkgate.py"
    script.write_text(heredoc(PKGATE_MARKER), encoding="utf-8")
    return subprocess.run(
        [sys.executable, str(script), str(PINS), str(pkglist)],
        capture_output=True,
        text=True,
        check=False,
    )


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
    """A guest-build env file with the wiring names present and the two secrets as given."""
    values = {
        "ARMARIUM_VM_IP": "192.0.2.91",
        "ARMARIUM_OPS_SUBNET": "192.0.2.0/24",
        "ARMARIUM_GUEST_PORT": "8790",
        "ARMARIUM_SUBMIT_PORT": "8791",
        "ARMARIUM_GUEST_PROXY": "http://127.0.0.1:8888",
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


@pytest.mark.skipif(not all(shutil.which(t) for t in BUILD_TOOLS), reason="the build script's tools are absent")
def test_the_build_refuses_to_bake_an_empty_machine_token(tmp_path):
    """A blank secret in a fresh .env is the default state, and an image baked with it is a brick."""
    out = run_build(build_env(tmp_path, ARMARIUM_SUBMIT_TOKEN=""))
    assert out.returncode != 0
    assert "ARMARIUM_SUBMIT_TOKEN" in out.stderr and "FATAL" in out.stderr, out.stderr


@pytest.mark.skipif(not all(shutil.which(t) for t in BUILD_TOOLS), reason="the build script's tools are absent")
def test_the_build_refuses_to_bake_an_empty_model_key(tmp_path):
    """Same shape for the model key, which is the panel's `LLM_API_KEY` copied by deploy/setup.sh."""
    out = run_build(build_env(tmp_path, ARMARIUM_LLM_API_KEY=""))
    assert out.returncode != 0
    assert "ARMARIUM_LLM_API_KEY" in out.stderr and "LLM_API_KEY" in out.stderr, out.stderr


@pytest.mark.skipif(not all(shutil.which(t) for t in BUILD_TOOLS), reason="the build script's tools are absent")
def test_a_complete_env_reaches_the_privilege_check_not_the_secret_check(tmp_path):
    """The ordering is the point: configuration faults are found before root is demanded."""
    out = run_build(build_env(tmp_path))
    assert "FATAL" not in out.stderr, out.stderr
    if os.geteuid() != 0:
        assert "run as root" in out.stderr, out.stderr


@pytest.fixture(scope="module")
def prune_script(tmp_path_factory) -> Path:
    """The prune program, lifted out of the build script verbatim."""
    out = tmp_path_factory.mktemp("prune") / "prune.py"
    out.write_text(heredoc(MARKER), encoding="utf-8")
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
    for disk in images.glob("*.qcow2"):
        stem = disk.name[: -len(".qcow2")]
        assert (images / f"{stem}.vmlinuz").exists(), f"{stem} lost its kernel but kept its disk"
    for gone in (p for p in VERSIONS[:3]):
        assert not list(images.glob(f"*{gone}*")), f"{gone} should have been pruned with its boot files"


def test_an_image_a_domain_still_names_is_never_deleted(tmp_path, prune_script):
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
    images = tmp_path / "images"
    images.mkdir()
    for i, v in enumerate(VERSIONS):
        publish(images, v, age_days=float(i))
    out = run(prune_script, images, tmp_path / "domain.xml", 1)
    assert len(list(images.glob("*.qcow2"))) == 1, out
    assert "images kept: " in out


# ── the manifest describes the disk, or the build stops ────────────────────────

BUILD_HOST_LIST = ["base", "bash", "curl", "fd", "firefox", "kdeconnect", "plasma-workspace", "nftables"]


def test_the_recorded_list_must_be_the_pinned_set(tmp_path):
    """A list that is present but is not the image's is refused, not recorded."""
    pkglist = tmp_path / "pkglist.txt"
    pkglist.write_text("\n".join(BUILD_HOST_LIST) + "\n", encoding="utf-8")
    proc = run_gate(pkglist)
    assert proc.returncode == 1, proc.stdout
    for pinned in ("nodejs", "npm", "python-httpx", "linux"):
        assert pinned in proc.stderr, f"the refusal does not name {pinned}: {proc.stderr}"


def test_an_empty_record_is_refused_rather_than_replaced(tmp_path):
    """The failure this gate exists for is a *fabricated* record, so an absent one has to be loud."""
    pkglist = tmp_path / "pkglist.txt"
    pkglist.write_text("\n", encoding="utf-8")
    proc = run_gate(pkglist)
    assert proc.returncode == 1, proc.stdout
    assert "no package list" in proc.stderr, proc.stderr


def test_a_record_that_matches_the_pins_passes(tmp_path):
    """The gate must not be a red herring: a real image's list, pins first, goes through."""
    import json

    pins = json.loads(PINS.read_text(encoding="utf-8"))["packages"]
    pkglist = tmp_path / "pkglist.txt"
    pkglist.write_text("\n".join([*pins, "glibc", "systemd-libs"]) + "\n", encoding="utf-8")
    proc = run_gate(pkglist)
    assert proc.returncode == 0, proc.stderr
    assert "every pin present" in proc.stdout


def test_the_image_list_is_copied_out_while_the_disk_is_still_mounted():
    """Ordering is the whole bug: the facts are read after step 6 unmounts, they read nothing."""
    text = BUILD.read_text(encoding="utf-8")
    unmount = text.index('umount -R "$WORK/disk"')
    copied = text.index('cp "$WORK/disk/tmp/$f" "$WORK/facts/$f"')
    assert copied < unmount, "the package record is taken after the disk is unmounted"
    assert text.index('cp "$WORK/facts/pkglist.txt"') > unmount, "the manifest reads the live disk"
    assert '"$WORK/disk/tmp/pkglist.txt"' not in text, "a reader still reaches into the unmounted disk"


def test_the_build_never_records_the_build_hosts_own_package_list():
    """`pacman -Qq` is legal inside the chroot and a lie outside it."""
    shell = outside("CHROOT", BUILD.read_text(encoding="utf-8"))
    assert "pacman -Qq" not in shell, "build.sh reads the host's package list somewhere"
    assert "pacman -Qq" in "\n".join(heredocs("CHROOT")), "the chroot no longer records what it installed"
