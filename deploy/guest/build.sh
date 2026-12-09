#!/usr/bin/env bash
# Build the Armarium scraper VM image: a pinned Arch userland, the app's guest half, the
# proxy, the firewall, three systemd units — and nothing else.
#
# Must run as root (loop devices, chroot, pacstrap-equivalent). Nothing here touches the
# running VM: the artifact is a qcow2 in deploy/guest/images/ plus the kernel and initrd
# the libvirt domain boots with, and `make sync`/the runbook decide when a VM sees them.
#
# The point of building rather than hand-installing: the image is reproducible from
# pins.json + this file + the repo, and deploy/guest/images/manifest.json records what was
# actually installed, so "what is in the VM" is a question with a written answer.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
PINS="$HERE/pins.json"
GUEST_SRC="$HERE/guest"
IMAGES="$HERE/images"
ENV_FILE="${ARMARIUM_ENV_FILE:-$REPO/.env}"
# Root is asked for further down, after the env file has been read and its secrets checked. The order is
# deliberate: a blank `ARMARIUM_SUBMIT_TOKEN` is a five-second configuration fault, and a script that
# demands root first makes the operator become root to learn it — and leaves the check untestable from an
# ordinary shell. Nothing destructive happens before the root check below.
[[ -r $ENV_FILE ]] || { echo "no env file at $ENV_FILE (copy .env.example and fill it)" >&2; exit 1; }
for tool in qemu-img rsync curl losetup mkfs.ext4 blkid chroot tar zstd; do
  command -v "$tool" >/dev/null || { echo "missing tool: $tool" >&2; exit 1; }
done

json() { python3 -c "import json,sys; d=json.load(open('$PINS')); print(d$1)"; }
BASE_URL="$(json "['arch_bootstrap']['url']")"
BASE_SHA="$(json "['arch_bootstrap']['sha256']")"
VERSION="$(json "['image_version']")"
PACKAGES="$(python3 -c "import json; print(' '.join(json.load(open('$PINS'))['packages']))")"
DISK_GB="${ARMARIUM_GUEST_DISK_GB:-$(json "['disk_gb']")}"
RAM_MB="${ARMARIUM_GUEST_RAM_MB:-$(json "['ram_mb']")}"
VCPUS="${ARMARIUM_GUEST_VCPUS:-$(json "['vcpus']")}"
PI_PKG="$(json "['pi']['package']")"
PI_VERSION="$(json "['pi']['version']")"

# pins.json carries the SERVER's numbers, because that is where the 2000-chapter run happens.
# A dev laptop building for itself passes ARMARIUM_GUEST_RAM_MB=4096 and gets a guest that fits;
# the manifest records which profile was built, so "what did I actually test" has a written
# answer instead of a remembered one. Warning rather than refusing: this host may well be the
# server with something else hogging it, and the operator knows which.
if [[ -z ${ARMARIUM_GUEST_RAM_MB:-} ]]; then
  MEM_KB="$(awk '/MemAvailable/ {print $2}' /proc/meminfo)"
  if ((RAM_MB * 1024 > MEM_KB - 2097152)); then
    echo "note: pins want ${RAM_MB} MB for the guest and this host has only $((MEM_KB / 1024)) MB" >&2
    echo "      available. Build smaller on a laptop: ARMARIUM_GUEST_RAM_MB=4096 ./build.sh" >&2
  fi
fi

# the guest's own wiring, from the same .env the app reads  —
# .env is parsed literally, never sourced: this script runs as root, and a sourced
# .env executes whatever a stray $(...) in the file says.
eval "$(python3 "$HERE/parse_env.py" "$ENV_FILE")"
: "${ARMARIUM_VM_IP:?ARMARIUM_VM_IP (the guest address) missing in $ENV_FILE}"
: "${ARMARIUM_OPS_SUBNET:?ARMARIUM_OPS_SUBNET missing in $ENV_FILE}"
: "${ARMARIUM_GUEST_PORT:?ARMARIUM_GUEST_PORT missing in $ENV_FILE}"
: "${ARMARIUM_SUBMIT_PORT:?ARMARIUM_SUBMIT_PORT missing in $ENV_FILE}"

# Two secrets are baked into the image, and both are useless if they are baked empty — which is exactly
# what a first deploy does by accident, because a fresh .env has both lines present and blank.
# They cannot be pushed later the way the allowlist and the router exception can: the machine token *is*
# the credential every push is authenticated with, so a box built without one has no door left to walk
# in through, and fixing it costs a full rebuild. So the refusal belongs here, at the last moment it is
# still cheap.
for secret in ARMARIUM_SUBMIT_TOKEN ARMARIUM_LLM_API_KEY; do
  if [[ -z ${!secret:-} ]]; then
    echo "FATAL: $secret is empty in $ENV_FILE, and it would be baked into /etc/armarium/guest.env." >&2
    case "$secret" in
      ARMARIUM_SUBMIT_TOKEN) echo "  Without it the agent exits at startup ('ARMARIUM_SUBMIT_TOKEN is empty')" >&2
        echo "  and the app's submit listener answers 403 to everything. deploy/setup.sh generates one." >&2;;
      ARMARIUM_LLM_API_KEY) echo "  Without it no agent in this box can answer. It is the panel's" >&2
        echo "  LLM_API_KEY (ARMARIUM_PANEL_ENV); deploy/setup.sh copies it across." >&2;;
    esac
    exit 1
  fi
done

# ... and now the privilege. Everything above this line reads two files; everything below it mounts disks.
[[ $EUID -eq 0 ]] || { echo "run as root (loop devices + chroot): sudo ./build.sh" >&2; exit 1; }
GUEST_NET="${ARMARIUM_OPS_SUBNET}"
GUEST_GW="$(python3 -c "import ipaddress; print(next(ipaddress.ip_network('$GUEST_NET').hosts()))")"
GUEST_DNS="${ARMARIUM_GUEST_DNS:-$GUEST_GW}"
# where finished scrapes go back to: the host from ARMARIUM_SUBMIT_URL, cut out in pure
# bash. (The guest's firewall allows exactly this address and port, so a hostname would
# make the confinement depend on a resolver.)
SUBMIT_HOST="${ARMARIUM_SUBMIT_URL#*://}"
SUBMIT_HOST="${SUBMIT_HOST%%/*}"
SUBMIT_HOST="${SUBMIT_HOST%%:*}"
[[ -n $SUBMIT_HOST ]] || SUBMIT_HOST="$GUEST_GW"

CACHE=/var/cache/armarium-guest-build
WORK="$(mktemp -d /var/tmp/armarium-guest-build.XXXXXX)"
LOOP=""
cleanup() {
  set +e
  awk -v p="$WORK/disk" '$2 ~ "^"p"(/|$)" {print $2}' /proc/mounts | sort -r \
    | while read -r m; do umount -l "$m" 2>/dev/null; done
  [[ -n $LOOP ]] && losetup -d "$LOOP" 2>/dev/null
  losetup -j "$WORK/root.raw" 2>/dev/null | cut -d: -f1 | xargs -r -n1 losetup -d 2>/dev/null
  rm -rf "$WORK"
}
trap cleanup EXIT

