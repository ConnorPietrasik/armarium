#!/usr/bin/env bash
set -euo pipefail

ENV_FILE="${ARMARIUM_NFT_ENV:-/etc/armarium/guest.env}"
[[ -r $ENV_FILE ]] || { echo "armarium-nft: missing $ENV_FILE" >&2; exit 1; }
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

: "${ARMARIUM_VM_IP:?ARMARIUM_VM_IP (the guest address)}"
: "${ARMARIUM_EDGE_SUBNET:?ARMARIUM_EDGE_SUBNET (segment the app dispatches from)}"
: "${ARMARIUM_OPS_SUBNET:?ARMARIUM_OPS_SUBNET (segment an operator may read from)}"
: "${ARMARIUM_GUEST_PORT:?ARMARIUM_GUEST_PORT (the agents dispatch listener)}"
: "${ARMARIUM_GUEST_PROXY:?ARMARIUM_GUEST_PROXY (http://127.0.0.1:PORT)}"

PY="${PYTHON:-/usr/bin/python}"
# The gateway the agents resolve DNS through. build.sh renders it into guest.env with
# deploy/guest/gateway.py, and that file ships into the image with the rest of deploy/, so a hand-edited
# env that lost the line falls back to the build's own derivation and not to a second one that could
# disagree. The reason is kept rather than dropped: "cannot derive" reads the same whether the segment
# is a /32 or the interpreter is missing, and the fix is the same knob either way.
GATEWAY="${ARMARIUM_EDGE_GATEWAY:-}"
if [ -z "$GATEWAY" ]; then
  GW_WHY="$(mktemp)"
  if ! GATEWAY="$("$PY" "${ARMARIUM_GATEWAY_PY:-/opt/armarium/deploy/guest/gateway.py}" "$ARMARIUM_OPS_SUBNET" 2>"$GW_WHY")"; then
    echo "armarium-nft: cannot derive the gateway from ARMARIUM_OPS_SUBNET=$ARMARIUM_OPS_SUBNET: $(cat "$GW_WHY")" >&2
    echo "armarium-nft: set ARMARIUM_EDGE_GATEWAY in $ENV_FILE" >&2
    rm -f "$GW_WHY"
    exit 1
  fi
  rm -f "$GW_WHY"
fi
PROXY_UID="$(id -u armarium-proxy)"

EGRESS_PORTS="${ARMARIUM_EGRESS_PORTS:-80 443}"
case "${EGRESS_PORTS//[, 0-9]/}" in
  "") ;;
  *) echo "armarium-nft: ARMARIUM_EGRESS_PORTS must be numbers and spaces, got: $EGRESS_PORTS" >&2
     exit 1 ;;
esac
EGRESS_SET="$(printf '%s' "$EGRESS_PORTS" | tr -s ' ,' ',' | sed 's/^,//; s/,$//')"

# The proxy may reach the web and not your own addresses: with no domain list in front of it, this
# is the boundary. `ARMARIUM_EGRESS_PRIVATE` names the exceptions and is empty in the image — only
# deploy/guest/local-loop.sh sets it, for the mock site it serves on the host. Loopback is accepted
# above this rule, so the agent still reaches the proxy.
PRIVATE_SET="10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 127.0.0.0/8, 169.254.0.0/16, 0.0.0.0/8"
PRIVATE_OK="${ARMARIUM_EGRESS_PRIVATE:-}"
PRIVATE_RULES=""
# set -f: the value is word-split on purpose, and a `*` in it must stay a `*` for the validator to refuse
set -f
for _cidr in $PRIVATE_OK; do
  # The same parser nft would have to trust, here before install: a ruleset that fails to install is
  # a guest with no egress confinement, not a cosmetic error.
  # IPv4 only: the rules below match `ip daddr`, and an IPv6 CIDR here would be a ruleset nft refuses.
  if ! "$PY" -c 'import ipaddress, sys; n = ipaddress.ip_network(sys.argv[1]); sys.exit(0 if n.version == 4 else 1)' "$_cidr" 2>/dev/null; then
    echo "armarium-nft: ARMARIUM_EGRESS_PRIVATE must be IPv4 CIDRs, got: $_cidr" >&2
    set +f
    exit 1
  fi
  PRIVATE_RULES+="add rule inet armarium output meta skuid $PROXY_UID tcp dport { $EGRESS_SET } ip daddr $_cidr accept
"
done
set +f
SUBMIT_HOST="${ARMARIUM_SUBMIT_HOST:?ARMARIUM_SUBMIT_HOST (the app address, for /machine/*)}"
: "${ARMARIUM_SUBMIT_PORT:?ARMARIUM_SUBMIT_PORT (the app submit listener port)}"
SUBMIT_PORT="$ARMARIUM_SUBMIT_PORT"
AGENT_UID="$(id -u armarium)"

