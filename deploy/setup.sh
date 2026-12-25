#!/usr/bin/env bash
set -euo pipefail
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="${ARMARIUM_REPO:-}"
[ -n "$REPO" ] || for c in "$SELF/.." /opt/armarium-repo "$PWD"; do
  [ -f "$c/Makefile" ] && [ -f "$c/pyproject.toml" ] && [ -d "$c/deploy/guest" ] && { REPO="$(cd "$c" && pwd)"; break; }
done
APP_REPO="/opt/armarium-repo"
DRY=0; IMAGE=1; PKG=1; ENV_ARG=""
while [ $# -gt 0 ]; do case "$1" in
  --dry-run) DRY=1; shift;;
  --no-image) IMAGE=0; shift;;
  --no-packages) PKG=0; shift;;
  --repo) REPO="${2:?}"; shift 2;;   # not resolved with cd: a bad path must reach the check below
  --env) ENV_ARG="${2:?}"; shift 2;;
  *) echo "unknown argument: $1 (try --dry-run, --no-image, --no-packages, --repo PATH, --env PATH)" >&2; exit 2;;
esac; done
if [ ! -f "$REPO/Makefile" ]; then
  echo "setup needs the checkout: it builds the guest image and the app image from files in it." >&2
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
  [ "$DRY" = "1" ] && { echo "  (dry run: $1 would need root)"; return 0; }
  [ "$(id -u)" = "0" ] || { echo "$1 needs root" >&2; exit 2; }
}

echo "== Armarium setup"
ENV_FILE="${ENV_ARG:-${ARMARIUM_ENV_FILE:-}}"
[ -n "$ENV_FILE" ] || ENV_FILE="$REPO/.env"
if [ ! -f "$ENV_FILE" ] && [ "$DRY" = "1" ] && [ -f "$REPO/.env.example" ]; then
  ENV_FILE="$REPO/.env.example"
  echo "  NOTE: no .env yet, so the paths below come from .env.example. Not your topology — your defaults." >&2