echo "==> [1/7] pinned Arch bootstrap"
mkdir -p "$CACHE" "$IMAGES"
TARBALL="$CACHE/$(basename "$BASE_URL")"
if [[ ! -f $TARBALL ]]; then
  curl -fsSL -o "$TARBALL.part" "$BASE_URL"
  echo "$BASE_SHA  $TARBALL.part" | sha256sum -c - >/dev/null
  mv "$TARBALL.part" "$TARBALL"
else
  echo "$BASE_SHA  $TARBALL" | sha256sum -c - >/dev/null
fi
mkdir -p "$WORK/rootfs"
tar --zstd -xf "$TARBALL" -C "$WORK/rootfs"
mv "$WORK/rootfs/root.x86_64" "$WORK/rootfs.tmp" && rm -rf "$WORK/rootfs" && mv "$WORK/rootfs.tmp" "$WORK/rootfs"

echo "==> [2/7] root disk (${DISK_GB}G ext4, label armarium-root)"
# built RAW and converted at the end: mkfs on a sparse qcow2 sees the on-disk size, not
# the virtual one, and ships a 20 KB filesystem
qemu-img create -f raw "$WORK/root.raw" "${DISK_GB}G" >/dev/null
mkfs.ext4 -q -L armarium-root "$WORK/root.raw"
LOOP="$(losetup -f --show "$WORK/root.raw")"
ROOT_UUID="$(blkid -s UUID -o value "$LOOP")"
mkdir -p "$WORK/disk"
mount "$LOOP" "$WORK/disk"
rsync -a --delete "$WORK/rootfs/" "$WORK/disk/"
mkdir -p "$WORK/disk/dev/pts" "$WORK/disk/run"
mount --bind /dev "$WORK/disk/dev"
mount --bind /dev/pts "$WORK/disk/dev/pts"
mount -t proc proc "$WORK/disk/proc"
mount -t sysfs sys "$WORK/disk/sys"
mount --bind /run "$WORK/disk/run"
mount --make-rprivate "$WORK/disk" 2>/dev/null || true
# the bootstrap ships no usable resolver config and the chroot shares the host's netns
if grep -q "^nameserver" /etc/resolv.conf 2>/dev/null; then
  cp /etc/resolv.conf "$WORK/disk/etc/resolv.conf"
else
  cp /run/systemd/resolve/resolv.conf "$WORK/disk/etc/resolv.conf" 2>/dev/null || true
fi

echo "==> [3/7] package set (full upgrade, never a partial -Sy)"
cat > "$WORK/chroot-packages.sh" <<'CHROOT'
set -euo pipefail
printf 'Server = https://geo.mirror.pkgbuild.com/$repo/os/$arch\nServer = https://mirror.rackspace.com/archlinux/$repo/os/$arch\n' >/etc/pacman.d/mirrorlist
mkdir -p /var/lib/pacman/gpg
pacman-key --init >/dev/null 2>&1 || true
pacman-key --populate archlinux >/dev/null 2>&1 || true
rm -f /var/lib/pacman/db.lck
read -r -a PKGS <<<"$PACKAGES"
# -Syu, not -Sy: a partial upgrade leaves the pinned glibc/systemd from the bootstrap
# under today's packages, and Arch does not support that. The failures it produces are
# the quiet kind (a daemon that refuses to start on a PAM skew, in an image that
# otherwise boots happily).
pacman -Syu --noconfirm --needed "${PKGS[@]}" >/tmp/pacman.log 2>&1 || { tail -30 /tmp/pacman.log; exit 1; }
pacman -Qq >/tmp/pkglist.txt
# The translation agents are real `pi` runs, and they run here rather than in the app
# container: the text they read is hostile scraped input, and a tool-using agent eating it
# belongs in the box that already eats hostile pages. Pinned to one version and verified
# below, because the guest runner execs `pi` from PATH and an image that boots healthy but
# cannot start an agent is precisely what a build gate exists to prevent.
npm config set fund false update-notifier false >/dev/null 2>&1 || true
npm install -g --no-audit --no-fund "$PI_PKG@$PI_VERSION" >/tmp/npm.log 2>&1 \
  || { tail -30 /tmp/npm.log; exit 1; }
node --version >/tmp/node-version.txt
pi --version >/tmp/pi-version.txt 2>&1 || pi --version >/tmp/pi-version.txt 2>&1
npm ls -g --depth=0 --json >/tmp/npm-global.json 2>/dev/null || echo '{}' >/tmp/npm-global.json
CHROOT
cp "$WORK/chroot-packages.sh" "$WORK/disk/chroot-packages.sh"
env LC_ALL=C TZ=UTC PACKAGES="$PACKAGES" PI_PKG="$PI_PKG" PI_VERSION="$PI_VERSION" \
  chroot "$WORK/disk" /usr/bin/bash /chroot-packages.sh </dev/null
# Copy out every fact the chroot recorded, NOW, while the disk is still mounted.
#
# Step 6 unmounts the disk before the manifest is written, so a reader that reaches into
# $WORK/disk/tmp at that point reads nothing — and the first version of this script answered that
# with `|| pacman -Qq`, which wrote the BUILDING MACHINE's package list into the manifest as if it
# were the image's. Every manifest built until 2026-12-09 recorded the build host's own desktop
# (1333 packages: plasma-workspace, firefox, kdeconnect) and omitted the four packages the image
# certainly has — linux, nodejs, npm, python-httpx — which are exactly the four a desktop box does
# not carry. The fallback did not degrade a record, it fabricated one, and this record is the only
# answer to "what is actually in this image" (pins.json's own note: `pacman -Qq` in the manifest is
# the complete dependency record). A missing fact is allowed; an invented one is not.
mkdir -p "$WORK/facts"
for f in pkglist.txt pi-version.txt node-version.txt npm-global.json; do
  cp "$WORK/disk/tmp/$f" "$WORK/facts/$f" 2>/dev/null || : >"$WORK/facts/$f"
done
[[ -s "$WORK/facts/pkglist.txt" ]] || {
  echo "FATAL: the image wrote no package list (/tmp/pkglist.txt inside the chroot is empty)." >&2
  echo "       Recording SOME list in the manifest is worse than recording none: the only other" >&2
  echo "       list available here is the build host's, and that is not what is in the image." >&2
  exit 1
}
# The other half of the same gate: a list that is present but is not the pinned set is the same lie
# in a smaller size. These four were the tell on the 0.2.6 manifest; checking every pin turns that
# discovery from a manual diff into a build failure. Extracted and run by
# `test/integration/test_guest_build.py`, so the gate itself is what gets tested.
python3 - "$PINS" "$WORK/facts/pkglist.txt" <<'PYGATE'
import json, pathlib, sys

pins_path, pkglist_path = sys.argv[1], sys.argv[2]
raw = pathlib.Path(pkglist_path).read_text(encoding="utf-8", errors="replace")
recorded = {line.strip() for line in raw.splitlines() if line.strip()}
if not recorded:
    print(
        f"FATAL: {pkglist_path} is empty: the image recorded no package list, and the only other\n"
        f"       list available on a build host is its own — which is not what is in the image.",
        file=sys.stderr,
    )
    raise SystemExit(1)
try:
    want = json.loads(pathlib.Path(pins_path).read_text(encoding="utf-8")).get("packages") or []
