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
    HOST_IP="$(ip -o -4 addr show dev "$BRIDGE" 2>/dev/null | awk 'NR==1{split($4,a,"/"); print a[1]}')"
    GUEST_NET="$(ip -o -4 route show dev "$BRIDGE" 2>/dev/null | awk '$1 ~ /\// && $2 == "proto" {print $1; exit}')"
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
  UFW_STATUS="$(ufw status)"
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
  SUBMIT_HOST="${ARMARIUM_SUBMIT_HOST:-}"
  [ -n "$SUBMIT_HOST" ] || SUBMIT_HOST="${ARMARIUM_BIND:-$HOST_IP}"
  case "$SUBMIT_HOST" in ""|0.0.0.0|"::"|"*") SUBMIT_HOST="" ;; esac
  SUBMIT_UNREACHABLE=0
  case "$SUBMIT_HOST" in 127.*|localhost) SUBMIT_UNREACHABLE=1 ;; esac
  if [ "$SUBMIT_UNREACHABLE" = "1" ]; then
    echo "  NOT added: ARMARIUM_BIND is $SUBMIT_HOST, so the guest would be told to post its results to"
    echo "   127.0.0.1 — inside the guest that is the guest's own door, and no rule on $HOST_IF can fix"
    echo "   that. This is the expected state before the edge route is merged, and nothing can"
    echo "   scrape until it changes: name an address on $HOST_IF in ARMARIUM_BIND, or the address the"
    echo "   guest should reach in ARMARIUM_SUBMIT_HOST, and re-run this script to get the rule."
  fi
  submit_rule=(ufw allow in on "$HOST_IF")
  if [ -n "$SUBMIT_HOST" ]; then
    submit_rule+=(to "$SUBMIT_HOST")
  else
    echo "  ARMARIUM_BIND is a wildcard: the submit rule is written for any destination on $HOST_IF"
  fi
  submit_rule+=(port "$ARMARIUM_SUBMIT_PORT" proto tcp from "$GUEST_NET")
  if [ "$SUBMIT_UNREACHABLE" = "1" ]; then
    echo "  (submit rule skipped: see above)"
  elif ! ufw_has_in_rule "$ARMARIUM_SUBMIT_PORT" tcp "$SUBMIT_HOST"; then
    run "${submit_rule[@]}" comment 'armarium: scraper VM submits results home'
    if [ -n "$SUBMIT_HOST" ]; then
      echo "  (a submit rule naming some other destination is stale, not a second way in:"
      echo "   sudo ufw status numbered, then sudo ufw delete <n>)"
    fi
  else echo "  submit-port rule present for ${SUBMIT_HOST:-any destination on $HOST_IF}"; fi
  echo "  NOT added, by hand: sudo ufw route allow from ${ARMARIUM_VM_IP}/32 comment 'armarium VM egress'"
else
  if [ "$DRY" = "1" ] && [ "$(id -u)" != "0" ] && command -v virsh >/dev/null; then
    echo "  no virbr0 read: a dry run as $(id -un) may not be allowed to read qemu:///system. The three"
    echo "  rules below need root and need virbr0; the real run prints them verbatim." >&2
  else
    echo "  ${NET_WHY:-no virbr0 to read — apply the guest firewall rules by hand}" >&2
  fi
fi