fi
[ -f "$ENV_FILE" ] || { echo "no $REPO/.env: copy .env.example and set the paths (setup does not invent your topology)" >&2; exit 2; }
echo "  settings from $ENV_FILE"
load_env() { # load_env <file>: export every NAME=value line, each as one literal word
  local _line _n _v
  while IFS= read -r _line || [ -n "$_line" ]; do
    case "$_line" in
      ''|'#'*) continue ;;
      [A-Za-z_]*) ;;
      *) continue ;;
    esac
    _n=${_line%%=*}
    _v=${_line#*=}
    _v=${_v%\"}; _v=${_v#\"}; _v=${_v%\'}; _v=${_v#\'}
    export "$_n=$_v"
  done < "$1"
  return 0
}

load_env "$ENV_FILE"
missing=0
for name in ARMARIUM_DB ARMARIUM_STORE ARMARIUM_ADAPTER_DIR ARMARIUM_VM_IP ARMARIUM_PORT ARMARIUM_SUBMIT_PORT; do
  [ -n "${!name:-}" ] || { echo "  $name is unset in .env"; missing=1; }
done
if [ "$missing" != "0" ]; then
  echo ".env is incomplete: setup will not guess a path or an address." >&2
  echo "  add the names above with this box's values — .env.example has the shape, and" >&2
  echo "  ARMARIUM_ADAPTER_DIR is the one a checkout from before it existed is always missing." >&2
  exit 2
fi

# --- packages -------------------------------------------------------------------------
if ! command -v pacman >/dev/null; then
  echo "no pacman: this script assumes the Arch-family host Portcullis runs." >&2
  echo "Install qemu-desktop, libvirt, dnsmasq, ufw, iproute2, curl, rsync, python by hand," >&2
  echo "then re-run this script." >&2
  PKGS=()
else
  INSTALL=(pacman -Syu --noconfirm)
  PKGS=(qemu-desktop libvirt dnsmasq ufw iproute2 curl rsync python)
fi

if [ "${#PKGS[@]}" -gt 0 ] && [ "$PKG" = "1" ]; then
  need_root "package install"
  echo "  packages: ${INSTALL[*]} ${PKGS[*]}"
  echo "            (-Syu upgrades EVERY package on this host, not only these; --no-packages to skip)"
  # shellcheck disable=SC2068
  run sudo "${INSTALL[@]}" ${PKGS[@]}
elif [ "$PKG" != "1" ]; then
  echo "  --no-packages: assumed present ($(command -v qemu-img >/dev/null && echo qemu || echo 'no qemu-img'), $(command -v virsh >/dev/null && echo virsh || echo 'no virsh'), $(command -v dnsmasq >/dev/null && echo dnsmasq || echo 'no dnsmasq'), $(command -v ufw >/dev/null && echo ufw || echo 'no ufw'))"
fi

# --- state the app owns ----------------------------------------------------------------
need_root "directory creation"
run install -d -m 0750 "$(dirname "$ARMARIUM_DB")" "$(dirname "$ARMARIUM_STORE")" "$ARMARIUM_ADAPTER_DIR"
volume_of() { # volume_of <path> — the filesystem that *will* hold it, by the nearest ancestor that exists
  local p="$1"
  while [ ! -e "$p" ] && [ "$p" != "/" ]; do p="$(dirname "$p")"; done
  df --output=source "$p" 2>/dev/null | tail -1 | tr -d ' '
}
ROOT_VOLUME="$(volume_of /)"
for d in "$(dirname "$ARMARIUM_STORE")" "$ARMARIUM_ADAPTER_DIR"; do
  vol="$(volume_of "$d")"
  if [ -z "$vol" ]; then
    echo "  NOTE cannot tell which volume $d will be on (df said nothing) — check it yourself" >&2
  elif [ "$vol" != "$ROOT_VOLUME" ]; then
    echo "  $d is on $vol, not the root volume ($ROOT_VOLUME)"
  else
    echo "  NOTE $d is on the root volume ($ROOT_VOLUME): state belongs on the data volume named in .env" >&2
  fi
done
if [ "$(cd "$REPO" && pwd)" != "$APP_REPO" ] && [ "$DRY" = "0" ]; then
  echo "  note: this checkout is $(cd "$REPO" && pwd), the panel expects $APP_REPO — install with:"
  echo "        git clone <remote> $APP_REPO   (or move this checkout there) and re-run setup there"
fi

# --- secrets, only if absent -----------------------------------------------------------
env_has() { grep -q "^$1=." "$ENV_OUT" 2>/dev/null; }
env_put() { # env_put <NAME> <value>: set or replace one line, literally, never appending a duplicate
  local name="$1" value="$2"
  if [ "$DRY" = "1" ]; then echo "  would: set $name in $ENV_OUT"; return 0; fi
  if grep -q "^${name}=" "$ENV_OUT"; then
    python3 - "$ENV_OUT" "$name" "$value" <<'PY'
import sys

path, name, value = sys.argv[1], sys.argv[2], sys.argv[3]
lines = open(path, encoding="utf-8").read().splitlines(keepends=True)
out, hit = [], False
for line in lines:
    if line.startswith(f"{name}="):
        out.append(f"{name}={value}\n")
        hit = True
    else:
        out.append(line)
if not hit:
    out.append(f"{name}={value}\n")
open(path, "w", encoding="utf-8").writelines(out)
PY
  else
    printf '%s=%s\n' "$name" "$value" >> "$ENV_OUT"
  fi
  chmod 600 "$ENV_OUT"
}
generate() { # generate <NAME> <what it is for>: write a fresh secret only when the line is empty
  if env_has "$1"; then echo "  $1 already set: left alone"; return 0; fi
  local secret; secret="$(od -An -N48 -tx1 /dev/urandom | tr -d ' \n')"
  if [ "$DRY" = "1" ]; then echo "  would: generate $1 into $ENV_OUT"; return 0; fi
  env_put "$1" "$secret"
  echo "  generated $1 ($2)"
}

ENV_OUT="$ENV_FILE"
if [ "$ENV_FILE" = "$REPO/.env.example" ]; then
  ENV_OUT="$REPO/.env"
  if [ "$DRY" = "1" ]; then
    echo "  would: create $ENV_OUT from .env.example, then generate the secrets into it"
  else
    cp "$REPO/.env.example" "$ENV_OUT"; chmod 600 "$ENV_OUT"
  fi
fi
generate ARMARIUM_EDGE_KEY "it must be copied into the panel's secrets before any route goes in"
generate ARMARIUM_SUBMIT_TOKEN "the machine API in both directions: the app dispatches with it, the guest submits with it"

if env_has ARMARIUM_LLM_API_KEY; then
  echo "  ARMARIUM_LLM_API_KEY already set: left alone"
else
  PANEL_ENV_FILE="$(python3 "$REPO/deploy/guest/parse_env.py" --only ARMARIUM_PANEL_ENV "$ENV_FILE" 2>/dev/null || true)"
  if [ -z "$PANEL_ENV_FILE" ]; then
    PANEL_ENV_FILE="$(python3 "$REPO/deploy/guest/parse_env.py" --only ARMARIUM_PANEL_ENV "$REPO/.env.example" 2>/dev/null || true)"
  fi
  KEY=""
  if [ -z "$PANEL_ENV_FILE" ]; then
    echo "  WARN ARMARIUM_PANEL_ENV is unset, so this script will not go looking for the panel's .env."
    echo "       Set it (see .env.example) or paste LLM_API_KEY onto ARMARIUM_LLM_API_KEY by hand."
  fi
  for want in LLM_API_KEY; do
    [ -n "$PANEL_ENV_FILE" ] || break
    if [ -r "$PANEL_ENV_FILE" ]; then
      KEY="$(python3 "$REPO/deploy/guest/parse_env.py" --only "$want" "$PANEL_ENV_FILE" 2>/dev/null || true)"
    elif [ "$DRY" = "0" ] && command -v sudo >/dev/null; then
      KEY="$(sudo -n python3 "$REPO/deploy/guest/parse_env.py" --only "$want" "$PANEL_ENV_FILE" 2>/dev/null || true)"
    fi
    [ -n "$KEY" ] && { echo "  took ARMARIUM_LLM_API_KEY from $want in $PANEL_ENV_FILE"; break; }
  done
  if [ -n "$KEY" ]; then
    if [ "$DRY" = "1" ]; then echo "  would: write ARMARIUM_LLM_API_KEY (from the panel) into $ENV_OUT"; else
      env_put ARMARIUM_LLM_API_KEY "$KEY"; echo "  wrote ARMARIUM_LLM_API_KEY"
    fi
  elif [ "$DRY" = "1" ]; then
    echo "  would: copy LLM_API_KEY from ${PANEL_ENV_FILE:-the panel env} into ARMARIUM_LLM_API_KEY (not readable in a dry run)"
  elif [ -n "$PANEL_ENV_FILE" ]; then
    echo "  WARN no model key: $PANEL_ENV_FILE has no LLM_API_KEY (or this user cannot read it)."
    echo "       Until it is set, preflight fails with 'no key in env ARMARIUM_LLM_API_KEY' and nothing"
    echo "       translates. Fix either way:"
    echo "         sudo python3 $REPO/deploy/guest/parse_env.py --only LLM_API_KEY $PANEL_ENV_FILE"
    echo "       and paste the value onto ARMARIUM_LLM_API_KEY in $ENV_OUT, or re-run this script as root."
    echo "       deploy/guest/build.sh refuses to bake an image without it, so the guest cannot be built"
    echo "       from this state by accident."
  fi
fi

# --- firewall: what the guest needs from the host ---------------------------------------
HOST_IF="virbr0"
VIRSH_SYS="virsh -c qemu:///system"
if command -v virsh >/dev/null; then
  need_root "libvirt default network"
  if ! command -v dnsmasq >/dev/null 2>&1; then
    echo "  dnsmasq is missing: libvirt's default network cannot start without it, and the guest has no" >&2
    echo "  resolver at all (systemd-resolved listens on loopback only, which a VM cannot reach)." >&2
  fi
  run systemctl enable --now libvirtd
  net_is_active() {
    local out
    out="$($VIRSH_SYS net-info default 2>/dev/null || true)"
    [[ "$out" == *"Active:"*"yes"* ]]
  }
  if net_is_active; then
    echo "  libvirt default network active"
  else
    run $VIRSH_SYS net-define /etc/libvirt/qemu/networks/default.xml || true
    run $VIRSH_SYS net-start default || true
    run $VIRSH_SYS net-autostart default || true
    if net_is_active; then
      echo "  libvirt default network active"
    elif [ "$DRY" = "1" ]; then
      echo "  would: define/start/autostart libvirt's 'default' network (not active, or not readable)"
    else
      echo "  the libvirt 'default' network is not active, and the guest has no virbr0, no lease and no" >&2
      echo "  resolver without it. Run:"
      echo "    $VIRSH_SYS net-start default && $VIRSH_SYS net-autostart default"
      echo "  and if that answers 'already active', dump the definition and look for the bridge:"
      echo "    $VIRSH_SYS net-dumpxml default"
      echo "   an active network with no virbr0 behind it is a dnsmasq that failed to start)" >&2
      exit 2
    fi
  fi
  NET_XML="$($VIRSH_SYS net-dumpxml default 2>/dev/null || true)"
  BRIDGE="$(printf '%s\n' "$NET_XML" | sed -n "s:.*<bridge name=[\"']\([^\"']*\)[\"'].*:\1:p" | sed -n 1p)"
  HOST_IP=""; GUEST_NET=""
  if [ -n "$BRIDGE" ]; then
    HOST_IP="$(ip -o -4 addr show dev "$BRIDGE" 2>/dev/null | awk 'NR==1{split($4,a,"/"); print a[1]}' || true)"
    GUEST_NET="$(ip -o -4 route show dev "$BRIDGE" 2>/dev/null | awk '$1 ~ /\// && $2 == "proto" {print $1; exit}' || true)"
  fi
  if [ -n "$HOST_IP" ] && [ -n "$GUEST_NET" ]; then
    NET_WHY=""
  elif [ -n "$BRIDGE" ]; then
    NET_WHY="libvirt defines 'default' on $BRIDGE, but $BRIDGE carries no IPv4 address: the network is"
    NET_WHY="$NET_WHY defined and not up, or its bridge/dnsmasq failed. No firewall rule for the guest can"
    NET_WHY="$NET_WHY be written against a bridge that carries nothing (look with:"
    NET_WHY="$NET_WHY ip -4 addr show $BRIDGE)"
  elif [ -n "$NET_XML" ]; then
    NET_WHY="libvirt's 'default' network names no <bridge name=...>, which is a definition this script"
    NET_WHY="$NET_WHY cannot use: $VIRSH_SYS net-dumpxml default"
  fi
else HOST_IP=""; GUEST_NET=""; NET_WHY="virsh is not installed: the guest and its firewall rules are manual here"; fi
if command -v ufw >/dev/null && [ -n "$HOST_IP" ] && [ -n "$GUEST_NET" ]; then
  need_root "firewall rules"
  # A dry run may not be root: an unreadable status reads as "no rule yet", which the doctor reports.
  UFW_STATUS="$(ufw status 2>/dev/null || true)"
  UFW_STATUS_VERBOSE="$(ufw status verbose 2>/dev/null || true)"
  ufw_has_in_rule() { # ufw_has_in_rule <port> <proto> [destination]
    if [ -n "${3:-}" ]; then
      "$SELF/ufw_rule.sh" --port "$1" --proto "$2" --iface "$HOST_IF" --dest "$3" <<<"$UFW_STATUS"
    else
      "$SELF/ufw_rule.sh" --port "$1" --proto "$2" --iface "$HOST_IF" <<<"$UFW_STATUS"
    fi
  }
  for proto in tcp udp; do
    if ! ufw_has_in_rule 53 "$proto"; then
      run ufw allow in on "$HOST_IF" to "$HOST_IP" port 53 proto "$proto" from "$GUEST_NET" \
        comment 'armarium: guest DNS through the host resolver'
    else echo "  DNS/${proto} rule present"; fi
  done
  # Loopback or unset in .env means "not decided yet": the virbr0 address is what the guest image
  # carries, so that is the value to publish to — and to record, because compose publishes the
  # submit port to exactly ARMARIUM_SUBMIT_HOST.
  SUBMIT_HOST="${ARMARIUM_SUBMIT_HOST:-}"
  case "$SUBMIT_HOST" in ""|127.*|localhost) SUBMIT_HOST="$HOST_IP" ;; esac
  case "$SUBMIT_HOST" in 0.0.0.0|"::"|"*") SUBMIT_HOST="" ;; esac
  if [ -n "$SUBMIT_HOST" ]; then env_put ARMARIUM_SUBMIT_HOST "$SUBMIT_HOST"; fi
  # No firewall rule for the submit port, on purpose. The submit listener is a container now and its
  # port is published to $SUBMIT_HOST only (compose.yaml), and docker programs that DNAT in
  # nat/PREROUTING — before ufw's INPUT chain ever sees the packet. A rule here would be decoration
  # that reads like a gate, which is worse than none: the thing that decides exposure is the published
  # binding, and app/doctor_host.py asserts that binding rather than a rule.
  #
  # A rule left behind by an earlier run of this script is therefore stale, not a second way in — and
  # it is worth deleting so the next reader is not told two stories about the same port.
  if ufw_has_in_rule "$ARMARIUM_SUBMIT_PORT" tcp "${SUBMIT_HOST:-}"; then
    echo "  NOTE a ufw rule still admits $ARMARIUM_SUBMIT_PORT/tcp to ${SUBMIT_HOST:-$HOST_IF}: it no longer"
    echo "       decides anything (docker's DNAT precedes ufw). Harmless, but delete it so the port has one"
    echo "       story: sudo ufw status numbered, then sudo ufw delete <n>."
  fi
  # The guest's way out: the scraper VM is the only thing here allowed to reach the internet, and
  # without this every site it asks times out.
  if printf '%s\n' "$UFW_STATUS_VERBOSE" | grep -qi 'allow (routed)'; then
    echo "  egress: the FORWARD policy already allows routed traffic, so $ARMARIUM_VM_IP needs no rule"
  elif "$SELF/ufw_rule.sh" --fwd-from "$ARMARIUM_VM_IP" <<<"$UFW_STATUS"; then
    echo "  egress rule present for $ARMARIUM_VM_IP"
  else
    run ufw route allow from "$ARMARIUM_VM_IP" comment 'armarium VM egress' ||
      echo "  NOTE the egress rule was not added. By hand: sudo ufw route allow from $ARMARIUM_VM_IP comment 'armarium VM egress'" >&2
  fi