except (OSError, ValueError) as e:
    print(f"FATAL: {pins_path} cannot be read to check the image against it: {e}", file=sys.stderr)
    raise SystemExit(1) from e
missing = sorted({str(p) for p in want if str(p).strip()} - recorded)
if missing:
    print(
        f"FATAL: pins.json installs {', '.join(missing)} and the image's package list does not "
        "contain it.\n"
        "       Either the install skipped it or this list is not the image's — the manifest has to\n"
        "       describe the disk, so the build stops rather than recording it.",
        file=sys.stderr,
    )
    raise SystemExit(1) from None
print(f"    package record: {len(recorded)} package(s), every pin present")
PYGATE
echo "    installed: $(tr '\n' ' ' <"$WORK/facts/pkglist.txt" | cut -c1-140)..."
# The agent runs `pi` from PATH, so "it installed" is not the gate — "it runs, at the version
# the pins claim" is. A drift here would show up as every translate job failing in the guest,
# after the image had been shipped, defined and booted.
PI_BUILT="$(tr -d '\r' <"$WORK/facts/pi-version.txt" | tr -d '[:space:]')"
NODE_BUILT="$(tr -d '[:space:]' <"$WORK/facts/node-version.txt")"
case "$PI_BUILT" in
*"$PI_VERSION"*) echo "    agent runtime: node $NODE_BUILT, pi $PI_BUILT (pinned $PI_VERSION)" ;;
*)
  echo "FATAL: pi in the image reports '$PI_BUILT', pins.json says $PI_VERSION" >&2
  echo "       either the pin is a lie or the install went somewhere else — fix one, on purpose" >&2
  exit 1
  ;;
esac

echo "==> [4/7] the guest's own files (app half, proxy, firewall, units)"
# Only what the guest needs, as an explicit allowlist. A deny list would drift the moment
# the app grows a new module, and the direction it drifts is the bad one: a guest that
# gains the chapter database or the model client has more ways to be wrong, and nothing
# would notice. The import check at the end of this step is what catches a missing entry.
GUEST_MODULES=(
  app/__init__.py app/env.py app/fetch.py app/guest_evidence.py app/pacing.py
  app/scrape_contract.py
  # The translation jobs. `translate_contract` is the *shape* of a job and the byte checks on
  # what comes back, and it reaches the box through `agent_config` (the role's tool list and
  # flags) and through `app.library` (which cast entries the chapter names, and how a file
  # parses). None of them reads a database, a blob store or a model client: the guest holds the
  # rules of the contract, never the app's state. `app.library.reconcile` and `app.library.migrate` are deliberately absent —
  # they import `repo`, `db` and `store`, and a guest that can open the chapter table is a guest
  # that has more ways to be wrong than this one should have.
  app/translate_contract.py app/agent_config.py
  app/library/__init__.py app/library/entries.py app/library/index.py app/library/layout.py
  app/text/__init__.py app/text/encoding.py app/text/normalize.py
  app/text/html_extract.py app/text/split.py app/text/numerals.py
  app/guest/__init__.py app/guest/agent.py
  adapters/__init__.py adapters/base.py adapters/registry.py
)
mkdir -p "$WORK/disk/opt/armarium"
for f in "${GUEST_MODULES[@]}"; do
  [[ -f $REPO/$f ]] || { echo "FATAL: $f is in the guest module list but not in the repo" >&2; exit 1; }
  install -D -m 0644 "$REPO/$f" "$WORK/disk/opt/armarium/$f"
done
# --chown=0:0 on every copy below: `rsync -a` preserves the *build machine's* uid, and a tree
# owned by uid 1000 inside the guest is a tree owned by whoever turns out to hold 1000 there.
# Today that is nobody; the day a package adds a user at 1000, the read-only role briefs and the
# unit files under /etc become writable by a service account. `install -m 0644` above already
# lands as root; only the rsyncs had this.
rsync -a --chown=0:0 "$REPO/deploy/" "$WORK/disk/opt/armarium/deploy/" --exclude='__pycache__' --exclude='images/'
# What each agent role is told and what it may touch. Read-only in the image: an agent that
# can rewrite its own brief has stopped being constrained by it, and the manifest covers every
# file here so "is the VM behind the checkout?" includes the prompts.
[[ -f $REPO/agent-config/roles.json ]] || { echo "FATAL: agent-config/roles.json is missing" >&2; exit 1; }
rsync -a --chown=0:0 "$REPO/agent-config/" "$WORK/disk/opt/armarium/agent-config/" --exclude='__pycache__'
chmod -R a-w "$WORK/disk/opt/armarium/agent-config"
rsync -a --chown=0:0 "$GUEST_SRC/armarium-proxy.py" "$WORK/disk/usr/local/bin/armarium-proxy.py"
rsync -a --chown=0:0 "$GUEST_SRC/armarium-nftables.sh" "$WORK/disk/usr/local/sbin/armarium-nftables.sh"
rsync -a --chown=0:0 "$GUEST_SRC/armarium-bootreport.sh" "$WORK/disk/usr/local/sbin/armarium-bootreport.sh"
# Not a daemon: the answer to "does the agent runtime work in this box", runnable from ssh or by
# hand after a rebuild. In the image, because the box it tests is the only place it can be asked.
rsync -a --chown=0:0 "$GUEST_SRC/armarium-agent-smoke.sh" "$WORK/disk/usr/local/bin/armarium-agent-smoke.sh"
chmod 0755 "$WORK/disk/usr/local/bin/armarium-proxy.py" \
  "$WORK/disk/usr/local/bin/armarium-agent-smoke.sh" \
  "$WORK/disk/usr/local/sbin/armarium-nftables.sh" "$WORK/disk/usr/local/sbin/armarium-bootreport.sh"
rsync -a --chown=0:0 "$GUEST_SRC/systemd/" "$WORK/disk/etc/systemd/system/"

# The agent's memory ceiling is a generated drop-in, not a value in the shipped unit. It is the cap that
# decides how many `pi` sessions fit in this box — `agent_concurrency` in the app's settings asks for a
# number, and this is the number that answers it — so a constant baked into the image contradicts every
# guest built at a different size: the 8 GB server profile would ship `MemoryMax=3G`, letting the operator
# raise concurrency in the UI and then have the cgroup kill the runs for a reason no screen mentions.
# A drop-in rather than an in-place rewrite because the manifest hashes the installed unit against the
# checkout's copy to answer "is this VM behind?" — editing the file during the build would report that
# unit as drift on every boot, forever. Same shape as the app's own `ReadWritePaths` drop-in.
# Leave about a gigabyte for the rest of the box (proxy, nftables, sshd, node's page cache) and give the
# agent the rest; floor of 1G so a small dev guest still gets a usable ceiling.
AGENT_MEM_MB=$(( RAM_MB > 2048 ? RAM_MB - 1024 : 1024 ))
install -d -m 0755 "$WORK/disk/etc/systemd/system/armarium-agent.service.d"
{
  echo "# generated by deploy/guest/build.sh — this box was built with ${RAM_MB} MB for ${VCPUS} vCPU(s)"
  echo "# Change the size with ARMARIUM_GUEST_RAM_MB and rebuild; change the shipped default in"
  echo "# deploy/guest/guest/systemd/armarium-agent.service, which this file overrides."
  echo "[Service]"
  echo "MemoryMax=${AGENT_MEM_MB}M"
} > "$WORK/disk/etc/systemd/system/armarium-agent.service.d/30-memory.conf"
chmod 0644 "$WORK/disk/etc/systemd/system/armarium-agent.service.d/30-memory.conf"
echo "    agent memory ceiling: ${AGENT_MEM_MB}M of ${RAM_MB}M (drop-in; the unit's own default is overridden)"

