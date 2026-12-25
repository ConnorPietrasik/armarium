#!/usr/bin/env bash
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
PINS="$HERE/pins.json"
GUEST_SRC="$HERE/guest"
IMAGES="$HERE/images"
ENV_FILE="${ARMARIUM_ENV_FILE:-$REPO/.env}"
[[ -r $ENV_FILE ]] || { echo "no env file at $ENV_FILE (copy .env.example and fill it)" >&2; exit 1; }
for tool in qemu-img rsync curl losetup mkfs.ext4 blkid chroot tar zstd; do
  command -v "$tool" >/dev/null || { echo "missing tool: $tool" >&2; exit 1; }
done

DEV=0
REPLACE=0
for arg in "$@"; do
  case "$arg" in
    --dev) DEV=1 ;;
    --replace) REPLACE=1 ;;
    *) echo "usage: build.sh [--dev] [--replace] — --dev sizes the guest to this host instead of pins.json;" >&2
       echo "       --replace destroys a live guest once the replacement image is proven, so a same-day" >&2
       echo "       rebuild over the file it is running from can finish without a shut-off first" >&2; exit 2 ;;
  esac
done

json() { python3 -c "import json,sys; d=json.load(open('$PINS')); print(d$1)"; }
BASE_URL="$(json "['arch_bootstrap']['url']")"
BASE_SHA="$(json "['arch_bootstrap']['sha256']")"
VERSION="$(json "['image_version']")"
PACKAGES="$(python3 -c "import json; print(' '.join(json.load(open('$PINS'))['packages']))")"
DISK_GB="$(json "['disk_gb']")"
RAM_MB="$(json "['ram_mb']")"
VCPUS="$(json "['vcpus']")"
PI_PKG="$(json "['pi']['package']")"
PI_VERSION="$(json "['pi']['version']")"

MEM_KB="$(awk '/MemAvailable/ {print $2}' /proc/meminfo)"
if [[ ${DEV:-0} == 1 ]]; then
  # pins.json describes the server this ships to. A dev box runs the guest beside everything else it
  # does, so take the most memory that fits with 2 GB spare and leave the host two cores.
  RAM_MB=$(((MEM_KB / 1024 - 2048) / 1024 * 1024))
  ((RAM_MB < 2048)) && RAM_MB=2048
  VCPUS=$(($(nproc) - 2))
  ((VCPUS < 2)) && VCPUS=2
  echo "==> sizing: --dev, ${RAM_MB} MB / ${VCPUS} vCPU on this host (pins ask for more; the guest"
  echo "    will not be the profile the server gets, and the manifest records which this was)"
fi
if [[ ${DEV:-0} != 1 ]] && ((RAM_MB * 1024 > MEM_KB - 2097152)); then
  echo "note: pins want ${RAM_MB} MB for the guest and this host has only $((MEM_KB / 1024)) MB" >&2
  echo "      available — the guest will not fit on this host at run time" >&2
fi

eval "$(python3 "$HERE/parse_env.py" "$ENV_FILE")"
: "${ARMARIUM_VM_IP:?ARMARIUM_VM_IP (the guest address) missing in $ENV_FILE}"
: "${ARMARIUM_OPS_SUBNET:?ARMARIUM_OPS_SUBNET missing in $ENV_FILE}"
: "${ARMARIUM_GUEST_PORT:?ARMARIUM_GUEST_PORT missing in $ENV_FILE}"
: "${ARMARIUM_SUBMIT_PORT:?ARMARIUM_SUBMIT_PORT missing in $ENV_FILE}"
: "${ARMARIUM_GUEST_PROXY:?ARMARIUM_GUEST_PROXY (http://127.0.0.1:PORT — the listen port baked into the image) missing in $ENV_FILE}"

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