else
  if [ "$DRY" = "1" ] && [ "$(id -u)" != "0" ] && command -v virsh >/dev/null; then
    echo "  no virbr0 read: a dry run as $(id -un) may not be allowed to read qemu:///system. The three"
    echo "  rules below need root and need virbr0; the real run prints them verbatim." >&2
  else
    echo "  ${NET_WHY:-no virbr0 to read — apply the guest firewall rules by hand}" >&2
  fi
fi

# --- what the edge needs, which is now nothing ---------------------------------------------
# Traefik and the app are containers on the same external network, so the route is a container-to-
# container connection on one bridge: it never reaches this host's INPUT chain, and ufw's rules for it
# decide nothing. Verified with ufw active — an edge container reached armarium-ui:8790 by service
# name while the same host had a deny-by-default INPUT policy and no rule of any kind for the port.
#
# So there is no UI rule to add, and ARMARIUM_BIND is no longer an address on this host: compose pins
# it to 0.0.0.0 *inside* the container (see compose.yaml), because a host-shaped value there produces
# a listener nothing can reach while the in-container healthcheck still passes.
if command -v ufw >/dev/null; then
  EDGE_RANGE="$(docker network inspect edge -f '{{(index .IPAM.Config 0).Subnet}}' 2>/dev/null || true)"
  case "$EDGE_RANGE" in *.*/[0-9]*) ;; *) EDGE_RANGE="${ARMARIUM_EDGE_SUBNET:-}" ;; esac
  UFW_NOW="$(ufw status 2>/dev/null || true)"
  if [ -z "$UFW_NOW" ]; then
    echo "  ufw status unreadable here (this wants root): no UI rule is needed either way — the route is"
    echo "       container to container on the edge bridge, and a stale rule for :$ARMARIUM_PORT decides nothing"
  elif "$SELF/ufw_rule.sh" --port "$ARMARIUM_PORT" --proto tcp <<<"$UFW_NOW"; then
    echo "  NOTE a ufw rule still admits $ARMARIUM_PORT/tcp: it decides nothing now (the route is container"
    echo "       to container on the edge bridge). Delete it so the port has one story:"
    echo "       sudo ufw status numbered, then sudo ufw delete <n>."
  else
    echo "  no UI rule needed: Traefik reaches armarium-ui over the '${EDGE_RANGE:-edge}' bridge, not this host"
  fi