# two unprivileged users: the agent holds the machine token, the proxy holds nothing but
# the allowlist. Running both as root would make the uid match in the firewall meaningless.
cat > "$WORK/chroot-system.sh" <<'CHROOT'
set -euo pipefail
# Explicit gids from a block Arch's `-r` allocation never reaches, and no `-r` at all. A
# clean build of this image once gave `armarium` and `avahi` the same gid, which made the
# "group readable by the agent" bit on /etc/armarium/guest.env a grant to an unrelated daemon
# and every `chown :armarium` a coin flip. Nothing looks wrong from either side: `getent group
# armarium` answers, `ls -l` answers, and both are wrong because the name resolves to whichever
# duplicate the file reaches first.
free_gid() {
  for n in $(seq 470 499); do
    awk -F: -v i="$n" '$3==i {found=1} END {exit found ? 1 : 0}' /etc/group && { echo "$n"; return; }
  done
  echo "no free gid in 470-499" >&2; return 1
}
getent group armarium >/dev/null || groupadd -g "$(free_gid)" armarium
getent group armarium-proxy >/dev/null || groupadd -g "$(free_gid)" armarium-proxy
id -u armarium >/dev/null 2>&1 || useradd -r -g armarium -d /var/lib/armarium -s /usr/bin/nologin armarium
id -u armarium-proxy >/dev/null 2>&1 || useradd -r -g armarium-proxy -d /nonexistent -s /usr/bin/nologin armarium-proxy
mkdir -p /var/lib/armarium /etc/armarium
chown armarium:armarium /var/lib/armarium
chmod 0750 /var/lib/armarium

# Two accounts sharing an id is the failure this image cannot afford: the confinement is
# written in names — `meta skuid $(id -u armarium-proxy)` in the firewall, `User=` in the
# units, `chown :armarium` in this script — and if `armarium` and some Arch service answer to
# the same number, every one of those is a coin flip. A collision is invisible from either
# side: `getent group armarium` answers, `ls -l` answers, and both are wrong, because the name
# resolves to whichever duplicate the file reaches first. So assert the databases at the source,
# in both directions, and fail the build rather than boot a guest whose isolation is a guess.
awk -F: 'seen[$3]++ { print "DUPLICATE GID " $3 ": " $1 " and " seen[$3]; dup=1 } END { exit dup ? 1 : 0 }' /etc/group
awk -F: 'seen[$3]++ { print "DUPLICATE UID " $3 ": " $1; dup=1 } END { exit dup ? 1 : 0 }' /etc/passwd
for pair in group:armarium group:armarium-proxy user:armarium user:armarium-proxy; do
  kind="${pair%%:*}"; name="${pair##*:}"
  case "$kind" in group) db=/etc/group ;; user) db=/etc/passwd ;; esac
  num="$(awk -F: -v n="$name" '$1==n {print $3; exit}' "$db")"
  hits="$(awk -F: -v i="$num" '$3==i' "$db" | wc -l)"
  if [ -z "$num" ] || [ "$hits" != 1 ]; then
    echo "$name: id '$num' matches $hits entries in $db" >&2
    awk -F: -v i="$num" '$3==i {print "  " $1 " " $3}' "$db" >&2
    exit 1
  fi
done
# an unpopulated machine-id makes systemd-firstboot prompt interactively and hang boot
head -c 16 /dev/urandom | od -An -v -tx1 | tr -d ' \n' >/etc/machine-id
chmod 0444 /etc/machine-id
ln -sf /dev/null /etc/systemd/system/systemd-firstboot.service
ssh-keygen -A >/dev/null 2>&1 || true
# sshd too: the doctor and the operator need a way in, and a guest you can only reach
# through its one open port is a guest you cannot debug when that port is the problem
systemctl enable sshd armarium-nft armarium-nft.path armarium-proxy armarium-agent \
  armarium-bootreport systemd-networkd systemd-resolved
CHROOT
cp "$WORK/chroot-system.sh" "$WORK/disk/chroot-system.sh"
chroot "$WORK/disk" /usr/bin/bash /chroot-system.sh </dev/null
rm -f "$WORK/disk/chroot-system.sh" "$WORK/disk/chroot-packages.sh"