STATE_DIR="${ARMARIUM_GUEST_FIREWALL_STATE:-/run/armarium}"
ROUTER_FILE="${ARMARIUM_ROUTER_EXCEPTION:-/var/lib/armarium/router-exception.json}"
ROUTER_STATE="none"
ROUTER_RULES=""
ROUTER_DESC=""
ROUTER_SHA=""
ROUTER_ADDRS=""
ROUTER_HOST=""
ROUTER_EXCEPTIONS_JSON=""
if [[ -s $ROUTER_FILE ]]; then
  if ! ROUTER_PARSED="$(PYTHONPATH="${PYTHONPATH:-/opt/armarium}" "$PY" - "$ROUTER_FILE" <<'PYEOF'
import ipaddress, json, sys
from app.scrape_contract import router_exceptions, router_sha256, router_sha256_set

raw = json.load(open(sys.argv[1], encoding="utf-8"))
exceptions = router_exceptions(raw)
if not exceptions:
    raise SystemExit("no usable exception")
listed = []
for e in exceptions:
    addrs = [str(ipaddress.ip_address(a)) for a in e["addrs"]]
    if not 0 < int(e["port"]) < 65536:
        raise SystemExit("port out of range")
    listed.append({"host": e["host"], "addrs": addrs, "port": e["port"], "sha256": router_sha256(e["host"], addrs, e["port"])})
    print("EXC", ",".join(addrs), e["port"], e["host"], router_sha256(e["host"], addrs, e["port"]), sep="\t")
print("SET", router_sha256_set(exceptions), sep="\t")
print("JSON", json.dumps(listed), sep="\t")
PYEOF
  )"; then
    echo "armarium-nft: $ROUTER_FILE exists but is unusable — installing WITHOUT a router exception" >&2
    ROUTER_STATE="invalid"
  else
    ROUTER_DESC=""
    ROUTER_HOST=""
    ROUTER_ADDRS=""
    ROUTER_EXCEPTIONS_JSON=""
    while IFS=$'\t' read -r kind a1 a2 a3 a4; do
      case "$kind" in
        EXC)
          ROUTER_RULES+="add rule inet armarium output meta skuid $AGENT_UID ip daddr { $a1 } tcp dport $a2 accept
"
          ROUTER_DESC+="${a2} to $a1 ($a3), "
          ROUTER_HOST="$a3"
          ROUTER_ADDRS="$a1"
          ;;
        SET) ROUTER_SHA="$a1" ;;
        JSON) ROUTER_EXCEPTIONS_JSON="$a1" ;;
      esac
    done <<< "$ROUTER_PARSED"
    ROUTER_DESC="${ROUTER_DESC%, }"
    ROUTER_STATE="$ROUTER_DESC"
  fi
fi

# Render mode installs nothing, the hosts pin included.
HOSTS_PIN="none"
if [[ -z ${ARMARIUM_NFT_RENDER:-} ]]; then
HOSTS_PIN="$("$PY" - /etc/hosts "$ROUTER_FILE" <<'PYEOF'
import json, sys

path, router_file = sys.argv[1], sys.argv[2]
pairs = []
try:
    raw = json.load(open(router_file, encoding="utf-8"))
    from app.scrape_contract import router_exceptions

    pairs = [(str(e["host"]).strip(), [str(a) for a in e["addrs"]]) for e in router_exceptions(raw)]
except Exception:
    pairs = []
BEGIN = "# >>> armarium router exception (pushed by the app; rewritten, do not edit)"
END = "# <<< armarium router exception"
try:
    lines = open(path, encoding="utf-8").read().splitlines()
except OSError as e:
    print(f"unreadable: {e}")
    raise SystemExit(0)
kept, inside = [], False
for line in lines:
    if line.strip() == BEGIN:
        inside = True
        continue
    if line.strip() == END:
        inside = False
        continue
    if not inside and not line.startswith("#") and any(host and host in line.split()[1:] for host, _ in pairs):
        continue
    if not inside:
        kept.append(line)
while kept and not kept[-1].strip():
    kept.pop()
for host, addrs in pairs:
    if host and addrs:
        kept += ["", BEGIN] + [f"{a} {host}" for a in addrs] + [END]
try:
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(kept) + "\n")
except OSError as e:
    print(f"unwritable: {e}")
    raise SystemExit(0)
print("none" if not pairs else ", ".join(f"{h} -> {', '.join(a)}" for h, a in pairs if h and a))
PYEOF
)"
fi