fi

# --- the app itself ---------------------------------------------------------------------
export PYTHONDONTWRITEBYTECODE=1
run make -C "$REPO" venv
echo "  gates on this box:"
run make -C "$REPO" check

# --- the container: the uid it runs as, and what it is allowed to write -------------------------
# There is no unit and no service user any more: the three roles are compose services (compose.yaml at
# the repository root) and run as a numeric uid the image carries no passwd entry for. What is left to
# do here is the part a container cannot do for itself — own the state directories, and record the
# identity in .env so compose can interpolate it.
SVC_UID="${ARMARIUM_UID:-10001}"
SVC_GID="${ARMARIUM_GID:-10001}"
need_root "container identity and ownership of the state directories"
case "$SVC_UID$SVC_GID" in (*[!0-9]*) echo "ARMARIUM_UID / ARMARIUM_GID must be numbers, got $SVC_UID / $SVC_GID" >&2; exit 2 ;; esac
# A uid a host user already holds would make those state directories writable by that user as well,
# which is the opposite of what a separate identity is for. getent, not `id -u`: the argument is a
# number, and `id -u 10001` succeeds for a uid with no account behind it.
if getent passwd "$SVC_UID" >/dev/null 2>&1; then
  echo "  ARMARIUM_UID=$SVC_UID is already a host account ($(getent passwd "$SVC_UID" | cut -d: -f1)):" >&2
  echo "  pick another in .env and re-run. The state directories would be writable by it too." >&2
  exit 2
