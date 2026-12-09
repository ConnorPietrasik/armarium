#!/usr/bin/env bash
# The scraper VM's own egress confinement. Loaded by armarium-nft.service.
#
# The rule this implements is the one the design insists on: reachability is not a gate.
# The proxy is the only thing in the guest allowed to open a connection to the internet,
# and the allowlist file is what decides which names it may resolve. Everything else --
# a stray curl by root, a package script, a compromise of the agent -- gets dropped, which
# is why the output policy is drop and the allow is by *owner*, not by destination: a
# destination allowlist that contained "every novel site" would be no confinement at all.
#
# Everything comes from /etc/armarium/guest.env. No addresses live in this file.
set -euo pipefail

# Overridable so the ruleset can be rendered and checked from another file — a firewall script
# you cannot ask "what would you install?" without root and a booted guest is a script you test
# by breaking a guest.
ENV_FILE="${ARMARIUM_NFT_ENV:-/etc/armarium/guest.env}"
[[ -r $ENV_FILE ]] || { echo "armarium-nft: missing $ENV_FILE" >&2; exit 1; }
# Literal parse, never `source`. A value in this file is allowed to contain `$(...)`, a backtick or
# a space, because nothing is meant to interpret it: the app parses it line by line, `make` splits
# each line on the first `=`, and systemd and docker compose read the same bytes. A shell that
# sources the file instead runs whatever a secret happens to say — as root, in the guest's case.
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

GATEWAY="${ARMARIUM_EDGE_GATEWAY:-${ARMARIUM_OPS_SUBNET%%.*.*.*}.1}"
PROXY_PORT="${ARMARIUM_GUEST_PROXY##*:}"
PROXY_UID="$(id -u armarium-proxy)"

# The ports this process may open to the internet. Production is 80 and 443 and nothing
# else. It is a variable rather than a constant for two honest reasons: a novel site that
# lives on an odd port needs it named here instead of a hole punched by hand at 2am, and a
# local end-to-end test (a fixture site on the lab network, deploy/guest/local-loop.sh)
# needs the same knob. Numbers only — nft matches ports, and a name in this list is a typo
# that silently drops all egress, so anything else stops the install.
EGRESS_PORTS="${ARMARIUM_EGRESS_PORTS:-80 443}"
case "${EGRESS_PORTS//[, 0-9]/}" in
  "") ;;
  *) echo "armarium-nft: ARMARIUM_EGRESS_PORTS must be numbers and spaces, got: $EGRESS_PORTS" >&2
     exit 1 ;;
esac
EGRESS_SET="$(printf '%s' "$EGRESS_PORTS" | tr -s ' ,' ',' | sed 's/^,//; s/,$//')"
# where finished scrapes go back to: the app's unrouted submit listener, by address and
# port and nothing else. Hostnames are not used here on purpose: this is the one
# outbound destination we must name, and a name is resolved by someone.
SUBMIT_HOST="${ARMARIUM_SUBMIT_HOST:?ARMARIUM_SUBMIT_HOST (the app address, for /machine/*)}"
: "${ARMARIUM_SUBMIT_PORT:?ARMARIUM_SUBMIT_PORT (the app submit listener port)}"
SUBMIT_PORT="$ARMARIUM_SUBMIT_PORT"
AGENT_UID="$(id -u armarium)"

# The translation agents run in this box, and they talk to one HTTPS endpoint: the model
# router. That is an exception to "only the proxy leaves", so it is named, narrow and pushed
# by the app rather than baked in — the router's address is a setting in the app's database.
# The file arrives as JSON with literal IPv4 addresses (the app resolves; this box does not
# get to decide its own firewall with a resolver's help, for the same reason the submit
# listener is named by address). Absent means no exception, which is reported as "none" and
# is what the doctor says out loud.
STATE_DIR="${ARMARIUM_GUEST_FIREWALL_STATE:-/run/armarium}"
ROUTER_FILE="${ARMARIUM_ROUTER_EXCEPTION:-/var/lib/armarium/router-exception.json}"
ROUTER_STATE="none"
ROUTER_RULE=""
ROUTER_DESC=""
ROUTER_SHA=""
if [[ -s $ROUTER_FILE ]]; then
  if ! ROUTER_PARSED="$(PYTHONPATH=/opt/armarium /usr/bin/python - "$ROUTER_FILE" <<'PY'