# the env the units read. Written here so the guest and the host cannot disagree, and
# readable by the agent only: it contains the machine token.
# 077 for this file only, and back to 022 the moment it is written. Leaving 077 in effect for
# the rest of the build was enough to break the guest outright: the templated
# /etc/systemd/network/10-armarium.network came out 0600 root:root, systemd-networkd runs as
# User=systemd-network, and a networkd that cannot read its own .network file leaves the link
# *unmanaged* — no address, no carrier, tx_packets 0, and a box that is up, booted cleanly,
# reports no failed unit, and cannot be reached or logged into. The resolved drop-in came out
# 0600 in a 0700 directory the same way.
umask 077
cat >"$WORK/disk/etc/armarium/guest.env" <<ENV
# Written by deploy/guest/build.sh from the repo's .env at $(date -u +%FT%TZ).
# Image version $VERSION. This file's existence is also how the agent knows it is running
# inside the image (it gates the systemctl reload path on it).
ARMARIUM_VM_IP=$ARMARIUM_VM_IP
ARMARIUM_EDGE_SUBNET=${ARMARIUM_EDGE_SUBNET:-$ARMARIUM_OPS_SUBNET}
ARMARIUM_OPS_SUBNET=$ARMARIUM_OPS_SUBNET
ARMARIUM_EDGE_GATEWAY=$GUEST_GW
ARMARIUM_GUEST_PORT=$ARMARIUM_GUEST_PORT
ARMARIUM_GUEST_BIND=0.0.0.0
# 80 and 443 in production; see the comment in armarium-nftables.sh for why it is a setting
ARMARIUM_EGRESS_PORTS="${ARMARIUM_EGRESS_PORTS:-80 443}"
ARMARIUM_GUEST_PROXY=http://127.0.0.1:${ARMARIUM_GUEST_PROXY##*:}
ARMARIUM_GUEST_STATE=/var/lib/armarium
# How many agent runs this box accepts at once. It has to match the app's 'agent_concurrency' setting or
# the extra jobs queue inside the box instead of in the queue where the operator can see them, and until
# now the only way to set it was to edit /etc/armarium/guest.env on a running guest — a file the image
# overwrites at the next build, so the box silently went back to 1.
ARMARIUM_GUEST_CONCURRENCY=${ARMARIUM_GUEST_CONCURRENCY:-1}
ARMARIUM_GUEST_FIREWALL_STATE=${ARMARIUM_GUEST_FIREWALL_STATE:-/run/armarium}
ARMARIUM_SUBMIT_URL=http://$SUBMIT_HOST:$ARMARIUM_SUBMIT_PORT
ARMARIUM_SUBMIT_HOST=$SUBMIT_HOST
ARMARIUM_SUBMIT_PORT=$ARMARIUM_SUBMIT_PORT
ARMARIUM_SUBMIT_TOKEN=${ARMARIUM_SUBMIT_TOKEN:-}
# The agents reach the model router from this box, so the key lives here too: egress from the
# guest is confined to the router, the scrape allowlist and the app's submit listener, which is
# what makes handing it a key a deliberate trade rather than a leak.
ARMARIUM_LLM_API_KEY=${ARMARIUM_LLM_API_KEY:-}
# Which router the firewall opens, pushed by the app because the address is a setting in its
# database, not a fact about this build. Empty until the app pushes it; the nftables unit then
# reports the router exception as none, and the doctor says so out loud. No backticks in this
# heredoc, and 'make check' now refuses one: the block is unquoted so that $VERSION expands, and a
# backtick pair in a comment here runs a command as root and silently substitutes nothing — which is
# how 'agent_concurrency: command not found' appeared in a build whose only crime was a sentence
# about concurrency, in a file that already carried this warning about itself.
ARMARIUM_ROUTER_EXCEPTION=/var/lib/armarium/router-exception.json
ENV
umask 022
chmod 0640 "$WORK/disk/etc/armarium/guest.env"
# The ids, resolved from inside the image and written down there. The running units use the
# image's names (`User=armarium`, `meta skuid $(id -u armarium)`), so the host guessing numbers
# from the image's passwd/group is the wrong authority — and if a name is missing or ambiguous,
# `chroot ... chown` fails where a numeric guess would silently succeed and grant the wrong
# daemon. `etc/armarium/build-ids.env` is the record of what the image actually has.
ids="$WORK/disk/etc/armarium/build-ids.env"
: >"$ids"
for kind in group user; do
  case "$kind" in group) file=/etc/group ;; user) file=/etc/passwd ;; esac
  for name in armarium armarium-proxy; do
    db="$WORK/disk$file"
    num="$(awk -F: -v n="$name" '$1==n {print $3; exit}' "$db")"
    hits="$(awk -F: -v i="$num" '$3==i' "$db" | wc -l)"
    if [ -z "$num" ] || [ "$hits" != 1 ]; then
      echo "FATAL: $name resolves to '$num' ($hits entries with that id) in $db" >&2
      awk -F: -v i="$num" '$3==i {print "  " $1 " " $3}' "$db" >&2
      exit 1
    fi
    printf '%s_%s=%s\n' "$(echo "$kind" | tr '[:lower:]' '[:upper:]')" \
      "$(echo "$name" | tr '[:lower:]-' '[:upper:]_')" "$num" >>"$ids"
  done
done
chmod 0644 "$ids"
chroot "$WORK/disk" /usr/bin/chown root:armarium /etc/armarium/guest.env </dev/null
# Prove the thing the mode is *for*: not that guest.env is 0640, but that the group holding the
# read bit is the agent's group. `stat` has to run inside the image for this to mean anything —
# on the host, gid 470 is `UNKNOWN`, because these accounts exist only in the image, which is
# the same reason `chown armarium:` cannot be done out here either.
own="$(chroot "$WORK/disk" /usr/bin/stat -c '%U:%G' /etc/armarium/guest.env </dev/null)"
if [ "$own" != "root:armarium" ]; then
  echo "FATAL: guest.env is owned $own, not root:armarium" >&2
  exit 1
fi

# the proxy starts with an empty allowlist: the app pushes the real one from its DB, and a
# guest that shipped with sites in it would be a guest with undeclared permissions
cat >"$WORK/disk/var/lib/armarium/proxy-allowlist.json" <<'SEED'
{"listen": "127.0.0.1:PROXYPORT", "dns_via_proxy": true, "default": "deny",
 "domains": [], "sha256": "", "note": "seeded empty by build.sh: the app pushes the real list"}
SEED
sed -i "s/PROXYPORT/${ARMARIUM_GUEST_PROXY##*:}/" "$WORK/disk/var/lib/armarium/proxy-allowlist.json"
# The directory's group is the boundary for the allowlist: the agent recreates the file as
# `armarium:armarium` (a file's group comes from its creator, not its directory), so 0644 plus a
# 0750 directory owned by `armarium-proxy` is what makes it readable by exactly the proxy and no
# one else. The seeded file gets the group as a courtesy for the first seconds of boot.
chroot "$WORK/disk" /usr/bin/chown armarium:armarium-proxy /var/lib/armarium/proxy-allowlist.json </dev/null
own="$(chroot "$WORK/disk" /usr/bin/stat -c '%U:%G' /var/lib/armarium/proxy-allowlist.json </dev/null)"
if [ "$own" != "armarium:armarium-proxy" ]; then
  echo "FATAL: proxy-allowlist.json is owned $own, not armarium:armarium-proxy" >&2
  exit 1
fi
chmod 0640 "$WORK/disk/var/lib/armarium/proxy-allowlist.json"

sed -e "s/@GUEST_ADDR@/$ARMARIUM_VM_IP\/$((${GUEST_NET##*/}))/g" \
    -e "s/@GUEST_GW@/$GUEST_GW/g" -e "s/@GUEST_DNS@/$GUEST_DNS/g" \
    "$GUEST_SRC/10-armarium.network.in" >"$WORK/disk/etc/systemd/network/10-armarium.network"
# Neither file is a secret, and neither is read by root: systemd-networkd runs as
# `User=systemd-network` and systemd-resolved as its own user. A mode that only root can read
# is not "hardened", it is a link that never comes up — which is how this build shipped once.
chmod 0644 "$WORK/disk/etc/systemd/network/10-armarium.network"
mkdir -p "$WORK/disk/etc/systemd/resolved.conf.d"
chmod 0755 "$WORK/disk/etc/systemd/resolved.conf.d"
sed -e "s/@GUEST_DNS@/$GUEST_DNS/g" "$GUEST_SRC/51-armarium-resolved.conf.d.in" \
    >"$WORK/disk/etc/systemd/resolved.conf.d/51-armarium.conf"
chmod 0644 "$WORK/disk/etc/systemd/resolved.conf.d/51-armarium.conf"
# root over the serial console stays locked (no password in an image that is built, not
# installed); the operator gets in with a key. No key file -> no authorized_keys, and the
# build says so instead of shipping a guest nobody can log into.
DEPLOY_KEY="$HERE/guest_key.pub"
if [[ -f $DEPLOY_KEY ]]; then
  mkdir -p "$WORK/disk/root/.ssh"
  install -m 0600 "$DEPLOY_KEY" "$WORK/disk/root/.ssh/authorized_keys"
  chmod 0700 "$WORK/disk/root/.ssh"
else
  echo "    note: no $DEPLOY_KEY — the image will have no way in but the agent's port." >&2
  echo "          ssh-keygen -t ed25519 -N '' -f $HERE/guest_key" >&2