fi
command -v docker >/dev/null || { echo "  docker is not installed here: the app runs in containers now (compose.yaml)" >&2; exit 2; }
if ! docker compose version >/dev/null 2>&1; then
  echo "  the docker compose plugin is missing: install it, or every compose command below fails" >&2
  exit 2
fi
# The edge network is the panel's, declared external: compose will not create it, and a stack started
# without it fails at network setup rather than at the route.
if ! docker network inspect edge >/dev/null 2>&1; then
  echo "  NOTE there is no docker network named 'edge' on this box: compose.yaml joins it as an external"
  echo "       network and will not start without it. On a Portcullis server it exists; on a dev box,"
  echo "       'docker network create edge' is enough."
fi
STATE_DIRS=( "$(dirname "$ARMARIUM_DB")" "$(dirname "$ARMARIUM_STORE")" "$ARMARIUM_ADAPTER_DIR" )
[ -n "${ARMARIUM_LIBRARY:-}" ] && STATE_DIRS+=( "$ARMARIUM_LIBRARY" )
for d in "${STATE_DIRS[@]}"; do
  run install -d -m 0750 "$d"
  if [ "$DRY" = "0" ] && [ -n "$(find "$d" ! -uid "$SVC_UID" -print -quit 2>/dev/null)" ]; then
    echo "  doing: chown -R $SVC_UID:$SVC_GID $d"; chown -R "$SVC_UID:$SVC_GID" "$d"
  elif [ "$DRY" = "1" ]; then echo "  would: chown -R $SVC_UID:$SVC_GID $d (if anything in it is owned by someone else)"; fi