import ipaddress, json, sys
from app.scrape_contract import router_sha256

raw = json.load(open(sys.argv[1], encoding="utf-8"))
addrs = [str(ipaddress.ip_address(a)) for a in raw.get("addrs") or []]
port = int(raw.get("port") or 443)
if not addrs:
    raise SystemExit("no addresses")
if not 0 < port < 65536:
    raise SystemExit("port out of range")
if not str(raw.get("host") or "").strip():
    raise SystemExit("no host named")
# The digest comes from `app.scrape_contract.router_sha256`, the same function the app's doctor
# uses to ask "does the guest hold my provider?". Two formulas here would mean the answer
# depends on who is asking, which is the allowlist-drift bug in a different costume.
print(",".join(addrs), port, str(raw["host"]).strip(), router_sha256(raw.get("host"), addrs, port), sep="\t")
PY
  )"; then
    echo "armarium-nft: $ROUTER_FILE exists but is unusable — installing WITHOUT a router exception" >&2
    ROUTER_STATE="invalid"
  else
    ROUTER_ADDRS="$(printf '%s' "$ROUTER_PARSED" | cut -f1)"
    ROUTER_PORT="$(printf '%s' "$ROUTER_PARSED" | cut -f2)"
    ROUTER_HOST="$(printf '%s' "$ROUTER_PARSED" | cut -f3)"
    ROUTER_SHA="$(printf '%s' "$ROUTER_PARSED" | cut -f4)"
    # the model router, for the agent's uid and this port only. What a translation agent needs
    # in order to answer at all, and nothing else in the box can use it.
    ROUTER_RULE="add rule inet armarium output meta skuid $AGENT_UID ip daddr { $ROUTER_ADDRS } tcp dport $ROUTER_PORT accept"
    ROUTER_DESC="$ROUTER_PORT to $ROUTER_ADDRS ($ROUTER_HOST)"
    ROUTER_STATE="$ROUTER_DESC"
  fi
fi

# Pin the router's *name* to the addresses the app pushed, in this box's own resolver.
#
# The firewall is address-pinned because the app resolves; the agent inside this box does not
# have the app's /etc/hosts. `pi` resolves the base URL itself, so on a router whose name only
# exists in some other machine's hosts file — which is exactly what a self-hosted router behind
# a private DNS is — the agent gets "Request timed out" with zero tokens used while the firewall
# rule for the right address sits there installed and unused. Two answers to "where is the
# router" is one too many: after this, the name the agent resolves and the address the firewall
# opened cannot disagree, because they come from the same push.
#
# Not a permission. /etc/hosts opens nothing that nftables has not already opened, the agent
# cannot write this file, and the block is rewritten wholesale from the pushed exception rather
# than appended to.
HOSTS_PIN="$(/usr/bin/python - /etc/hosts "${ROUTER_HOST:-}" "${ROUTER_ADDRS:-}" <<'PY'
import sys

path, host = sys.argv[1], sys.argv[2].strip()
addrs = [a for a in sys.argv[3].split(",") if a.strip()]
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
    # A stale unmarked line for the same name would win the lookup, so it goes too.
    if not inside and not (host and not line.startswith("#") and host in line.split()[1:]):
        kept.append(line)
while kept and not kept[-1].strip():
    kept.pop()
if host and addrs:
    kept += ["", BEGIN] + [f"{a} {host}" for a in addrs] + [END]
try:
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(kept) + "\n")
except OSError as e:
    print(f"unwritable: {e}")
    raise SystemExit(0)
print("none" if not (host and addrs) else f"{host} -> {', '.join(addrs)}")
PY
)"

# Idempotent by digest. A path unit fires on every event in the watched directory, and one push
# of a router exception used to start this unit five times in a second until systemd answered
# "start request repeated too quickly" and *both* the reload unit and the path unit went into
# failed state — after which every later push was ignored for the rest of the boot, silently.
# So: if the decision in the file is the decision already installed, there is nothing to do, and
# the reload requests are consumed as satisfied rather than re-run. Only for a push: the boot-time
# install must never skip, whatever a stale /run might claim.
#
# `nft_finish` is what consumes a request, and every exit from this unit goes through it rather than
# a bare `rm` of the request glob. Why it exists is in its own comment.
router_file_sha() {
  # The digest of the decision on disk *right now*, or empty when there is none. The same formula the
  # app and the doctor use (`app.scrape_contract.router_sha256`): two formulas would mean "is this box
  # current?" depends on who is asking, which is the allowlist-drift bug in a different costume.
  [[ -s $ROUTER_FILE ]] || return 0
  PYTHONPATH=/opt/armarium /usr/bin/python - "$ROUTER_FILE" <<'PY' 2>/dev/null || true
import ipaddress, json, sys
from app.scrape_contract import router_sha256

raw = json.load(open(sys.argv[1], encoding="utf-8"))
addrs = [str(ipaddress.ip_address(a)) for a in raw.get("addrs") or []]
print(router_sha256(raw.get("host"), addrs, int(raw.get("port") or 443)) if addrs else "")
PY
}