[[ $EUID -eq 0 ]] || { echo "run as root (loop devices + chroot): sudo ./build.sh" >&2; exit 1; }
GUEST_NET="${ARMARIUM_OPS_SUBNET}"
if [ -n "${ARMARIUM_EDGE_GATEWAY:-}" ]; then
  # The operator named the gateway: take it, but only one that is an address inside the segment.
  GUEST_GW="$ARMARIUM_EDGE_GATEWAY"
  python3 -c 'import ipaddress, sys
try:
    sys.exit(0 if ipaddress.IPv4Address(sys.argv[1]) in ipaddress.ip_network(sys.argv[2], strict=False) else 1)
except ValueError:
    sys.exit(1)' "$GUEST_GW" "$GUEST_NET" || {
    echo "FATAL: ARMARIUM_EDGE_GATEWAY=$GUEST_GW is not an address inside ARMARIUM_OPS_SUBNET=$GUEST_NET" >&2
    exit 1; }
else
  # The same file the guest's firewall falls back to, so the two cannot render two different gateways.
  GUEST_GW="$(python3 "$HERE/gateway.py" "$GUEST_NET")" || {
    echo "FATAL: cannot render ARMARIUM_EDGE_GATEWAY from ARMARIUM_OPS_SUBNET=$GUEST_NET" >&2
    echo "       (guest.env carries no gateway, so the guest's DNS rule would resolve to nothing)" >&2
    exit 1; }
fi
GUEST_DNS="${ARMARIUM_GUEST_DNS:-$GUEST_GW}"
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
pacman -Syu --noconfirm --needed "${PKGS[@]}" >/tmp/pacman.log 2>&1 || { tail -30 /tmp/pacman.log; exit 1; }
pacman -Qq >/tmp/pkglist.txt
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
GUEST_MODULES=(
  app/__init__.py app/env.py app/fetch.py app/guest_evidence.py app/pacing.py
  app/completion.py app/scrape_contract.py
  app/translate_contract.py app/agent_config.py
  app/library/__init__.py app/library/entries.py app/library/index.py app/library/layout.py
  app/text/__init__.py app/text/encoding.py app/text/normalize.py
  app/text/html_extract.py app/text/split.py app/text/numerals.py
  app/guest/__init__.py app/guest/agent.py app/guest/browser.py app/guest/cdp.py
  adapters/__init__.py adapters/base.py adapters/registry.py
)
mkdir -p "$WORK/disk/opt/armarium"
for f in "${GUEST_MODULES[@]}"; do
  [[ -f $REPO/$f ]] || { echo "FATAL: $f is in the guest module list but not in the repo" >&2; exit 1; }
  install -D -m 0644 "$REPO/$f" "$WORK/disk/opt/armarium/$f"
done
rsync -a --chown=0:0 "$REPO/deploy/" "$WORK/disk/opt/armarium/deploy/" --exclude='__pycache__' --exclude='images/'
[[ -f $REPO/agent-config/roles.json ]] || { echo "FATAL: agent-config/roles.json is missing" >&2; exit 1; }
rsync -a --chown=0:0 "$REPO/agent-config/" "$WORK/disk/opt/armarium/agent-config/" --exclude='__pycache__'
chmod -R a-w "$WORK/disk/opt/armarium/agent-config"
rsync -a --chown=0:0 "$GUEST_SRC/armarium-proxy.py" "$WORK/disk/usr/local/bin/armarium-proxy.py"
rsync -a --chown=0:0 "$GUEST_SRC/armarium-nftables.sh" "$WORK/disk/usr/local/sbin/armarium-nftables.sh"
rsync -a --chown=0:0 "$GUEST_SRC/armarium-bootreport.sh" "$WORK/disk/usr/local/sbin/armarium-bootreport.sh"
rsync -a --chown=0:0 "$GUEST_SRC/armarium-agent-smoke.sh" "$WORK/disk/usr/local/bin/armarium-agent-smoke.sh"
chmod 0755 "$WORK/disk/usr/local/bin/armarium-proxy.py" \
  "$WORK/disk/usr/local/bin/armarium-agent-smoke.sh" \
  "$WORK/disk/usr/local/sbin/armarium-nftables.sh" "$WORK/disk/usr/local/sbin/armarium-bootreport.sh"
