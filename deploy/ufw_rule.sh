#!/usr/bin/env bash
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
  if (iface != "" && line !~ ("(^|[^a-z0-9])" iface "([^a-z0-9]|$)")) next
  if (dest != "" && index(line, dest) == 0) next
  if (from != "" && cols[2] !~ ("(^|[[:space:],])" from "([[:space:],]|$)")) next
  if (cols[1] ~ ("(^|[^0-9])" port "(/" proto "|/any)?([^0-9]|$)")) { found = 1; exit }
}
END { if (found) exit 0; exit 1 }
'