router_file_sha() {
  [[ -s $ROUTER_FILE ]] || return 0
  PYTHONPATH="${PYTHONPATH:-/opt/armarium}" "$PY" - "$ROUTER_FILE" <<'PYEOF' 2>/dev/null || true
import json, sys
from app.scrape_contract import router_exceptions, router_sha256_set

raw = json.load(open(sys.argv[1], encoding="utf-8"))
exceptions = router_exceptions(raw)
print(router_sha256_set(exceptions) if exceptions else "")
PYEOF
}

nft_finish() {
  local installed="${1:-}" now want r
  now="$(router_file_sha)"
  if [[ -z $installed ]]; then
    rm -f /var/lib/armarium/router-exception.*.req 2>/dev/null || true
    return 0
  fi
  want="${now:-$installed}"
  for r in /var/lib/armarium/router-exception.*.req; do
    [[ -e $r ]] || continue
    [[ "$r" == *".${want:0:12}.req" ]] || rm -f "$r" 2>/dev/null || true
  done
  if [[ -n $now && "$now" != "$installed" ]]; then
    if [[ ${ARMARIUM_NFT_PASS:-1} -lt 8 ]]; then
      echo "armarium-nft: a newer push arrived during this install, running again"
      ARMARIUM_NFT_PASS=$(( ${ARMARIUM_NFT_PASS:-1} + 1 )) exec "${BASH_SOURCE[0]}" || true
    fi
    echo "armarium-nft: still behind the pushed decision, leaving it armed for the next activation"
    return 0
  fi
  rm -f /var/lib/armarium/router-exception.*.req 2>/dev/null || true
}

if [[ ${ARMARIUM_NFT_REASON:-} == push && -n $ROUTER_SHA && -r $STATE_DIR/firewall-state.json ]]; then
  INSTALLED_SHA="$("$PY" - "$STATE_DIR/firewall-state.json" <<'PY' 2>/dev/null
import json, sys
print(json.load(open(sys.argv[1], encoding="utf-8")).get("egress", {}).get("router_sha256") or "")
PY
  )" || INSTALLED_SHA=""
  if [[ -n $INSTALLED_SHA && $INSTALLED_SHA == "$ROUTER_SHA" ]]; then
    nft_finish "$ROUTER_SHA"
    echo "armarium-nft: router exception $ROUTER_HOST already installed, nothing to do"
    exit 0
  fi
fi

RULESET="$(mktemp)"
trap 'rm -f "$RULESET"' EXIT
cat >"$RULESET" <<NFT
table inet armarium {
    counter ingress_drop {
        comment "connections refused to the guest's own listeners"
    }
    counter egress_drop {
        comment "connections the guest tried to open outside the proxy and the app"
    }
    counter private_drop {
        comment "connections the proxy asked for on an address that is this network"
    }

    chain input {
        type filter hook input priority 0; policy drop;
    }

    chain output {
        type filter hook output priority 0; policy drop;
    }
}

flush chain inet armarium input
flush chain inet armarium output

add rule inet armarium input ct state established,related accept
add rule inet armarium input iifname lo accept
add rule inet armarium input icmp type echo-request accept
# the agent dispatch listener: from the segments, never from the internet
add rule inet armarium input ip saddr $ARMARIUM_EDGE_SUBNET tcp dport $ARMARIUM_GUEST_PORT accept
add rule inet armarium input ip saddr $ARMARIUM_OPS_SUBNET tcp dport $ARMARIUM_GUEST_PORT accept
add rule inet armarium input ip saddr $ARMARIUM_OPS_SUBNET tcp dport 22 accept
add rule inet armarium input counter name ingress_drop drop

add rule inet armarium output ct state established,related accept
add rule inet armarium output oifname lo accept
# DNS only to the gateway: the proxy resolves, and nothing else may leak a lookup
add rule inet armarium output ip daddr $GATEWAY udp dport 53 accept
add rule inet armarium output ip daddr $GATEWAY tcp dport 53 accept
# the one thing the agent itself may reach: the app submit listener
add rule inet armarium output ip daddr $SUBMIT_HOST tcp dport $SUBMIT_PORT accept
# the model router, at the literal addresses the app pushed. This is above the drop because a home
# router is often a private address itself: drop first and the agents lose the model.
${ROUTER_RULES}${PRIVATE_RULES}
# your own addresses are dropped before the proxy's egress accept: that pair is the whole boundary
add rule inet armarium output ip daddr { $PRIVATE_SET } counter name private_drop drop
add rule inet armarium output meta skuid $PROXY_UID tcp dport { $EGRESS_SET } accept
add rule inet armarium output counter name egress_drop drop
NFT
if [[ -n ${ARMARIUM_NFT_RENDER:-} ]]; then
  cp "$RULESET" "$ARMARIUM_NFT_RENDER"
  echo "armarium-nft: rendered to $ARMARIUM_NFT_RENDER, installed nothing"
  exit 0