nft_finish() {
  # $1: the digest this pass installed ("" when there was no decision to install at all).
  local installed="${1:-}" now want r
  now="$(router_file_sha)"
  if [[ -z $installed ]]; then
    # Nothing to honour at all (no file, or an unreadable one): disarm. A request this box can never
    # satisfy would re-arm the path unit forever, and a unit started too often is the failure that
    # used to leave every later push ignored for the rest of the boot.
    rm -f /var/lib/armarium/router-exception.*.req 2>/dev/null || true
    return 0
  fi
  # A request only still means something if it names the decision just installed or the decision now
  # on disk. Anything older describes a decision this box has already been told to forget.
  want="${now:-$installed}"
  for r in /var/lib/armarium/router-exception.*.req; do
    [[ -e $r ]] || continue
    [[ "$r" == *".${want:0:12}.req" ]] || rm -f "$r" 2>/dev/null || true
  done
  if [[ -n $now && "$now" != "$installed" ]]; then
    # The file changed while this pass was installing, so this pass is behind. Run again while there is
    # budget; when there is none, LEAVE the request armed instead of deleting it: `PathExistsGlob=`
    # true re-arms `armarium-nft.path`, so a later activation catches up. What this replaces deleted
    # every request unconditionally, which is how a guest ended up with the firewall open to the
    # *previous* router and nothing left that intended to fix it — measured on a live guest on
    # 2026-12-09: two of four pushes lost, permanently, until the unit was restarted by hand.
    if [[ ${ARMARIUM_NFT_PASS:-1} -lt 8 ]]; then
      echo "armarium-nft: a newer push arrived during this install, running again"
      ARMARIUM_NFT_PASS=$(( ${ARMARIUM_NFT_PASS:-1} + 1 )) exec "${BASH_SOURCE[0]}" || true
    fi
    echo "armarium-nft: still behind the pushed decision, leaving it armed for the next activation"
    return 0
  fi
  # Caught up: make the watched glob false again, so the next push is a fresh transition rather than a
  # condition that has been true since boot.
  rm -f /var/lib/armarium/router-exception.*.req 2>/dev/null || true
}

if [[ ${ARMARIUM_NFT_REASON:-} == push && -n $ROUTER_SHA && -r $STATE_DIR/firewall-state.json ]]; then
  INSTALLED_SHA="$(/usr/bin/python - "$STATE_DIR/firewall-state.json" <<'PY' 2>/dev/null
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

# One batch, so a reload is atomic. The table and both chains are *declared* with the drop
# policy and no rules, then flushed, then filled with `add rule` lines — all in a single file,
# which nft applies as one transaction. Three things this shape is for and one it replaces:
#
#   - a reload never sits between "old rules gone" and "new rules in", which is when the policy
#     would be the kernel's default ACCEPT and the box is exactly as confined as a laptop in a
#     cafe. The router exception arrives minutes after boot, so this is not theoretical.
#   - `flush chain` is not valid inside a `table { }` block. A first attempt here put it there,
#     `--check` rejected the file, and because the previous version had pre-created the chains
#     at policy drop, the guest booted with a black-hole firewall: it answered nothing, and the
#     only log of that was one line on a serial console nobody was watching. So there are no
#     pre-created chains any more — if this batch is rejected, nothing at all changes, which is
#     the failure mode that can be survived.
#   - the rules are idempotent across reloads: flush then add, never add on top of add.
#
# `ip` before `tcp`, verdicts last, and named counters declared as objects with their comments
# (`counter comment "x" drop` is a syntax error). The check runs before the install and the
# failure is loud: a ruleset that fails to load means the guest has NO confinement.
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
# ssh from the ops segment only. Without it the guest is unreachable the moment its own
# firewall loads, and a box you cannot get into when it misbehaves is not an operational
# system, it is a liability. The internet still cannot reach it: this is the ops segment,
# which is a wire and a route away from the internet.
add rule inet armarium input ip saddr $ARMARIUM_OPS_SUBNET tcp dport 22 accept
add rule inet armarium input counter name ingress_drop drop