# --- firewall: what the edge needs from the host -----------------------------------------
if command -v ufw >/dev/null; then
  UI_BIND="${ARMARIUM_BIND:-}"
  case "$UI_BIND" in
    "" | 127.* | localhost | ::1)
      echo "  NOT added: the UI rule. The app binds ${UI_BIND:-nothing}, so nothing off this host can reach"
      echo "   it and the rule would admit traffic that cannot exist. Name the address Traefik's container"
      echo "   can reach in ARMARIUM_BIND and re-run this to get the rule."
      ;;
    *)
      need_root "the UI firewall rule"
      UI_STATUS="$(ufw status 2>/dev/null || true)"
      EDGE_RANGE=""
      EDGE_WHERE=""
      if command -v docker >/dev/null; then
        EDGE_RANGE="$(docker network inspect edge -f '{{(index .IPAM.Config 0).Subnet}}' 2>/dev/null || true)"
        case "$EDGE_RANGE" in *.*/[0-9]*) EDGE_WHERE="the live 'edge' network" ;; *) EDGE_RANGE="" ;; esac
      fi
      if [ -z "$EDGE_RANGE" ]; then
        EDGE_RANGE="${ARMARIUM_EDGE_SUBNET:-}"
        EDGE_WHERE="ARMARIUM_EDGE_SUBNET"
      fi
      if [ -z "$EDGE_RANGE" ]; then
        echo "  NOT added: the UI rule — no edge range to scope it to. There is no 'edge' network docker can"
        echo "   describe and ARMARIUM_EDGE_SUBNET is empty. Step 3 has the command; derive the range with"
        echo "   sudo docker network inspect edge -f '{{(index .IPAM.Config 0).Subnet}}'."
      else
        ufw_has_ui_rule() {
          if [ -n "$1" ]; then
            "$SELF/ufw_rule.sh" --port "$ARMARIUM_PORT" --proto tcp --dest "$1" --from "$EDGE_RANGE" <<<"$UI_STATUS"
          else
            "$SELF/ufw_rule.sh" --port "$ARMARIUM_PORT" --proto tcp --from "$EDGE_RANGE" <<<"$UI_STATUS"
          fi
        }
        ui_rule=(ufw allow in from "$EDGE_RANGE")
        case "$UI_BIND" in 0.0.0.0 | "::" | "*") UI_DEST="" ;; *) UI_DEST="$UI_BIND"; ui_rule+=(to "$UI_DEST") ;; esac
        ui_rule+=(port "$ARMARIUM_PORT" proto tcp)
        if ufw_has_ui_rule "$UI_DEST"; then
          echo "  UI rule present: tcp from $EDGE_RANGE to ${UI_DEST:-any address} port $ARMARIUM_PORT"
        else
          run "${ui_rule[@]}" comment 'armarium UI from the edge network'
          echo "  (the range came from $EDGE_WHERE; a rule for this port naming a different From is stale,"
          echo "   not a second way in — sudo ufw status numbered, then sudo ufw delete <n>. The edge"
          echo "   credential is what actually gates the app, so an unscoped 'Anywhere' rule is worse than"
          echo "   none: the doctor reports it as ui_edge_rule.)"
        fi
      fi
      ;;
  esac
fi

# --- the app itself ---------------------------------------------------------------------
export PYTHONDONTWRITEBYTECODE=1
run make -C "$REPO" venv
echo "  gates on this box:"
run make -C "$REPO" check

# --- the service: user, unit, and what it is allowed to write -------------------------------
SERVICE=armarium@.service
SERVICES=("armarium@ui" "armarium@submit" "armarium@worker")
SVC_USER=armarium
need_root "service user, unit, and ownership of the state directories"
if id -u "$SVC_USER" >/dev/null 2>&1; then
  echo "  user $SVC_USER exists (uid $(id -u "$SVC_USER"))"
else
  run useradd --system --home-dir /nonexistent --shell /usr/sbin/nologin "$SVC_USER"
fi
STATE_DIRS=( "$(dirname "$ARMARIUM_DB")" "$(dirname "$ARMARIUM_STORE")" "$ARMARIUM_ADAPTER_DIR" )
[ -n "${ARMARIUM_LIBRARY:-}" ] && STATE_DIRS+=( "$ARMARIUM_LIBRARY" )
for d in "${STATE_DIRS[@]}"; do
  run install -d -m 0750 -o "$SVC_USER" -g "$SVC_USER" "$d"
  if [ "$DRY" = "0" ] && [ -n "$(find "$d" ! -user "$SVC_USER" -print -quit 2>/dev/null)" ]; then
    echo "  doing: chown -R $SVC_USER $d"; chown -R "$SVC_USER:$SVC_USER" "$d"
  elif [ "$DRY" = "1" ]; then echo "  would: chown -R $SVC_USER $d (if anything in it is not already owned)"; fi
done
if [ -f "$ENV_FILE" ]; then
  run chown "root:$SVC_USER" "$ENV_FILE"; run chmod 0640 "$ENV_FILE"
fi
UNIT_SRC="$REPO/deploy/systemd/$SERVICE"
[ -f "$UNIT_SRC" ] || { echo "  $UNIT_SRC is missing; the unit cannot be installed from nowhere" >&2; exit 2; }
PREFIX="$REPO"
ENV_ABS="$(cd "$(dirname "$ENV_FILE")" && pwd)/$(basename "$ENV_FILE")"
if [ "$DRY" = "1" ]; then
  echo "  would: install /etc/systemd/system/$SERVICE from $UNIT_SRC and enable ${SERVICES[*]}, prefix $PREFIX, env $ENV_ABS"
else
  python3 - "$UNIT_SRC" "/etc/systemd/system/$SERVICE" "$PREFIX" "$ENV_ABS" <<'PYUNIT'