fi
echo armarium-guest >"$WORK/disk/etc/hostname"
# /var/lib/armarium is tmpfs on purpose. The agent writes three things there — the proxy's
# allowlist, the politeness state, its journal — and one boot with the root mounted read
# only turned "the app pushed the allowlist" into a lie the health endpoint told (the write
# failed, the digest in healthz did not). Nothing in there is worth a disk: the app pushes
# the list on every pass, and pacing re-learns in one chapter.
GUEST_UID="$(chroot "$WORK/disk" id -u armarium)"
# the *proxy's* group owns the mount, not the agent's: the agent (uid armarium) writes the
# allowlist as owner, the proxy (uid armarium-proxy) reads it as group. Group=armarium with
# mode 0750 left the proxy unable to descend into /var/lib/armarium at all, which it
# reported as "allowlist of 0" — indistinguishable from an empty list, so every fetch was
# denied and nothing said "permission denied" anywhere.
PROXY_GID="$(chroot "$WORK/disk" id -g armarium-proxy)"
cat >"$WORK/disk/etc/fstab" <<FSTAB
# / etc/fstab -- root by UUID: the disk is the only filesystem the guest owns
UUID=$ROOT_UUID  /  ext4  defaults  0 1
tmpfs  /var/lib/armarium  tmpfs  defaults,mode=0750,uid=$GUEST_UID,gid=$PROXY_GID  0  0
FSTAB

# The build gate for this whole step: if a module the agent imports is not in the list
# above, the guest boots "healthy" and every dispatch fails with ModuleNotFoundError —
# which is exactly the failure a build should not be able to ship.
if ! chroot "$WORK/disk" /usr/bin/env PYTHONPATH=/opt/armarium ARMARIUM_SUBMIT_TOKEN=buildcheck \
     /usr/bin/python -c 'import app.guest.agent as a, adapters; print("    guest imports ok:", a.AGENT_VERSION, "adapters:", ",".join(sorted(adapters.REGISTRY)))' </dev/null; then
  echo "FATAL: the guest cannot import its own agent — the module list in build.sh is incomplete" >&2
  exit 1
fi

echo "==> [5/7] boot files"
[[ -f $WORK/disk/boot/vmlinuz-linux ]] || { echo "FATAL: no vmlinuz-linux in the image (linux package missing?)" >&2; exit 1; }
cp "$WORK/disk/boot/vmlinuz-linux" "$WORK/vmlinuz"
cp "$WORK/disk/boot/initramfs-linux.img" "$WORK/initramfs.img"

echo "==> [6/7] quiesce, convert, manifest"