add rule inet armarium output ct state established,related accept
add rule inet armarium output oifname lo accept
# DNS only to the gateway: the proxy resolves, and nothing else may leak a lookup
add rule inet armarium output ip daddr $GATEWAY udp dport 53 accept
add rule inet armarium output ip daddr $GATEWAY tcp dport 53 accept
# the one thing the agent itself may reach: the app submit listener
add rule inet armarium output ip daddr $SUBMIT_HOST tcp dport $SUBMIT_PORT accept
# everything else that leaves is the proxy's, on web ports only
add rule inet armarium output meta skuid $PROXY_UID tcp dport { $EGRESS_SET } accept
${ROUTER_RULE}
add rule inet armarium output counter name egress_drop drop
NFT
if [[ -n ${ARMARIUM_NFT_RENDER:-} ]]; then
  # Rendered, not installed: `ARMARIUM_NFT_RENDER=/tmp/x.nft ./armarium-nftables.sh` and then
  # `ip netns exec somewhere nft --check --file /tmp/x.nft` is how a ruleset gets reviewed
  # before it is the thing standing between a hostile workload and the internet.
  cp "$RULESET" "$ARMARIUM_NFT_RENDER"
  echo "armarium-nft: rendered to $ARMARIUM_NFT_RENDER, installed nothing"
  exit 0
fi

# Write the "not installed" state *first*. /run survives a unit that fails, and the agent reads
# whatever is there: without this, an install that failed this boot would still be reported from
# last boot's success, which is the same lie the allowlist digest used to tell.
mkdir -p "$STATE_DIR"
chown root:armarium "$STATE_DIR"; chmod 0750 "$STATE_DIR"
printf '%s\n' '{"active": false, "summary": "armarium-nft: the last install did not succeed"}' \
  >"$STATE_DIR/firewall-state.json"
chown root:armarium "$STATE_DIR/firewall-state.json"; chmod 0640 "$STATE_DIR/firewall-state.json"
nft --check --file "$RULESET" || { echo "armarium-nft: ruleset rejected, installing nothing" >&2; exit 1; }
nft --file "$RULESET"
# Record what was installed, for the agent to report. The agent's user cannot read the
# ruleset (an unprivileged process having no view of the firewall is part of the point), so
# this script — which does have the privilege — writes the answer down. /run, not
# /var/lib/armarium: this is the state of *this boot's* kernel, and it must exist before the
# network is up, which is when the agent starts asking about it.
# group armarium on the directory *and* the file: the agent's user has to traverse it to read
# it, and a 0750 root-owned directory produced exactly the earlier failure this whole file is
# about — a component of the system unable to see the thing it is supposed to report, with
# everything upstream of it reporting a benign number.
chown root:armarium "$STATE_DIR"
chmod 0750 "$STATE_DIR"
RULES="$(nft -nn list table inet armarium)"
# `sed -n '1p'`, not `head -1`: this file is `set -euo pipefail`, so `head` closing the pipe early
# kills its writer with SIGPIPE, which makes the *pipeline* failed — and an assignment takes its
# command substitution's status, so `set -e` would end the firewall installer right here: no ruleset
# installed, and the unit still reporting success. `sed -n '1p'` reads everything and never exits early.
POLICY_OUT="$(printf '%s\n' "$RULES" | sed -n 's/.*hook output.*policy \([a-z]*\).*/\1/p' | sed -n '1p')"
# An allowance on 80/443 that is not tied to the proxy's uid would be a hole in the whole
# design, so it is reported rather than assumed away.
DIRECT="$(printf '%s\n' "$RULES" | grep -E 'tcp dport' | grep -vE 'meta skuid' | grep -cE '\b(80|443)\b' || true)"
# Written by python, not by a heredoc: hand-written JSON in a shell script has no syntax
# error until something tries to read it, and the first reader is the health endpoint, which
# reported "the firewall never installed" for a summary string that had been wrapped across
# two lines. The values are passed in the environment, so nothing here is interpolated into
# code.
FIREWALL_STATE_DIR="$STATE_DIR" \
FIREWALL_POLICY="$POLICY_OUT" \
FIREWALL_DIRECT="$DIRECT" \
FIREWALL_PROXY_UID="$PROXY_UID" \
FIREWALL_PORTS="${EGRESS_PORTS// /,}" \
FIREWALL_GATEWAY="$GATEWAY" \
FIREWALL_APP="$SUBMIT_HOST:$SUBMIT_PORT" \
FIREWALL_ROUTER="$ROUTER_STATE" \
FIREWALL_ROUTER_SHA="$ROUTER_SHA" \
FIREWALL_AGENT_UID="$AGENT_UID" \
FIREWALL_HOSTS_PIN="$HOSTS_PIN" \
  /usr/bin/python - <<'PY'