rsync -a --chown=0:0 "$GUEST_SRC/systemd/" "$WORK/disk/etc/systemd/system/"
[[ -f $GUEST_SRC/blocklist.json ]] || { echo "FATAL: deploy/guest/guest/blocklist.json is missing" >&2; exit 1; }
install -D -m 0644 "$GUEST_SRC/blocklist.json" "$WORK/disk/opt/armarium/blocklist.json"
chmod -R a-w "$WORK/disk/opt/armarium/blocklist.json"
# the proxy listens where guest.env says it does, and only build.sh knows that port
sed -i "s/@PROXYPORT@/${ARMARIUM_GUEST_PROXY##*:}/" "$WORK/disk/etc/systemd/system/armarium-proxy.service"
sed -i "s|@BLOCKLIST@|${ARMARIUM_BLOCKLIST:-/opt/armarium/blocklist.json}|" "$WORK/disk/etc/systemd/system/armarium-proxy.service"

AGENT_MEM_MB=$(( RAM_MB > 2048 ? RAM_MB - 1024 : 1024 ))
install -d -m 0755 "$WORK/disk/etc/systemd/system/armarium-agent.service.d"
{
  echo "# generated by deploy/guest/build.sh — this box was built with ${RAM_MB} MB for ${VCPUS} vCPU(s)"
  echo "# the ceiling scales with the guest's RAM: change pins.json and rebuild, or the shipped"
  echo "# default in deploy/guest/guest/systemd/armarium-agent.service, which this file overrides."
  echo "[Service]"
  echo "MemoryMax=${AGENT_MEM_MB}M"
} > "$WORK/disk/etc/systemd/system/armarium-agent.service.d/30-memory.conf"
chmod 0644 "$WORK/disk/etc/systemd/system/armarium-agent.service.d/30-memory.conf"
echo "    agent memory ceiling: ${AGENT_MEM_MB}M of ${RAM_MB}M (drop-in; the unit's own default is overridden)"

cat > "$WORK/chroot-system.sh" <<'CHROOT'
set -euo pipefail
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
systemctl enable sshd armarium-nft armarium-nft.path armarium-proxy armarium-agent \
  armarium-bootreport systemd-networkd systemd-resolved
CHROOT
cp "$WORK/chroot-system.sh" "$WORK/disk/chroot-system.sh"
chroot "$WORK/disk" /usr/bin/bash /chroot-system.sh </dev/null
rm -f "$WORK/disk/chroot-system.sh" "$WORK/disk/chroot-packages.sh"

umask 077
cat >"$WORK/disk/etc/armarium/guest.env" <<ENV
ARMARIUM_VM_IP=$ARMARIUM_VM_IP
ARMARIUM_EDGE_SUBNET=${ARMARIUM_EDGE_SUBNET:-$ARMARIUM_OPS_SUBNET}
ARMARIUM_OPS_SUBNET=$ARMARIUM_OPS_SUBNET
ARMARIUM_EDGE_GATEWAY=$GUEST_GW
ARMARIUM_GUEST_PORT=$ARMARIUM_GUEST_PORT
ARMARIUM_GUEST_BIND=0.0.0.0
ARMARIUM_EGRESS_PORTS="${ARMARIUM_EGRESS_PORTS:-80 443}"
ARMARIUM_GUEST_PROXY=http://127.0.0.1:${ARMARIUM_GUEST_PROXY##*:}
ARMARIUM_GUEST_STATE=/var/lib/armarium
ARMARIUM_GUEST_FIREWALL_STATE=${ARMARIUM_GUEST_FIREWALL_STATE:-/run/armarium}
ARMARIUM_SUBMIT_URL=http://$SUBMIT_HOST:$ARMARIUM_SUBMIT_PORT
ARMARIUM_SUBMIT_HOST=$SUBMIT_HOST
ARMARIUM_SUBMIT_PORT=$ARMARIUM_SUBMIT_PORT
ARMARIUM_SUBMIT_TOKEN=${ARMARIUM_SUBMIT_TOKEN:-}
ARMARIUM_LLM_API_KEY=${ARMARIUM_LLM_API_KEY:-}
ARMARIUM_BLOCKLIST=${ARMARIUM_BLOCKLIST:-/opt/armarium/blocklist.json}
ARMARIUM_ROUTER_EXCEPTION=/var/lib/armarium/router-exception.json
ENV
umask 022
chmod 0640 "$WORK/disk/etc/armarium/guest.env"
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
own="$(chroot "$WORK/disk" /usr/bin/stat -c '%U:%G' /etc/armarium/guest.env </dev/null)"
if [ "$own" != "root:armarium" ]; then
  echo "FATAL: guest.env is owned $own, not root:armarium" >&2
  exit 1