import sys

src, dst, prefix, env_abs = sys.argv[1:5]
out = []
for line in open(src, encoding="utf-8").read().splitlines():
    if line.startswith("EnvironmentFile="):
        out.append(f"EnvironmentFile={env_abs}")
    else:
        out.append(line.replace("/opt/armarium-repo", prefix))
open(dst, "w", encoding="utf-8").write("\n".join(out) + "\n")
PYUNIT
  chmod 0644 "/etc/systemd/system/$SERVICE"
fi
DROP="/etc/systemd/system/$SERVICE.d/state.conf"
HOMED=0
case "$PREFIX" in /home/*|/root*|/run/user/*) HOMED=1 ;; esac
if [ "$HOMED" = "1" ]; then
  echo "  the checkout is under a protected home ($PREFIX), so the unit gets ProtectHome=read-only"
  echo "  instead of the shipped true: with true the service cannot see its own python and exits at EXEC."
  echo "  It still cannot read or write anything under $PREFIX — it can only execute it." >&2
fi
if [ "$DRY" = "1" ]; then
  echo "  would: write $DROP: ReadWritePaths=${STATE_DIRS[*]} $PREFIX/var"
  [ "$HOMED" = "1" ] && echo "  would: and ProtectHome=read-only, for the reason above"
else
  install -d -m 0755 "$(dirname "$DROP")"
  {
    echo "# generated by deploy/setup.sh from $ENV_FILE — change .env and re-run setup, not this file"
    echo "[Service]"
    printf 'ReadWritePaths=%s\n' "${STATE_DIRS[*]} $PREFIX/var"
    if [ "$HOMED" = "1" ]; then
      echo "ProtectHome=read-only"
    fi
  } > "$DROP"
fi
run systemctl daemon-reload
for s in "${SERVICES[@]}"; do run systemctl enable "$s"; done
echo "  not started by this script: run deploy/doctor.sh, then 'systemctl start ${SERVICES[0]}' (or all three)."
echo "  (the unit template is $SERVICE, the checkout it points at is $PREFIX; update.sh takes --unit ${SERVICE%@*})"

# --- the guest: image, domain, boot unit --------------------------------------------------
if command -v virsh >/dev/null; then
  need_root "boot unit"
  if [ -f /etc/systemd/system/armarium-vm-boot.service ]; then echo "  boot unit installed"; else
    run install -m 0644 "$REPO/deploy/guest/armarium-vm-boot.service" /etc/systemd/system/
    run systemctl daemon-reload
    run systemctl enable armarium-vm-boot
    run systemctl start armarium-vm-boot
  fi
  if [ "$IMAGE" = "1" ]; then
    need_root "image build and domain definition"
    if [ "$DRY" = "1" ]; then echo "  would: build the guest image (long; root + network)"; else
      run "$REPO_DEPLOY/guest/build.sh"
      run $VIRSH_SYS define "$REPO/deploy/guest/domain.xml"
      run $VIRSH_SYS start armarium-guest || echo "  domain did not start: check deploy/guest/README.md (a rebuilt image is not the running guest: undefine it first)"
    fi
  else
    echo "  --no-image: the guest image was not rebuilt or defined. Build and define it before the app can scrape anything."
  fi
else
  echo "  no virsh: skipping the guest work (the boot unit needs it). Build and define the guest before the app can scrape anything." >&2
fi

echo "== done. Not done on purpose:"
echo "   * the service is enabled but not started: deploy/doctor.sh first, then systemctl start armarium@{ui,submit,worker}"
echo "   * no edge route: deploy/portcullis/ (fragments.md) has to be merged into the panel first, and"
echo "     ARMARIUM_EDGE_KEY has to be the same value on both sides. Until then the app is loopback-only."
echo "     the value to carry over, read it rather than copying it out of a scrollback:"
echo "       sudo grep '^ARMARIUM_EDGE_KEY=' $ENV_OUT"
echo "     (not printed here on purpose: this script's output ends up in terminals and pasted transcripts,"
echo "      and an edge credential in either is a way past Authelia)"
echo "   no first novel: put the site's host on the site allowlist first. The Operations page is the only"
echo "     door for that today (no CLI yet), and an empty allowlist denies in BOTH boxes - adding a novel"
echo "     deliberately does not extend it. Then add the novel in the UI: that is the run that drafts the"
echo "     site's adapter."
echo "   then: deploy/doctor.sh (green is the gate for deploy/update.sh)"
