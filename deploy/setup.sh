#!/usr/bin/env bash
# Armarium server setup — the one-time prep, idempotent, and honest about what it cannot prove.
#
# What it does: packages, the two state directories the app owns, the checkout's venv and .env (with
# secrets generated only if absent), the host firewall rules the scraper VM needs, the guest image build
# and domain definition, and the boot unit. Every step checks the world before changing it, so re-running
# this is how you *verify* a server, not how you break one.
#
# What it does NOT do: it will not create the edge route, will not touch Traefik or Authelia, and will
# not put a token in a file in this repo. Until the Portcullis merge in deploy/portcullis/ exists, the app
# binds loopback only and that is the intended first state — see RUNBOOK step 6 and fragments.md.
#
#   sudo deploy/setup.sh --dry-run     print every step, change nothing (runnable as a non-root user)
#   sudo deploy/setup.sh               do it
#   sudo deploy/setup.sh --no-image    skip the guest image build (it is long and needs root + network)
set -euo pipefail
# Unlike the survey, setup cannot be a lone file: it builds the guest image, creates the venv, installs the
# unit and defines the domain, and all of that reads files out of the checkout. So the directory above this
# script is found by looking for the repo's own shape rather than by trusting `dirname`/`..`, which succeeds
# on any path and once made this script go looking for `//.env`.
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="${ARMARIUM_REPO:-}"
[ -n "$REPO" ] || for c in "$SELF/.." /opt/armarium-repo "$PWD"; do
  [ -f "$c/Makefile" ] && [ -f "$c/pyproject.toml" ] && [ -d "$c/deploy/guest" ] && { REPO="$(cd "$c" && pwd)"; break; }
done
APP_REPO="/opt/armarium-repo"
DRY=0; IMAGE=1; ENV_ARG=""
while [ $# -gt 0 ]; do case "$1" in
  --dry-run) DRY=1; shift;;
  --no-image) IMAGE=0; shift;;
  --repo) REPO="${2:?}"; shift 2;;   # not resolved with cd: a bad path must reach the check below
  --env) ENV_ARG="${2:?}"; shift 2;;
  *) echo "unknown argument: $1 (try --dry-run, --no-image, --repo PATH, --env PATH)" >&2; exit 2;;
esac; done
if [ ! -f "$REPO/Makefile" ]; then
  echo "setup needs the checkout: it builds the guest image, the venv and the systemd unit from files in it." >&2
  echo "This script was run from $SELF; no checkout found above it, at $APP_REPO, or in $PWD" >&2
  echo "(a checkout is recognised by Makefile + pyproject.toml + deploy/guest)." >&2
  echo "  git clone <your remote> $APP_REPO && cd $APP_REPO && sudo ./deploy/setup.sh --dry-run" >&2
  echo "Or point it at one: $0 --repo /path/to/Armarium --dry-run" >&2
  echo "(the survey is the file that works alone — that is the one to send over first)" >&2
  exit 2
fi
REPO_DEPLOY="$REPO/deploy"

run() { if [ "$DRY" = "1" ]; then echo "  would: $*"; else echo "  doing: $*"; "$@"; fi; }
need_root() {
  # A --dry-run is meant to be readable by an unprivileged user — that is how you review what a deploy
  # would do to a server before you are standing on it — so the refusal is for real changes only.
  [ "$DRY" = "1" ] && { echo "  (dry run: $1 would need root)"; return 0; }
  [ "$(id -u)" = "0" ] || { echo "$1 needs root" >&2; exit 2; }
}

echo "== Armarium setup"
ENV_FILE="$ENV_ARG"
[ -n "$ENV_FILE" ] || ENV_FILE="$REPO/.env"
if [ ! -f "$ENV_FILE" ] && [ "$DRY" = "1" ] && [ -f "$REPO/.env.example" ]; then
  # A dry run on a fresh clone has no .env yet, and refusing to show the plan is a waste of the one
  # invocation that costs nothing. So the example file is read — labelled, because those paths are the
  # repo's defaults and not this operator's decisions, and the first real run must come from a real .env.
  ENV_FILE="$REPO/.env.example"
  echo "  NOTE: no .env yet, so the paths below come from .env.example. Not your topology — your defaults." >&2
fi
[ -f "$ENV_FILE" ] || { echo "no $REPO/.env: copy .env.example and set the paths (setup does not invent your topology)" >&2; exit 2; }
echo "  settings from $ENV_FILE"
set -a; . "$ENV_FILE"; set +a
missing=0
for name in ARMARIUM_DB ARMARIUM_STORE ARMARIUM_ADAPTER_DIR ARMARIUM_VM_IP ARMARIUM_SUBMIT_PORT; do
  [ -n "${!name:-}" ] || { echo "  $name is unset in .env"; missing=1; }