fi

mkdir -p "$STATE_DIR"
chown root:armarium "$STATE_DIR"; chmod 0750 "$STATE_DIR"
printf '%s\n' '{"active": false, "summary": "armarium-nft: the last install did not succeed"}' \
  >"$STATE_DIR/firewall-state.json"
chown root:armarium "$STATE_DIR/firewall-state.json"; chmod 0640 "$STATE_DIR/firewall-state.json"
nft --check --file "$RULESET" || { echo "armarium-nft: ruleset rejected, installing nothing" >&2; exit 1; }
nft --file "$RULESET"
chown root:armarium "$STATE_DIR"
chmod 0750 "$STATE_DIR"
RULES="$(nft -nn list table inet armarium)"
POLICY_OUT="$(printf '%s\n' "$RULES" | sed -n 's/.*hook output.*policy \([a-z]*\).*/\1/p' | sed -n '1p')"
DIRECT="$(printf '%s\n' "$RULES" | grep -E 'tcp dport' | grep -vE 'meta skuid' | grep -cE '\b(80|443)\b' || true)"
FIREWALL_STATE_DIR="$STATE_DIR" \
FIREWALL_POLICY="$POLICY_OUT" \
FIREWALL_DIRECT="$DIRECT" \
FIREWALL_PROXY_UID="$PROXY_UID" \
FIREWALL_PORTS="${EGRESS_PORTS// /,}" \
FIREWALL_GATEWAY="$GATEWAY" \
FIREWALL_APP="$SUBMIT_HOST:$SUBMIT_PORT" \
FIREWALL_ROUTER="$ROUTER_STATE" \
FIREWALL_ROUTER_SHA="$ROUTER_SHA" \
FIREWALL_ROUTER_EXCEPTIONS="$ROUTER_EXCEPTIONS_JSON" \
FIREWALL_AGENT_UID="$AGENT_UID" \
FIREWALL_HOSTS_PIN="$HOSTS_PIN" \
  "$PY" - <<'PY'
import datetime, json, os

try:
    router_exceptions = json.loads(os.environ.get("FIREWALL_ROUTER_EXCEPTIONS") or "[]")
except ValueError:
    router_exceptions = []
if not isinstance(router_exceptions, list):
    router_exceptions = []

drop = os.environ["FIREWALL_POLICY"] == "drop"
router_env = os.environ["FIREWALL_ROUTER"]
router = "" if router_env in ("", "none") else f"router {router_env}"
state = {
    "active": drop,
    "installed_utc": datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "summary": ", ".join(
        part
        for part in [
            f"output policy {os.environ['FIREWALL_POLICY'] or 'unknown'}",
            f"proxy uid {os.environ['FIREWALL_PROXY_UID']} on {os.environ['FIREWALL_PORTS']}",
            router,
            f"dns to {os.environ['FIREWALL_GATEWAY']}",
            f"submit to {os.environ['FIREWALL_APP']}",
        ]
        if part
    ),
    "egress": {
        "proxy_only": True,
        "deny_private": drop,
        "deny_direct_80_443": os.environ["FIREWALL_DIRECT"] == "0",
        "router_exception": os.environ["FIREWALL_ROUTER"],
        "router_sha256": os.environ.get("FIREWALL_ROUTER_SHA") or None,
        "router_exceptions": router_exceptions,
        "hosts_pin": os.environ.get("FIREWALL_HOSTS_PIN") or "unknown",
        "agent_uid": int(os.environ["FIREWALL_AGENT_UID"]),
        "app_exception": os.environ["FIREWALL_APP"],
        "dns_via_proxy": True,
    },
}
path = os.path.join(os.environ["FIREWALL_STATE_DIR"], "firewall-state.json")
with open(path, "w", encoding="utf-8") as fh:
    json.dump(state, fh, indent=1)
    fh.write("\n")
PY
chmod 0640 "$STATE_DIR/firewall-state.json"
chown root:armarium "$STATE_DIR/firewall-state.json"
"$PY" -m json.tool "$STATE_DIR/firewall-state.json" >/dev/null 2>&1 \
  || echo "armarium-nft: WARNING: wrote an unreadable state file at $STATE_DIR/firewall-state.json" >&2

nft_finish "$ROUTER_SHA"

echo "armarium-nft: installed (egress: proxy uid $PROXY_UID on ${EGRESS_PORTS// /}, router uid ""$AGENT_UID -> $ROUTER_STATE, submit to $SUBMIT_HOST:$SUBMIT_PORT, dns to $GATEWAY, everything else dropped)"
