#!/usr/bin/env bash
set -u

out() { printf '%s\n' "$*"; }

env_file=/etc/armarium/guest.env
env_get() {
  python3 -c '
import re, sys
try:
    for line in open(sys.argv[2], encoding="utf-8"):
        m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line.strip())
        if m and m.group(1) == sys.argv[1]:
            print(m.group(2).strip().strip(chr(34)).strip(chr(39)))
            break
except OSError:
    pass' "$1" "$env_file"
}

sleep 5

out ""
out "=== armarium-guest boot report ==========================================="
out "kernel    : $(uname -r)"
out "date      : $(date -u +%FT%TZ)"
out ""
out "--- addresses"
ip -brief addr show || out "    (ip: unavailable)"
out "--- routes"
ip route show || out "    (ip: unavailable)"
out "--- systemd-networkd"
networkctl --no-pager || out "    (networkctl: unavailable)"
out "--- units"
for u in systemd-networkd armarium-nft armarium-proxy armarium-agent; do
  out "    $u: $(systemctl is-active "$u" 2>&1), enabled: $(systemctl is-enabled "$u" 2>&1)"
done
if systemctl --failed --no-pager --no-legend 2>/dev/null | grep -q .; then
  out "--- FAILED UNITS"
  systemctl --failed --no-pager
fi
out "--- egress firewall"
if nft list table inet armarium >/dev/null 2>&1; then
  nft list table inet armarium | grep -E 'counter|policy|skuid|daddr|saddr' | sed 's/^/    /'
else
  out "    NO TABLE inet armarium: this guest has no egress confinement."
fi
out "--- allowlist the app last pushed"
conf=/var/lib/armarium/proxy-allowlist.json
if [[ -r $conf ]]; then
  python3 -c '
import json, sys
try:
    c = json.load(open(sys.argv[1], encoding="utf-8"))
    d = c.get("domains") or []
    print(f"    {len(d)} domain(s), sha {c.get(chr(34)+chr(34)) if False else (c.get(chr(115)+chr(104)+chr(97)+chr(50)+chr(53)+chr(54)) or chr(45))}")
    print(f"    domains: {\", \".join(d) if d else chr(45)}")
except Exception as e:
    print(f"    unreadable: {type(e).__name__}: {e}")' "$conf"
else
  out "    (no $conf: the app has never pushed a list)"
fi
out "--- agent, answering itself"
port="$(env_get ARMARIUM_GUEST_PORT)"
token="$(env_get ARMARIUM_SUBMIT_TOKEN)"
if [[ -z $token ]]; then
  out "    ARMARIUM_SUBMIT_TOKEN is empty in $env_file: every dispatch will be refused"
elif [[ -z $port ]]; then
  out "    ARMARIUM_GUEST_PORT is unset in $env_file: not probing"
else
  curl -m 5 -sS -H "Authorization: Bearer $token" "http://127.0.0.1:$port/guest/healthz" \
    || out "    the agent is not answering on :$port"
  out ""
fi
out "========================================================================"
out ""