fi

sed -e "s/@GUEST_ADDR@/$ARMARIUM_VM_IP\/$((${GUEST_NET##*/}))/g" \
    -e "s/@GUEST_GW@/$GUEST_GW/g" -e "s/@GUEST_DNS@/$GUEST_DNS/g" \
    "$GUEST_SRC/10-armarium.network.in" >"$WORK/disk/etc/systemd/network/10-armarium.network"
chmod 0644 "$WORK/disk/etc/systemd/network/10-armarium.network"
mkdir -p "$WORK/disk/etc/systemd/resolved.conf.d"
chmod 0755 "$WORK/disk/etc/systemd/resolved.conf.d"
sed -e "s/@GUEST_DNS@/$GUEST_DNS/g" "$GUEST_SRC/51-armarium-resolved.conf.d.in" \
    >"$WORK/disk/etc/systemd/resolved.conf.d/51-armarium.conf"
chmod 0644 "$WORK/disk/etc/systemd/resolved.conf.d/51-armarium.conf"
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
GUEST_UID="$(chroot "$WORK/disk" id -u armarium)"
PROXY_GID="$(chroot "$WORK/disk" id -g armarium-proxy)"
cat >"$WORK/disk/etc/fstab" <<FSTAB
# / etc/fstab -- root by UUID: the disk is the only filesystem the guest owns
UUID=$ROOT_UUID  /  ext4  defaults  0 1
tmpfs  /var/lib/armarium  tmpfs  defaults,mode=0750,uid=$GUEST_UID,gid=$PROXY_GID  0  0
FSTAB

if ! chroot "$WORK/disk" /usr/bin/env PYTHONPATH=/opt/armarium ARMARIUM_SUBMIT_TOKEN=buildcheck \
     /usr/bin/python -c 'import app.guest.agent as a; print("    guest imports ok:", a.AGENT_VERSION, "adapters:", ",".join(sorted(a.REGISTRY)))' </dev/null; then
  echo "FATAL: the guest cannot import its own agent — the module list in build.sh is incomplete" >&2
  exit 1
fi

