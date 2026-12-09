#!/usr/bin/env bash
# Is there an ingress `allow` rule for this port/protocol (on this interface, from this network, to this
# destination — each only when named)? Reads `ufw status` on stdin; exits 0 present, 1 absent, 2 unusable
# arguments.
#
#   sudo ufw status | deploy/ufw_rule.sh --port 53 --proto udp --iface virbr0 --dest 192.168.122.1
#   sudo ufw status | deploy/ufw_rule.sh --port 8790 --proto tcp --dest 172.18.0.1 --from 172.18.0.0/16
#
# The second form is the rule the *edge* needs, and it names no interface on purpose: Traefik reaches a
# host process over whichever docker bridge it lives on, and that name is not stable, so the only honest
# scoping it has is the source network. `--iface` is therefore optional; `--dest` and `--from` are, too.
#
# `deploy/setup.sh` asks this before it adds a rule, and `app/doctor_host._rule_present` asks the same
# question when it certifies the box. Two implementations of one rule is the shape this repo keeps
# paying for, so `test/unit/test_doctor_host.py` feeds both the *same* captured output and fails if they
# disagree — which is the only reason to have two rather than making the one root script that needs this
# before the venv exists depend on the venv.
#
# Both halves have to survive ufw's two printings, and the one that used to break them both is this:
# plain `ufw status` renders an ingress rule as a bare `ALLOW`, while `ufw status verbose` and
# `numbered` render `ALLOW IN`. A matcher that required the words `allow in` therefore failed every
# ingress rule in the plain output — and passed the fixtures it was written against, because those had
# been copied out of `numbered`. Measured 2026-12-09 on a box with both armarium rules installed:
#
#   192.168.122.1 8791/tcp on virbr0 ALLOW       192.168.122.0/24   # armarium: scraper VM submits home
#   Anywhere                        ALLOW FWD   Anywhere on virbr0
#
# `ALLOW FWD` is never an answer here. It is the `route allow` rule — FORWARD, delivered nowhere near
# the host — which is the wrong rule for guest DNS and the submit port, and has been printed in this
# fleet's own runbooks as the right one.
set -uo pipefail

port="" proto="" iface="" dest="" from=""
while [ $# -gt 0 ]; do
  case "$1" in
    --port) port="${2:?--port needs a value}"; shift 2 ;;
    --proto) proto="${2:?--proto needs a value}"; shift 2 ;;
    --iface) iface="${2:?--iface needs a value}"; shift 2 ;;
    --dest) dest="${2:?--dest needs a value}"; shift 2 ;;
    --from) from="${2:?--from needs a value}"; shift 2 ;;
    *) echo "unknown argument: $1 (try --port --proto [--iface] [--dest] [--from])" >&2; exit 2 ;;
  esac
done
if [ -z "$port" ] || [ -z "$proto" ]; then
  echo "usage: ufw status | $0 --port <n> --proto <tcp|udp> [--iface <iface>] [--dest <address>] [--from <network>]" >&2
  exit 2
fi
case "$port" in (*[!0-9]*) echo "--port must be a number, not '$port'" >&2; exit 2 ;; esac
case "$proto" in (tcp | udp) ;; (*) echo "--proto must be tcp or udp, not '$proto'" >&2; exit 2 ;; esac

awk -v port="$port" -v proto="$proto" -v iface="$iface" -v dest="$dest" -v from="$from" '
{
  line = tolower($0)
  sub(/#.*/, "", line)                    # a rule comment is prose somebody typed, not a match
  if (line !~ /(^|[^a-z])allow([^a-z]|$)/) next
  if (line ~ /allow[[:space:]]+(fwd|out|forward)([^a-z]|$)/) next
  split(line, cols, /allow/)              # the To column is everything before the action
  # the rule has to be scoped to the bridge the guest is on, as a whole word: `br0` is a substring of
  # `virbr0`, and a matcher that ignores the boundary answers "yes" about an interface that does not exist.
  # An interface is a requirement only when one was named: the edge rule has none to name.
  if (iface != "" && line !~ ("(^|[^a-z0-9])" iface "([^a-z0-9]|$)")) next
  if (dest != "" && index(line, dest) == 0) next
  # the source is matched in the From column, as a whole field — a rule admitting 172.17.0.0/16 is not a
  # rule admitting 172.18.0.0/16, and the whole point of asking is to tell those two apart
  if (from != "" && cols[2] !~ ("(^|[[:space:],])" from "([[:space:],]|$)")) next
  # a bare port is both protocols, `53/tcp` is one of them, and `1053` is not `53`
  if (cols[1] ~ ("(^|[^0-9])" port "(/" proto "|/any)?([^0-9]|$)")) { found = 1; exit }
}
END { if (found) exit 0; exit 1 }
'