done
if [ "$missing" != "0" ]; then
  echo ".env is incomplete: setup will not guess a path or an address." >&2
  echo "  add the names above with this box's values — .env.example has the shape, and" >&2
  echo "  ARMARIUM_ADAPTER_DIR is the one a checkout from before it existed is always missing." >&2
  exit 2
fi

# --- packages -------------------------------------------------------------------------
# Host and server are both Arch-family (the server runs CachyOS), so there is one package manager here,
# not a try-everything ladder: an apt branch in a script that only ever runs under pacman is a branch
# nobody tests, and the guest image is Arch too (`deploy/guest/build.sh` bootstraps an Arch root), so the
# stack agrees on one distro family on purpose.
#   dnsmasq — libvirt's default network is what answers the guest's DNS at the host address; without it
#             the box boots, resolves nothing, and every scrape fails somewhere far from here.
#   ufw     — not installed by default on Arch, and RUNBOOK step 3 is written in `ufw` terms.
if ! command -v pacman >/dev/null; then
  echo "no pacman: this script assumes the Arch-family host the RUNBOOK describes." >&2
  echo "Install qemu-desktop, libvirt, dnsmasq, ufw, iproute2, curl, rsync, python by hand," >&2
  echo "then continue at RUNBOOK step 3." >&2
  PKGS=()
else
  INSTALL=(pacman -Syu --noconfirm)
  PKGS=(qemu-desktop libvirt dnsmasq ufw iproute2 curl rsync python)
fi

if [ "${#PKGS[@]}" -gt 0 ]; then
  need_root "package install"
  # shellcheck disable=SC2068
  run sudo "${INSTALL[@]}" ${PKGS[@]}
fi

# --- state the app owns ----------------------------------------------------------------
# The store holds every stored translation forever (immutable objects); the adapter directory holds the
# materialised modules the app loaded at start-up. Both must outlive the checkout and both are on the
# volume they name in .env — an adapter directory on a tmpfs means adapters vanish at reboot while the
# table still says they are active, which is a doctor WARN and not a crash, so nobody notices.
need_root "directory creation"
run install -d -m 0750 "$(dirname "$ARMARIUM_DB")" "$(dirname "$ARMARIUM_STORE")" "$ARMARIUM_ADAPTER_DIR"
for d in "$(dirname "$ARMARIUM_STORE")" "$ARMARIUM_ADAPTER_DIR"; do
  # A store that is really a directory on the root filesystem, or an adapter directory on a tmpfs, both
  # pass every test and both lose the deployment: the store is forever, and adapters must outlive a reboot.
  [ "$(df --output=source "$d" 2>/dev/null | tail -1)" != "$(df --output=source / 2>/dev/null | tail -1)" ] \
    && echo "  $d is on its own volume" \
    || echo "  NOTE $d is on the root volume: the RUNBOOK puts state on the data volume named in .env" >&2
done
if [ "$(cd "$REPO" && pwd)" != "$APP_REPO" ] && [ "$DRY" = "0" ]; then
  echo "  note: this checkout is $(cd "$REPO" && pwd), the panel expects $APP_REPO — install with:"
  echo "        git clone <remote> $APP_REPO   (or move this checkout there) and re-run setup there"
fi

# --- secrets, only if absent -----------------------------------------------------------
# An existing key is never regenerated: rotating the edge key invalidates every injected header and every
# session at once, which arrives as "the app is broken" rather than as a rotation.
if [ "$DRY" = "0" ]; then HAVE_ENV=$(sed -n 's/^ARMARIUM_EDGE_KEY=\(.*\)$/\1/p' "$REPO/.env" | head -1); else HAVE_ENV=""; fi
if [ "$ENV_FILE" = "$REPO/.env.example" ]; then
  echo "  would: create $REPO/.env from .env.example, then generate the secrets into it"
elif [ -z "$HAVE_ENV" ]; then
  KEY="$(od -An -N48 -tx1 /dev/urandom | tr -d ' \n')"
  if [ "$DRY" = "1" ]; then echo "  would: write ARMARIUM_EDGE_KEY (generated) into .env";
  else printf 'ARMARIUM_EDGE_KEY=%s\n' "$KEY" >> "$REPO/.env"; chmod 600 "$REPO/.env";
       echo "  wrote ARMARIUM_EDGE_KEY. It must be copied into the panel's secrets before any route goes in."; fi