# A daemon spawned in the chroot outlives the chroot shell — pacman-key's gpg-agent is the
# known one — and its open reference is what makes the root unmount EBUSY. Match by
# /proc/<pid>/root and /cwd, never by process name: the pid namespace is the host's, so a
# name match would kill host processes.
disk_holders() {
  local p r c where
  for p in /proc/[0-9]*; do
    r="$(readlink "$p/root" 2>/dev/null)" || continue
    c="$(readlink "$p/cwd" 2>/dev/null)" || continue
    where=""
    case "$r" in "$WORK/disk"|"$WORK/disk"/*) where="root=$r" ;; esac
    case "$c" in "$WORK/disk"|"$WORK/disk"/*) where="${where:+$where, }cwd=$c" ;; esac
    [[ -n $where ]] || continue
    printf '%s\t%s\t%s\n' "${p#/proc/}" "$where" "$(tr '\0' ' ' <"$p/cmdline" 2>/dev/null)"
  done
}
while IFS=$'\t' read -r pid where cmd; do
  echo "    killing lingering build process $pid — $cmd ($where)"
  kill -9 "$pid" 2>/dev/null || true
done < <(disk_holders)
# a SIGKILLed agent does not unlink its own sockets; do not ship them
rm -f "$WORK/disk"/var/lib/pacman/gpg/S.gpg-agent* "$WORK/disk"/etc/pacman.d/gnupg/S.gpg-agent* 2>/dev/null
sync
# the root mount is NOT a pseudo mount: lazy-unmounting it leaves ext4 mounted and dirty
# while losetup -d reports success, and the convert would then read a stale page cache --
# a bootable image that silently lacks the last seconds of writes
for m in "$WORK/disk/dev/pts" "$WORK/disk/proc" "$WORK/disk/sys" "$WORK/disk/run" "$WORK/disk/dev"; do
  # `if`, not `&&`: with set -e a body whose last command is a false `mountpoint -q`
  # (already unmounted, the normal case) ends the whole build silently
  if mountpoint -q "$m"; then
    umount "$m" 2>/dev/null || umount -l "$m" 2>/dev/null || true
  fi
done
umount -R "$WORK/disk" 2>/dev/null || umount "$WORK/disk" 2>/dev/null \
  || { echo "FATAL: $WORK/disk is busy — refusing to image a dirty filesystem" >&2; findmnt -R "$WORK/disk" >&2; exit 1; }
# the detach is deferred while anything holds the block device, so re-issue it and wait:
# converting a still-attached raw file reads the page cache, and the image would silently
# lack the last writes while booting perfectly
LOOP_DEV="$LOOP"; LOOP=""
# Up to 90 s: the loop device's autoclear waits for the last write of the just-unmounted
# filesystem to reach the backing file, and on a slow disk that is not instant. Detaching
# early is what we refuse to do, not what we retry around.
# `losetup_attached`, not `losetup -j | grep -q .`. This file runs under `set -euo pipefail`, and a
# pipeline ending in `grep -q` is not a test of the output there: `grep -q` exits the moment it matches,
# `losetup` is still writing, takes SIGPIPE, and the pipeline's status is 141 — which reads as "nothing
# attached". The first reader of that answer is the guard below, which exists to refuse converting a disk
# the kernel may still be writing; a false "detached" is a build that ships a qcow2 whose bytes are not the
# bytes of the filesystem it just made. One process, asked for its output, is the only honest form of the
# question.
losetup_attached() {
  local out
  out="$(losetup -j "$1" 2>/dev/null || true)"
  [ -n "$out" ]
}
for _ in $(seq 1 10); do
  losetup -d "$LOOP_DEV" 2>/dev/null
  losetup_attached "$WORK/root.raw" || break
  sleep 1
done
# What we actually refuse to convert is a filesystem that is still MOUNTED, or a file
# still opened by a process: either one means the bytes we would read are not the bytes the
# build wrote. A loop attachment with neither is a different thing — the kernel keeps a
# just-detached loop device for a while on this machine (reproducible with a 64 MB file and
# no chroot: umount -R succeeds, no mount remains, no process holds it, the device lingers)
# — and the raw file's own page cache is the authoritative copy once the unmount returned,
# because loop writes through exactly that cache. So: refuse on mount or opener, and say
# out loud when the only thing left is the deferred detach.
if losetup_attached "$WORK/root.raw"; then
  # `|| true` inside the substitution: findmnt exits 1 when nothing is mounted, and an
  # assignment takes its status — with set -e that kills the build silently at the exact
  # point where everything is fine
  MOUNTS_LEFT="$(findmnt -R --noheadings "$WORK/disk" 2>/dev/null || true)"
  OPENERS="$(fuser "$WORK/root.raw" 2>/dev/null || true)"
  if [[ -n $MOUNTS_LEFT || -n $OPENERS ]]; then
    echo "FATAL: $WORK/root.raw is in use — refusing to convert it" >&2
    [[ -n $MOUNTS_LEFT ]] && printf '%s\n' "$MOUNTS_LEFT" | sed 's/^/    still mounted: /' >&2
    [[ -n $OPENERS ]] && echo "    open by pids: $OPENERS" >&2
    exit 1
  fi
  echo "    note: the loop device is still attached but nothing is mounted and no process"
  echo "    holds the file: converting from the raw file's own page cache, which is the"
  echo "    copy ext4 wrote through (deferred detach, not a half-written image)"
fi
BUILD_DATE="$(date -u +%Y%m%d)"
IMAGE="armarium-guest-$VERSION-$BUILD_DATE.qcow2"
# never rewrite the file a running domain is booting from
if [[ -f $IMAGES/$IMAGE ]] && virsh dominfo armarium-guest >/dev/null 2>&1 \
   && [[ "$(virsh domstate armarium-guest 2>/dev/null)" != "shut off" ]]; then
  echo "FATAL: $IMAGE already exists and armarium-guest is not shut off — the convert would replace the disk under a live VM" >&2
  exit 1
fi
qemu-img convert -f raw -O qcow2 -c "$WORK/root.raw" "$IMAGES/$IMAGE.part"
#
# Prove the image boots from the root this build made.
#
# `fstab`, the domain's `root=` and the manifest are all written from `$ROOT_UUID`, read out of the
# loop device *we attached*. A loop device is a kernel slot and the kernel reuses the number: on a
# machine with stale ones (a build interrupted, `losetup -d` refused while systemd-udevd holds the
# idle module open, an old lab test's raw file still attached) the slot we get can answer `blkid`
# with *its own* uuid — which is what happened here, three builds in a row. Every step of the build
# reported "ok", the manifest recorded a root that had never existed, and the guest died in initrd:
#
#     Timed out waiting for device /dev/disk/by-uuid/6a175b09-...
#     You are in emergency mode
#
# `blkid` cannot read a qcow2's contents and neither can the loop driver, so the check asks qemu:
# convert the qcow2 back to raw and read *that*. It is 25 seconds against an image that takes 25
# minutes to build and costs a real reboot to diagnose, and it is the only proof here that the
# bytes on disk are the filesystem we wrote.
RAW_PROOF="$WORK/image-proof.raw"
if ! qemu-img convert -f qcow2 -O raw "$IMAGES/$IMAGE.part" "$RAW_PROOF" >/dev/null 2>&1; then
  echo "FATAL: could not convert $IMAGE.part back to raw to prove it" >&2
  exit 1
fi
IMAGE_UUID="$(blkid -s UUID -o value "$RAW_PROOF" 2>/dev/null || true)"
rm -f "$RAW_PROOF"
if [[ -z $IMAGE_UUID ]]; then
  echo "FATAL: the image contains no filesystem the host can read" >&2
  exit 1
fi
if [[ $IMAGE_UUID != "$ROOT_UUID" ]]; then
  echo "FATAL: the image's filesystem is $IMAGE_UUID, this build's root is $ROOT_UUID" >&2
  echo "       fstab, root= and the manifest would all point at a root that is not in this image" >&2
  losetup -a | sed 's/^/       stale loop: /' >&2
  exit 1
fi
echo "    image root proven: $IMAGE_UUID"
mv "$IMAGES/$IMAGE.part" "$IMAGES/$IMAGE"
# libvirt drops privileges to its own uid before opening the disk, so a root-owned 0600
# image means "Cannot access storage file (as uid:952)". Group-accessible, never
# world-readable: the image contains the machine token in /etc/armarium/guest.env.
# The group is whatever qemu.conf says runs the domain — on Arch that is libvirt-qemu,
# NOT qemu (which is a different uid, and chowning to the wrong one is the kind of failure
# that only appears at `virsh start`).
LIBVIRT_GROUP="$(awk -F'"' '/^group[[:space:]]*=/ {print $2}' /etc/libvirt/qemu.conf 2>/dev/null || true)"
getent group "${LIBVIRT_GROUP:-none}" >/dev/null || LIBVIRT_GROUP=libvirt-qemu
if getent group "$LIBVIRT_GROUP" >/dev/null; then
  chgrp "$LIBVIRT_GROUP" "$IMAGES" 2>/dev/null || true
  # 0751, not 0750: the image holds the machine token so it stays group-only, but
  # manifest.json must stay readable by the operator — local-loop.sh compares the checkout
  # against it to answer "is this VM behind the code?", and a directory that is not even
  # traversable makes that check fail as a permission error instead of an answer.
  chmod 0751 "$IMAGES"
else
  echo "    warning: no libvirt group found; virsh start will fail with a permission error" >&2
fi
cp "$WORK/vmlinuz" "$IMAGES/${IMAGE%.qcow2}.vmlinuz"
cp "$WORK/initramfs.img" "$IMAGES/${IMAGE%.qcow2}.initramfs.img"
# Read from the copy taken in step 3 — never from the already unmounted disk, and never from this
# machine. There is deliberately no fallback here: see the comment on the copy-out.
cp "$WORK/facts/pkglist.txt" "$WORK/pkglist.txt"
[[ -s "$WORK/pkglist.txt" ]] || { echo "FATAL: no package list to write into the manifest" >&2; exit 1; }
# The manifest records the digest of every file copied into the image verbatim, which is the
# only way to answer "is this VM running the code I just changed?" without mounting the disk
# and diffing by hand — a question I asked today and could not answer, so the image turned out
# to be sixteen files behind the checkout it was supposedly built from. Templated files
# (network, resolver, guest.env) are excluded: they are generated per host, so their hash
# means nothing.
SHIPPED_PAIRS=()
for f in "${GUEST_MODULES[@]}"; do SHIPPED_PAIRS+=("/opt/armarium/$f	$f"); done
for f in "$REPO"/agent-config/README.md "$REPO"/agent-config/roles.json \
  "$REPO"/agent-config/models.json.in "$REPO"/agent-config/roles/*.md; do
  SHIPPED_PAIRS+=("/opt/armarium/agent-config/${f#"$REPO"/agent-config/}	${f#"$REPO"/}")
done
SHIPPED_PAIRS+=(
  "/usr/local/bin/armarium-proxy.py	deploy/guest/guest/armarium-proxy.py"
  "/usr/local/sbin/armarium-nftables.sh	deploy/guest/guest/armarium-nftables.sh"
  "/usr/local/sbin/armarium-bootreport.sh	deploy/guest/guest/armarium-bootreport.sh"
  "/usr/local/bin/armarium-agent-smoke.sh	deploy/guest/guest/armarium-agent-smoke.sh"
)
# Units and path triggers: the manifest is how "is this VM behind the checkout?" gets answered,
# and globbing only *.service left armarium-nft.path out of it — the file whose behaviour was
# wrong for a whole boot.
for u in "$GUEST_SRC"/systemd/*.service "$GUEST_SRC"/systemd/*.path; do
  SHIPPED_PAIRS+=("/etc/systemd/system/$(basename "$u")	deploy/guest/guest/systemd/$(basename "$u")")
done
printf '%s\n' "${SHIPPED_PAIRS[@]}" >"$WORK/shipped.tsv"

python3 - "$IMAGES/manifest.json" "$IMAGE" "$VERSION" "$ROOT_UUID" "$WORK/pkglist.txt" "$WORK/shipped.tsv" "$REPO" \
  "$RAM_MB" "$VCPUS" "$DISK_GB" "$NODE_BUILT" "$PI_BUILT" "$PI_PKG" "$PI_VERSION" "$ARMARIUM_VM_IP" "$GUEST_GW" <<'PY'
import datetime, hashlib, json, pathlib, sys
# argv[0] is "-": sixteen values, so the slice runs to 17. Truncating the slice is an
# "not enough values to unpack" that only appears once the next argument exists.
out, image, version, uuid, pkglist, shipped, repo, ram, vcpus, disk, node, pi, pi_pkg, pi_ver, guest_ip, guest_gw = sys.argv[1:17]
files = {}
for line in pathlib.Path(shipped).read_text().splitlines():
    guest, _, source = line.partition("\t")
    if not source:
        continue
    blob = pathlib.Path(repo, source).read_bytes()
    files[guest] = {"source": source, "sha256": hashlib.sha256(blob).hexdigest()}
pathlib.Path(out).write_text(json.dumps({
    "active": image,
    "image_version": version,
    "built_utc": datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "root_uuid": uuid,
    "boot_files": [image[:-6] + ".vmlinuz", image[:-6] + ".initramfs.img"],
    "packages": [l.strip() for l in pathlib.Path(pkglist).read_text().splitlines() if l.strip()],
    # Which profile was built matters as much as what was installed: pins say one thing and the
    # laptop that passed an override built another, and the run that failed was the small one.
    "sizes": {"ram_mb": int(ram), "vcpus": int(vcpus), "disk_gb": int(disk)},
    # The address is *baked*, not learned: 10-armarium.network.in is rendered from ARMARIUM_VM_IP and
    # written into the image, so changing it in .env without a rebuild gives a guest that owns no address
    # the app asks it for - a domain that reports `running` with nobody home, and every dispatch timing
    # out. Recording it here is what lets the doctor put the two facts next to each other.
    "guest": {"addr": guest_ip, "gateway": guest_gw},
    "agent_runtime": {"node": node, "pi": pi, "package": pi_pkg, "pinned": pi_ver},
    "shipped": files,
    "note": "what was actually installed, and the digest of every file copied in verbatim. "
            "The pin is the starting point; this is the result.",
}, indent=1) + "\n")
PY
chmod 0644 "$IMAGES/manifest.json"
chmod 0755 "$IMAGES"  # readable by the operator running local-loop.sh
if getent group "$LIBVIRT_GROUP" >/dev/null; then
  # The disk and the boot files, for the hypervisor. NOT manifest.json: it records digests and
  # installed package names, has no secret in it, and is the file the operator has to read.
  DISKISH=("$IMAGES/$IMAGE" "$IMAGES/${IMAGE%.qcow2}.vmlinuz" "$IMAGES/${IMAGE%.qcow2}.initramfs.img")
  chgrp "$LIBVIRT_GROUP" "${DISKISH[@]}" 2>/dev/null || true
  chmod 0640 "${DISKISH[@]}"
fi
chmod 0644 "$IMAGES/manifest.json"
echo "    $IMAGE: $(du -h "$IMAGES/$IMAGE" | cut -f1), boot files beside it"

echo "==> [7/7] domain XML"
sed -e "s|@IMAGE@|$IMAGES/$IMAGE|g" -e "s|@VMLINUZ@|$IMAGES/${IMAGE%.qcow2}.vmlinuz|g" \
    -e "s|@INITRAMFS@|$IMAGES/${IMAGE%.qcow2}.initramfs.img|g" \
    -e "s|@ROOT_UUID@|$ROOT_UUID|g" -e "s|@NETWORK@|${ARMARIUM_VM_NETWORK:-default}|g" \
    -e "s|@VM_MAC@|${ARMARIUM_VM_MAC:-52:54:00:41:52:4d}|g" \
    -e "s|@RAM_MB@|$RAM_MB|g" -e "s|@VCPUS@|$VCPUS|g" \
    "$HERE/domain.xml.in" >"$HERE/domain.xml"
echo "    deploy/guest/domain.xml: ${RAM_MB} MB / ${VCPUS} vCPU / ${DISK_GB} G (pins: "\
    "$(json "['ram_mb']")/$(json "['vcpus']")/$(json "['disk_gb']"); the built profile is in the manifest)"
# --- prune what this build replaces -----------------------------------------------------------------
# Every published image is a plaintext copy of two secrets — the machine token in
# /etc/armarium/guest.env and the model key in the agent's environment file — sitting on the build host
# at about a gigabyte a pop, and this directory is the proof: seven builds, seven copies of both, seven
# gigabytes on the volume libvirt boots from. Nothing about an old image is worth that. The manifest
# records what was in it, and the image itself is rebuildable from pins.json plus this file, which is
# the only reason deleting it is a comfort and not a loss.
#
# Keep the newest $ARMARIUM_GUEST_KEEP (2 by default) *plus* anything a domain still names: the freshly
# written deploy/guest/domain.xml, and the *registered* definition — which after a rebuild is stale
# (rule 26) but is still what `virsh start` reads if the operator has not undefine/defined yet. Deleting
# the disk a domain points at produces "Cannot access storage file" on the next boot, and that is not a
# price worth paying for space.
KEEP="${ARMARIUM_GUEST_KEEP:-2}"
case "$KEEP" in
  ''|*[!0-9]*) echo "  ARMARIUM_GUEST_KEEP=$KEEP is not a number; keeping 2 image(s)" >&2; KEEP=2 ;;
esac
REGISTERED_XML="$(virsh dumpxml armarium-guest 2>/dev/null || true)"
python3 - "$IMAGES" "$HERE/domain.xml" "$KEEP" "$REGISTERED_XML" <<'PYPRUNE'
import pathlib, re, sys

images = pathlib.Path(sys.argv[1])
domain, keep, registered = pathlib.Path(sys.argv[2]), int(sys.argv[3]), sys.argv[4]
published = sorted(images.glob("armarium-guest-*.qcow2"), key=lambda p: p.stat().st_mtime, reverse=True)
must_keep = {published[0].stem} if published else set()
sources = []
if domain.is_file():
    sources += re.findall(r"""source file=['"]([^'"]+)['"]""", domain.read_text(encoding="utf-8"))
sources += re.findall(r"""source file=['"]([^'"]+)['"]""", registered)
for path in sources:
    must_keep.add(pathlib.Path(path).stem)

kept, pruned = [], []
for index, disk in enumerate(published):
    if index < keep or disk.stem in must_keep:
        kept.append(disk.name)
        continue
    for sibling in sorted(images.glob(disk.stem + ".*")):
        sibling.unlink(missing_ok=True)
    pruned.append(disk.name)
print("    images kept: " + (", ".join(kept) or "none"))
if pruned:
    print("    images pruned: " + ", ".join(pruned) + " (each one held the machine token and the model key)")
PYPRUNE
chmod 0644 "$IMAGES/manifest.json"

echo "done: $IMAGE"