import datetime, json, os

drop = os.environ["FIREWALL_POLICY"] == "drop"
router_env = os.environ["FIREWALL_ROUTER"]
# A walrus expression here is a SyntaxError ("assignment expression cannot be used in a
# comprehension iterable expression") and this script is embedded in a shell heredoc, so nothing
# would have said so until a guest tried to install a firewall at 2am and exited 1.
router = "" if router_env in ("", "none") else f"router {router_env}"
state = {
    "active": drop,
    "installed_utc": datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "summary": ", ".join(
        part
        for part in [
            f"output policy {os.environ['FIREWALL_POLICY'] or 'unknown'}",
            f"proxy uid {os.environ['FIREWALL_PROXY_UID']} on {os.environ['FIREWALL_PORTS']}",
            # The thing an operator actually asks first: can an agent in this box reach the model?
            router,
            f"dns to {os.environ['FIREWALL_GATEWAY']}",
            f"submit to {os.environ['FIREWALL_APP']}",
        ]
        if part
    ),
    "egress": {
        # proxy_only is a property of the rule above (the only internet allowance is tied to
        # the proxy's uid), and deny_direct_80_443 is read off the installed ruleset rather
        # than asserted. deny_private is the default-drop policy itself: nothing outside the
        # four allowances above goes anywhere, private addresses included.
        "proxy_only": True,
        "deny_private": drop,
        "deny_direct_80_443": os.environ["FIREWALL_DIRECT"] == "0",
        "router_exception": os.environ["FIREWALL_ROUTER"],
        # So the app compares a digest instead of parsing the sentence above.
        "router_sha256": os.environ.get("FIREWALL_ROUTER_SHA") or None,
        # What this box's resolver answers for the router's name. When an agent cannot reach the
        # model and the firewall says it may, this is the line to read first.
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
# say so if the report is unreadable: the rules are installed (that is what this unit is
# for), but the doctor's answer about them would be a lie, and a lie is worse than a warning
/usr/bin/python -m json.tool "$STATE_DIR/firewall-state.json" >/dev/null 2>&1 \
  || echo "armarium-nft: WARNING: wrote an unreadable state file at $STATE_DIR/firewall-state.json" >&2

# Consume the reload requests, and only the ones this pass can honour.
#
# `armarium-nft.path` watches a glob of these, and the agent leaves one per distinct router
# exception (named for its digest) because systemd's PathChanged= watches a file's inode and a
# replaced file stops being watched. Deleting the one just installed is what makes the glob go
# false again, so the next push is a fresh transition instead of a condition true since boot.
#
# What must never be deleted is a request for a digest this pass did not install. This unit reads
# `router-exception.json` once, near the top; a push that lands while the install is in flight
# writes a newer file and its own request, and the bare `rm -f …*.req` this line replaces deleted
# *that* request too. Measured on a live guest on 2026-12-09: push router A, then router B a fifth of
# a second later, and the ruleset kept A while the file said B — permanently, because the app has
# no reason to push a decision it believes is installed. The box then runs with a firewall hole open
# to the *previous* router and closed to the current one: every model call times out, and the only
# thing that says so is a digest comparison this repo did not have until the same day.
nft_finish "$ROUTER_SHA"

echo "armarium-nft: installed (egress: proxy uid $PROXY_UID on ${EGRESS_PORTS// /}, router uid ""$AGENT_UID -> $ROUTER_STATE, submit to $SUBMIT_HOST:$SUBMIT_PORT, dns to $GATEWAY, everything else dropped)"