# What shipped, digested next to the copy: the file in the image and the checkout file it came from.
# Taken here rather than at the manifest because $WORK/disk is unmounted in step 6, and a digest of the
# checkout taken at manifest time describes a file the image may never have seen.
#
# The manifest's whole point is that it describes the image and not the checkout, so a pair whose two
# digests differ has to be one the build rewrites — and the build knows which those are. SUBSTITUTED is
# that list; anything else that differs is a checkout that moved under the build, which is the failure
# this recording exists to catch, and it stops the build instead of being written down as intended.
SUBSTITUTED=$'deploy/guest/guest/systemd/armarium-proxy.service'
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
  "/opt/armarium/blocklist.json	deploy/guest/guest/blocklist.json"
)
for u in "$GUEST_SRC"/systemd/*.service "$GUEST_SRC"/systemd/*.path; do
  SHIPPED_PAIRS+=("/etc/systemd/system/$(basename "$u")	deploy/guest/guest/systemd/$(basename "$u")")
done
while IFS=$'\t' read -r there source; do
  [[ -n $source ]] || continue
  [[ -f $REPO/$source ]] || { echo "FATAL: $source is listed as shipped and is not in the repo" >&2; exit 1; }
  [[ -f $WORK/disk$there ]] || { echo "FATAL: $source is listed as shipped but never reached $there in the image" >&2; exit 1; }
  image_sha="$(sha256sum "$WORK/disk$there" | cut -d' ' -f1)"
  source_sha="$(sha256sum "$REPO/$source" | cut -d' ' -f1)"
  case $'\n'"$SUBSTITUTED"$'\n' in *$'\n'"$source"$'\n'*) rewritten=substituted ;; *) rewritten=verbatim ;; esac
  if [[ $rewritten == verbatim && $image_sha != $source_sha ]]; then
    echo "FATAL: $source is not rewritten by the build, yet the image holds a different copy at $there" >&2
    echo "       either the build grew a substitution and SUBSTITUTED does not name it, or the checkout" >&2
    echo "       moved while this build was running. A manifest may not describe an image it did not ship." >&2
    exit 1
  fi
  printf '%s\t%s\t%s\t%s\t%s\n' "$there" "$source" "$image_sha" "$source_sha" "$rewritten"
done < <(printf '%s\n' "${SHIPPED_PAIRS[@]}") >"$WORK/shipped.tsv"

echo "==> [5/7] boot files"
[[ -f $WORK/disk/boot/vmlinuz-linux ]] || { echo "FATAL: no vmlinuz-linux in the image (linux package missing?)" >&2; exit 1; }
cp "$WORK/disk/boot/vmlinuz-linux" "$WORK/vmlinuz"
cp "$WORK/disk/boot/initramfs-linux.img" "$WORK/initramfs.img"

echo "==> [6/7] quiesce, convert, manifest"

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
rm -f "$WORK/disk"/var/lib/pacman/gpg/S.gpg-agent* "$WORK/disk"/etc/pacman.d/gnupg/S.gpg-agent* 2>/dev/null
sync
for m in "$WORK/disk/dev/pts" "$WORK/disk/proc" "$WORK/disk/sys" "$WORK/disk/run" "$WORK/disk/dev"; do
  if mountpoint -q "$m"; then
    umount "$m" 2>/dev/null || umount -l "$m" 2>/dev/null || true
  fi
done
umount -R "$WORK/disk" 2>/dev/null || umount "$WORK/disk" 2>/dev/null \
  || { echo "FATAL: $WORK/disk is busy — refusing to image a dirty filesystem" >&2; findmnt -R "$WORK/disk" >&2; exit 1; }
LOOP_DEV="$LOOP"; LOOP=""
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
if losetup_attached "$WORK/root.raw"; then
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
# A same-day rebuild writes over the file a live guest may be running from. Without --replace
# that is a refusal; with it, the guest is destroyed only once the new image is proven below,
# so a failed build never takes a working guest down for nothing.
LIVE_GUEST=0
if [[ -f $IMAGES/$IMAGE ]] && virsh dominfo armarium-guest >/dev/null 2>&1 \
   && [[ "$(virsh domstate armarium-guest 2>/dev/null)" != "shut off" ]]; then
  LIVE_GUEST=1
fi
if [[ $LIVE_GUEST == 1 && $REPLACE != 1 ]]; then
  echo "FATAL: $IMAGE already exists and armarium-guest is not shut off — the convert would replace the disk under a live VM" >&2
  echo "       (rebuild with --replace, or shut the guest off first)" >&2
  exit 1
fi
qemu-img convert -f raw -O qcow2 -c "$WORK/root.raw" "$IMAGES/$IMAGE.part"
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
if [[ $LIVE_GUEST == 1 ]]; then
  # Only --replace reaches here with a live guest: the new image is proven, so take the old
  # guest down now rather than let the mv below replace the disk under it.
  if [[ "$(virsh domstate armarium-guest 2>/dev/null)" == "pmsuspended" ]]; then virsh dompmwakeup armarium-guest || true; fi
  if ! virsh destroy armarium-guest; then
    now="$(virsh domstate armarium-guest 2>/dev/null || echo unknown)"
    case "$now" in
      "shut off"|"crashed") echo "    destroy reported failure, but armarium-guest is $now: swapping the image in anyway" ;;
      *) echo "FATAL: destroy failed and armarium-guest is still $now — leaving the old image in place" >&2; rm -f "$IMAGES/$IMAGE.part"; exit 1 ;;
    esac
  fi
fi
mv "$IMAGES/$IMAGE.part" "$IMAGES/$IMAGE"
LIBVIRT_GROUP="$(awk -F'"' '/^group[[:space:]]*=/ {print $2}' /etc/libvirt/qemu.conf 2>/dev/null || true)"
getent group "${LIBVIRT_GROUP:-none}" >/dev/null || LIBVIRT_GROUP=libvirt-qemu
if getent group "$LIBVIRT_GROUP" >/dev/null; then
  chgrp "$LIBVIRT_GROUP" "$IMAGES" 2>/dev/null || true
  chmod 0751 "$IMAGES"
else
  echo "    warning: no libvirt group found; virsh start will fail with a permission error" >&2
fi
cp "$WORK/vmlinuz" "$IMAGES/${IMAGE%.qcow2}.vmlinuz"
cp "$WORK/initramfs.img" "$IMAGES/${IMAGE%.qcow2}.initramfs.img"
cp "$WORK/facts/pkglist.txt" "$WORK/pkglist.txt"
[[ -s "$WORK/pkglist.txt" ]] || { echo "FATAL: no package list to write into the manifest" >&2; exit 1; }
python3 - "$IMAGES/manifest.json" "$IMAGE" "$VERSION" "$ROOT_UUID" "$WORK/pkglist.txt" "$WORK/shipped.tsv" \
  "$RAM_MB" "$VCPUS" "$DISK_GB" "$NODE_BUILT" "$PI_BUILT" "$PI_PKG" "$PI_VERSION" "$ARMARIUM_VM_IP" "$GUEST_GW" "${DEV:-0}" <<'PY'
import datetime, json, pathlib, sys
out, image, version, uuid, pkglist, shipped, ram, vcpus, disk, node, pi, pi_pkg, pi_ver, guest_ip, guest_gw, dev = sys.argv[1:17]
files = {}
for line in pathlib.Path(shipped).read_text().splitlines():
    guest, source, image_sha, source_sha, rewritten = line.split("\t")
    files[guest] = {
        "source": source,
        "sha256": source_sha,
        "shipped_sha256": image_sha,
        "substituted": rewritten == "substituted",
    }
pathlib.Path(out).write_text(json.dumps({
    "active": image,
    "image_version": version,
    "built_utc": datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "root_uuid": uuid,
    "boot_files": [image[:-6] + ".vmlinuz", image[:-6] + ".initramfs.img"],
    "packages": [l.strip() for l in pathlib.Path(pkglist).read_text().splitlines() if l.strip()],
    "sizes": {"ram_mb": int(ram), "vcpus": int(vcpus), "disk_gb": int(disk), "dev_sizing": bool(int(dev))},
    "guest": {"addr": guest_ip, "gateway": guest_gw},
    "agent_runtime": {"node": node, "pi": pi, "package": pi_pkg, "pinned": pi_ver},
    "shipped": files,
    "note": "what the build installed of the files it names: the digest of the checkout's copy and the"
            " digest of the copy in the image, and which of them the build rewrites on the way in."
            " Everything else in the image — the whole deploy/ tree, guest.env, the generated units —"
            " is not named here.",
}, indent=1) + "\n")
PY
chmod 0644 "$IMAGES/manifest.json"
chmod 0755 "$IMAGES"  # readable by the operator running local-loop.sh
if getent group "$LIBVIRT_GROUP" >/dev/null; then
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