else
  echo "  ARMARIUM_EDGE_KEY already set: left alone"
fi

# --- firewall: what the guest needs from the host ---------------------------------------
# Two rules, and the second one is the bug that cost a whole evening: the guest resolves site names
# through the host's resolver, and an ICMP ping is answered while every TCP connect to the host times
# out, so the box looks alive and can reach nothing. `allow`, never `route allow` — this traffic is
# delivered to the host, and a FORWARD rule matches nothing while looking exactly right in
# `ufw status numbered`.
HOST_IF="virbr0"
if command -v virsh >/dev/null; then
  # Arch ships libvirt with no default network defined-and-started, and `virsh net-autostart` is not the
  # install default: a reboot later, virbr0 has no address, the guest gets no lease, and the queue stalls
  # on a box that looks healthy. Idempotent, so this is also the repair.
  need_root "libvirt default network"
  if ! command -v dnsmasq >/dev/null 2>&1; then
    echo "  dnsmasq is missing: libvirt's default network cannot start without it, and the guest has no" >&2
    echo "  resolver at all (systemd-resolved listens on loopback only, which a VM cannot reach)." >&2
  fi
  if ! virsh net-info default 2>/dev/null | grep -qi 'Active:.*yes'; then
    run virsh net-define /etc/libvirt/qemu/networks/default.xml || true
    run virsh net-start default
    run virsh net-autostart default
  else
    echo "  libvirt default network active"
  fi
  run systemctl enable --now libvirtd
  HOST_IP="$(virsh net-dumpxml default 2>/dev/null | sed -n 's:.*<ip address="\([^"]*\)".*:\1:p' | head -1 | cut -d/ -f1 || true)"
  GUEST_NET="$(virsh net-dumpxml default 2>/dev/null | sed -n 's:.*<ip address="\([^"]*\)".*:\1:p' | head -1 || true)"
else HOST_IP=""; GUEST_NET=""; fi
if command -v ufw >/dev/null && [ -n "$HOST_IP" ] && [ -n "$GUEST_NET" ]; then
  need_root "firewall rules"
  for proto in tcp udp; do
    if ! ufw status | grep -q "53/${proto}.*ALLOW IN.*${HOST_IF}"; then
      run ufw allow in on "$HOST_IF" to "$HOST_IP" port 53 proto "$proto" from "$GUEST_NET" \
        comment 'armarium: guest DNS through the host resolver'
    else echo "  DNS/${proto} rule present"; fi
  done
  if ! ufw status | grep -q "${ARMARIUM_SUBMIT_PORT}.*ALLOW IN.*${HOST_IF}"; then
    run ufw allow in on "$HOST_IF" to "$HOST_IP" port "$ARMARIUM_SUBMIT_PORT" proto tcp from "$GUEST_NET" \
      comment 'armarium: scraper VM submits results home'
  else echo "  submit-port rule present"; fi
else
  echo "  no virbr0 to read (libvirt net 'default' not defined?) — apply RUNBOOK step 3 by hand" >&2
fi

# --- the app itself ---------------------------------------------------------------------
run make -C "$REPO" venv
echo "  gates on this box:"
run make -C "$REPO" check

# --- the guest: image, domain, boot unit --------------------------------------------------
if [ "$IMAGE" = "1" ] && command -v virsh >/dev/null; then
  need_root "image build and domain definition"
  if [ "$DRY" = "1" ]; then echo "  would: build the guest image (long; root + network) unless --no-image"; else
    run "$REPO_DEPLOY/guest/build.sh"
    run virsh define "$REPO/deploy/guest/domain.xml"
    run virsh start armarium-guest || echo "  domain did not start: check deploy/guest/README.md (rule 26: a rebuilt image is not the running guest)"
  fi
  if [ -f /etc/systemd/system/armarium-vm-boot.service ]; then echo "  boot unit installed"; else
    run install -m 0644 "$REPO/deploy/guest/armarium-vm-boot.service" /etc/systemd/system/
    run systemctl daemon-reload
    run systemctl enable armarium-vm-boot
  fi
else
  echo "  skipping the guest (no virsh, or --no-image). RUNBOOK steps 1-2 before the app can scrape anything." >&2
fi

echo "== done. Not done on purpose:"
echo "   * no edge route: deploy/portcullis/ (fragments.md) has to be merged into the panel first, and"
echo "     ARMARIUM_EDGE_KEY has to be the same value on both sides. Until then the app is loopback-only."
echo "   no first novel: add one through the UI; that is the run that drafts the site's adapter."
echo "   then: deploy/doctor.sh (green is the gate for deploy/update.sh)"
