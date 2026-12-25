"""A piece of the image build, run for real — against a fake images directory."""

from __future__ import annotations

import json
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


# ── the same-day swap: a live guest is destroyed only once the replacement is proven ──

SWAP_START = 'BUILD_DATE="$(date -u +%Y%m%d)"'
SWAP_END = 'mv "$IMAGES/$IMAGE.part" "$IMAGES/$IMAGE"'


def swap_segment() -> str:
    """build.sh from the live-guest check to the swap-in, lifted verbatim."""
    text = BUILD.read_text(encoding="utf-8")
    start = text.index(SWAP_START)
    return text[start : text.index(SWAP_END, start) + len(SWAP_END)]


def run_swap(
    tmp_path: Path, *, existing: bool, state: str, replace: bool, fail_destroy: bool = False, state_after_destroy: str | None = None
):
    """The swap segment against stub virsh/qemu-img/blkid/date, one combined call log."""
    version = json.loads(PINS.read_text(encoding="utf-8"))["image_version"]
    images = tmp_path / "images"
    images.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    image_name = f"armarium-guest-{version}-20261207.qcow2"
    if existing:
        (images / image_name).write_text("old image\n", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    call_log = tmp_path / "calls.log"
    marker = tmp_path / "virsh.destroyed"
    stubs = {
        # A fixed build date, so the image name the segment computes is the one set up here.
        "date": '#!/usr/bin/env bash\nif [ "$*" = "-u +%Y%m%d" ]; then echo 20261207; else exec /usr/bin/date "$@"; fi\n',
        "virsh": (
            "#!/usr/bin/env bash\n"
            'printf \'virsh %s\\n\' "$*" >> "$CALL_LOG"\n'
            'case "${1:-}" in\n'
            '  dominfo) [ "$VIRSH_DEFINED" = 1 ] || exit 1 ;;\n'
            "  domstate)\n"
            '    [ "$VIRSH_DEFINED" = 1 ] || exit 1\n'
            '    if [ -n "$VIRSH_STATE_AFTER_DESTROY" ] && [ -f "$VIRSH_MARKER" ]; then echo "$VIRSH_STATE_AFTER_DESTROY"; else echo "$VIRSH_STATE"; fi\n'
            "    ;;\n"
            '  destroy) touch "$VIRSH_MARKER"; [ "$VIRSH_FAIL_DESTROY" = 1 ] && exit 1 || true ;;\n'
            "esac\n"
        ),
        "qemu-img": '#!/usr/bin/env bash\nprintf \'qemu-img %s\\n\' "$*" >> "$CALL_LOG"\nlast="${@: -1}"\nprintf \'image\\n\' > "$last"\n',
        "blkid": '#!/usr/bin/env bash\necho "$ROOT_UUID"\n',
    }
    for name, body in stubs.items():
        script = bin_dir / name
        script.write_text(body, encoding="utf-8")
        script.chmod(0o755)
    script = tmp_path / "swap.sh"
    script.write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\n"
        f"IMAGES={images}\nWORK={work}\nROOT_UUID=root-uuid\nVERSION={version}\nREPLACE={1 if replace else 0}\n"
        + swap_segment()
        + '\necho "swapped: $IMAGE"\n',
        encoding="utf-8",
    )
    out = subprocess.run(
        ["bash", str(script)],
        capture_output=True,
        text=True,
        check=False,
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "CALL_LOG": str(call_log),
            "VIRSH_MARKER": str(marker),
            "VIRSH_DEFINED": "1",
            "VIRSH_STATE": state,
            "VIRSH_STATE_AFTER_DESTROY": state_after_destroy or "",
            "VIRSH_FAIL_DESTROY": "1" if fail_destroy else "0",
            "ROOT_UUID": "root-uuid",
        },
    )
    calls = call_log.read_text(encoding="utf-8").splitlines() if call_log.is_file() else []
    return out, images, image_name, calls