done
if [ -f "$ENV_FILE" ]; then
  run chown root:root "$ENV_FILE"; run chmod 0600 "$ENV_FILE"
fi
# The tag is recomputed by deploy/update.sh on every run, so this is only the first build's.
env_put ARMARIUM_UID "$SVC_UID"
env_put ARMARIUM_GID "$SVC_GID"
env_put ARMARIUM_IMAGE_TAG "$(git -C "$REPO" rev-parse --short HEAD 2>/dev/null || echo dev)"
echo "  not started by this script: run deploy/doctor.sh, then 'make up' from $REPO (builds the image, then starts it)."
echo "  (the state lives under $(dirname "$ARMARIUM_STORE"), owned by $SVC_UID:$SVC_GID; the image is"
echo "   tagged with the checkout's sha)"

# --- the guest: image, domain, boot unit --------------------------------------------------
if command -v virsh >/dev/null; then
  need_root "boot unit"
  if [ -f /etc/systemd/system/armarium-vm-boot.service ]; then echo "  boot unit installed"; else
    run install -m 0644 "$REPO/deploy/guest/armarium-vm-boot.service" /etc/systemd/system/
    run systemctl daemon-reload
    run systemctl enable armarium-vm-boot
    # First run has no domain yet: the image is built below and register.sh starts it. A start
    # failure here is expected then, and must not abort the rest of the setup.
    run systemctl start armarium-vm-boot || echo "  NOTE armarium-vm-boot did not start (no domain yet?): register.sh starts the guest once the image is built"
  fi
  # The containers dispatch to the guest from inside themselves, and libvirt's firewall for the NAT
  # network refuses a new connection to that segment unless it left by OUTPUT: without this the host's
  # own connects succeed and no job ever leaves. libvirt rewrites the table, so the rule is a unit and
  # a timer (boot, then every minute after a network restart) and not a one-off. Re-installed on every
  # run, rendered for this checkout: a stale unit or a disabled one would otherwise survive forever.
  RENDERED="$(mktemp)"
  sed -e "s|@REPO@|$REPO|g" "$REPO/deploy/guest/armarium-dispatch-route.service" > "$RENDERED"
  run install -m 0644 "$RENDERED" /etc/systemd/system/armarium-dispatch-route.service
  rm -f "$RENDERED"
  run install -m 0644 "$REPO/deploy/guest/armarium-dispatch-route.timer" /etc/systemd/system/
  run systemctl daemon-reload
  run systemctl enable armarium-dispatch-route armarium-dispatch-route.timer
  run "$REPO/deploy/dispatch-route.sh" --env "$ENV_FILE" ||
    echo "  NOTE the containers' route to the guest was not opened: vm_dispatch will say so until it is" >&2
  if [ "$IMAGE" = "1" ]; then
    need_root "image build and domain definition"
    if [ "$DRY" = "1" ]; then echo "  would: build the guest image (long; root + network)"; else
      run "$REPO_DEPLOY/guest/build.sh"
      # </dev/null: register.sh prompts on a terminal, and setup is not the place to destroy a
      # running guest — with no terminal it refuses and prints the recipe, as before.
      run "$REPO_DEPLOY/guest/register.sh" </dev/null || echo "  the domain was not moved onto the image just built: do what register.sh printed"
    fi
  else
    echo "  --no-image: the guest image was not rebuilt or defined. Build and define it before the app can scrape anything."
  fi
else
  echo "  no virsh: skipping the guest work (the boot unit needs it). Build and define the guest before the app can scrape anything." >&2
fi

echo "== done. Not done on purpose:"
echo "   * the stack is not started: deploy/doctor.sh first, then 'make up' from this checkout"
echo "   * no edge route: deploy/portcullis/ (fragments.md) has to be merged into the panel first, and"
echo "     ARMARIUM_EDGE_KEY has to be the same value on both sides. Until then the app is loopback-only."
echo "     the value to carry over, read it rather than copying it out of a scrollback:"
echo "       sudo grep '^ARMARIUM_EDGE_KEY=' $ENV_OUT"
echo "     (not printed here on purpose: this script's output ends up in terminals and pasted transcripts,"
echo "      and an edge credential in either is a way past Authelia)"
echo "   no first novel: add it in the UI. That is the run that drafts the site's adapter."
echo "   then: deploy/doctor.sh (green is the gate for deploy/update.sh)"
