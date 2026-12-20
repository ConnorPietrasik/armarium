#!/usr/bin/env bash
set -euo pipefail
# The one host-side rule the app needs and libvirt does not install: libvirt's firewall for the NAT
# network refuses every *new* connection to the guest's segment that did not leave by OUTPUT, so a
# container dispatching to the guest dies there while the host's own connect succeeds — and the app
# dispatches from inside a container. The chain that refuses is libvirt's own and it rewrites that
# table whenever the network restarts, so this is applied by deploy/setup.sh and re-applied by
# armarium-dispatch-route.service (at boot, and by its timer after a network restart) rather than
# typed once by hand.
#
# app/doctor_host.py's `vm_dispatch` reads the same table and fails while this rule is missing.
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${PYTHON:-python3}"
DRY=0; ENV_ARG=""
while [ $# -gt 0 ]; do case "$1" in
  --dry-run) DRY=1; shift;;
  --env) ENV_ARG="${2:?--env needs a path}"; shift 2;;
  *) echo "unknown argument: $1 (try --env PATH, --dry-run)" >&2; exit 2;;
esac; done

REPO="${ARMARIUM_REPO:-}"
[ -n "$REPO" ] || for c in "$SELF/.." /opt/armarium-repo "$PWD"; do
  [ -f "$c/Makefile" ] && [ -f "$c/pyproject.toml" ] && { REPO="$(cd "$c" && pwd)"; break; }
done
ENV_FILE="${ENV_ARG:-${ARMARIUM_ENV_FILE:-${REPO:+$REPO/.env}}}"  # an explicit --env wins over the environment, as in setup.sh
[ -n "$ENV_FILE" ] && [ -r "$ENV_FILE" ] || { echo "cannot read ${ENV_FILE:-<no checkout found>}: run this with sudo" >&2; exit 2; }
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
: "${ARMARIUM_VM_IP:?ARMARIUM_VM_IP (the guest's dispatch address)}"
: "${ARMARIUM_GUEST_PORT:?ARMARIUM_GUEST_PORT (the guest's dispatch listener)}"

# The bridge is whatever the host routes the guest through, not a name this file gets to assume:
# libvirt's default network is virbr0 here and something else on a box that renamed it. The guest is
# on-link on that bridge, so a route through a gateway (`via`) means the bridge is down and the
# answer belongs to the default route — reading the table for that device would report "nothing to
# open" on a box where nothing works.
ROUTE_OUT="$(ip -o -4 route get "$ARMARIUM_VM_IP" 2>/dev/null || true)"
BRIDGE="$(printf '%s' "$ROUTE_OUT" | sed -n 's/.* dev \([^ ]*\).*/\1/p' | sed -n 1p)"
case "$ROUTE_OUT" in
  *" via "*|"") echo "no direct route to $ARMARIUM_VM_IP on a libvirt bridge: is libvirt's default network up?" >&2; exit 2 ;;
esac
[ -n "$BRIDGE" ] && [ "$BRIDGE" != "lo" ] || { echo "no direct route to $ARMARIUM_VM_IP on a libvirt bridge: is libvirt's default network up?" >&2; exit 2; }

# Where the refusal lives, and whether the flow is already open. One word, then the chain.
FOUND="$("$PY" "$SELF/libvirt_route.py" "$BRIDGE" "$ARMARIUM_VM_IP" "$ARMARIUM_GUEST_PORT")"
STATE="$(printf '%s' "$FOUND" | cut -f1)"
CHAIN="$(printf '%s' "$FOUND" | cut -f2)"

case "$STATE" in
  open) echo "  the dispatch route is already open in libvirt's table" ;;
  none) echo "  libvirt's table refuses nothing on $BRIDGE: nothing to open (libvirt's firewall backend is off here)" ;;
  absent) echo "  libvirt has no firewall table here: nothing to open (libvirt's firewall backend is off)" ;;
  unreadable)
    echo "  cannot read libvirt's table ip libvirt_network (root needed): nothing changed" >&2
    exit 2 ;;
  missing)
    [ -n "$CHAIN" ] || { echo "dispatch-route: libvirt's table refuses the segment but names no chain: $FOUND" >&2; exit 2; }
    RULE=(nft insert rule ip libvirt_network "$CHAIN" oif "$BRIDGE" ip daddr "$ARMARIUM_VM_IP" tcp dport "$ARMARIUM_GUEST_PORT" ct state new accept)
    if [ "$DRY" = "1" ]; then echo "  would: ${RULE[*]}"; else echo "  doing: ${RULE[*]}"; "${RULE[@]}"; fi
    echo "  armarium-dispatch-route.service (and its timer) re-apply this after libvirt rewrites its table"
    ;;
  *) echo "dispatch-route: did not understand what libvirt's table says: $FOUND" >&2; exit 2 ;;
esac