def test_swap_refuses_a_live_guest_without_replace(tmp_path):
    out, images, name, calls = run_swap(tmp_path, existing=True, state="running", replace=False)
    assert out.returncode == 1 and "FATAL" in out.stderr and "not shut off" in out.stderr, out.stderr
    assert not any(c.startswith("qemu-img") for c in calls), calls  # refused before any convert
    assert not any(" destroy " in f" {c} " for c in calls), calls
    assert (images / name).read_text(encoding="utf-8") == "old image\n"


def test_swap_destroys_a_live_guest_only_after_the_new_image_is_proven(tmp_path):
    out, images, name, calls = run_swap(tmp_path, existing=True, state="running", replace=True)
    assert out.returncode == 0, out.stderr
    assert "swapped:" in out.stdout, out.stdout
    converts = [i for i, c in enumerate(calls) if c.startswith("qemu-img")]
    assert len(converts) == 2 and calls[converts[0]].endswith(".part") and "image-proof.raw" in calls[converts[1]], calls
    destroy = next(i for i, c in enumerate(calls) if " destroy " in f" {c} ")
    assert destroy > converts[1], calls  # proof first, then the guest comes down, then the mv
    assert (images / name).read_text(encoding="utf-8") == "image\n"
    assert not (images / f"{name}.part").exists()


def test_swap_wakes_a_pmsuspended_guest_before_destroying_it(tmp_path):
    out, _, _, calls = run_swap(tmp_path, existing=True, state="pmsuspended", replace=True)
    assert out.returncode == 0, out.stderr
    assert next(i for i, c in enumerate(calls) if " dompmwakeup " in f" {c} ") < next(
        i for i, c in enumerate(calls) if " destroy " in f" {c} "
    ), calls


def test_swap_keeps_the_old_image_when_destroy_fails_and_the_guest_is_still_up(tmp_path):
    out, images, name, calls = run_swap(tmp_path, existing=True, state="running", replace=True, fail_destroy=True)
    assert out.returncode == 1 and "destroy failed" in out.stderr, out.stderr
    assert any(" destroy " in f" {c} " for c in calls), calls
    assert (images / name).read_text(encoding="utf-8") == "old image\n"  # the mv never happened
    assert not (images / f"{name}.part").exists()


def test_swap_proceeds_when_destroy_fails_but_the_guest_is_now_shut_off(tmp_path):
    out, images, name, _ = run_swap(
        tmp_path, existing=True, state="running", replace=True, fail_destroy=True, state_after_destroy="shut off"
    )
    assert out.returncode == 0, out.stderr
    assert (images / name).read_text(encoding="utf-8") == "image\n"


def test_swap_does_not_destroy_when_there_is_no_image_to_overwrite(tmp_path):
    # A new-day image name: register.sh owns the destroy, the build must not take the guest down early.
    out, images, name, calls = run_swap(tmp_path, existing=False, state="running", replace=True)
    assert out.returncode == 0, out.stderr
    assert not any(" destroy " in f" {c} " for c in calls), calls
    assert (images / name).exists()


def test_swap_leaves_a_shut_off_guest_alone_without_replace(tmp_path):
    out, _, _, calls = run_swap(tmp_path, existing=True, state="shut off", replace=False)
    assert out.returncode == 0, out.stderr
    assert not any(" destroy " in f" {c} " for c in calls), calls


@pytest.mark.skipif(os.geteuid() == 0, reason="as root the build would really start; the root gate is the stop")
def run_build_args(tmp_path: Path, *args: str) -> subprocess.CompletedProcess:
    """build.sh with every tool stubbed, so argument parsing is reached without a real build."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in BUILD_TOOLS:
        if tool == "python3":
            continue
        script = bin_dir / tool
        script.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        script.chmod(0o755)
    return subprocess.run(
        ["bash", str(BUILD), *args],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "ARMARIUM_ENV_FILE": str(build_env(tmp_path)), "PATH": f"{bin_dir}:{os.environ['PATH']}"},
    )


def test_build_accepts_replace_and_dev_together(tmp_path):
    out = run_build_args(tmp_path, "--replace", "--dev")
    assert "usage" not in out.stderr and "run as root" in out.stderr, out.stderr


def test_build_rejects_an_unknown_argument(tmp_path):
    out = run_build_args(tmp_path, "--replase")
    assert out.returncode == 2 and "usage" in out.stderr, out.stderr
