#!/usr/bin/env bash
# Read-only survey of a host, in the facts this deploy actually depends on. Nothing is created, changed,
# installed or restarted; lines that need root print the command instead of guessing. Run it on the server
# and paste the whole thing back — every one of these is a place where an assumption in RUNBOOK.md or a
# default in setup.sh can be wrong quietly (a guest with no DNS, a store on a 12 GB root, a submit port
# already taken, an image built for the wrong sizing).
#
#   ./deploy/survey.sh            # on the server, as your normal user
#   sudo -A ./deploy/survey.sh    # same, plus the ufw/libvirt lines that need root
set -uo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
[ -f "$REPO/.env" ] && { set -a; . "$REPO/.env"; set +a; }
sec() { printf '\n== %s\n' "$1"; }
kv()  { printf '%-30s %s\n' "$1" "${2:-<none>}"; }
cmd() { local l="$1"; shift; printf '%-30s %s\n' "$l" "$("$@" 2>/dev/null || echo '<failed>')"; }

sec "host"
kv "hostname" "$(hostname 2>/dev/null)"
kv "os" "$(awk -F= '/^PRETTY_NAME=/{gsub(/"/,"",$2);print $2}' /etc/os-release)"
kv "kernel" "$(uname -r)"
kv "arch" "$(uname -m)"
kv "package manager" "$(command -v pacman || echo 'NO pacman')"
kv "uptime" "$(uptime -p 2>/dev/null)"

sec "virtualisation (the scraper VM cannot exist without these)"
kv "virt flags" "$(grep -c -m1 -E 'vmx|svm' /proc/cpuinfo 2>/dev/null | sed 's/^0$/NONE in first block/')"
kv "/dev/kvm" "$(ls -l /dev/kvm 2>/dev/null | awk '{print $1, $3, $4}')"
kv "kvm modules" "$(lsmod | awk '/^kvm/{printf "%s ", $1}')"
kv "qemu-system" "$(command -v qemu-system-x86_64 || echo MISSING)"
kv "qemu-img" "$(command -v qemu-img || echo MISSING)"
kv "virsh" "$(command -v virsh || echo MISSING)"
kv "libvirtd unit" "$(systemctl is-active libvirtd 2>/dev/null)"
kv "libvirtd enabled" "$(systemctl is-enabled libvirtd 2>/dev/null)"
kv "nproc / mem" "$(nproc) cpu, $(awk '/MemTotal/{printf "%.0f GB", $2/1048576}' /proc/meminfo)"

sec "libvirt default network (this is the guest's DNS; Arch ships it off)"
if command -v virsh >/dev/null; then
  kv "net-list" "$(virsh net-list --all 2>/dev/null | tr -s ' ' | tr '\n' '|')"
  kv "default active" "$(virsh net-info default 2>/dev/null | awk -F': *' '/^Active/{print $2}')"
  kv "default autostart" "$(virsh net-info default 2>/dev/null | awk -F': *' '/^Autostart/{print $2}')"
  kv "virbr0 address" "$(virsh net-dumpxml default 2>/dev/null | sed -n 's:.*<ip address="\([^"]*\)".*:\1:p' | head -1)"
  kv "domains" "$(virsh list --all 2>/dev/null | awk 'NR>2 && NF{printf "%s(%s) ", $2, $3}')"
  kv "guest image" "$(ls -1t "$REPO"/deploy/guest/images/*.qcow2 2>/dev/null | head -1)"
else
  kv "virsh" "not installed: nothing to read"
fi

sec "state volumes (the store is forever; adapters must survive a reboot)"
for v in ARMARIUM_DB ARMARIUM_STORE ARMARIUM_ADAPTER_DIR; do
  d="${!v:-}"
  if [ -z "$d" ]; then kv "$v" "UNSET in .env"; else
    kv "$v" "$d"
    kv "  filesystem" "$(df -hT "$d" 2>/dev/null | awk 'NR==2{print $2" "$6" free "$4" mounted on "$7}')"
    kv "  writable" "$([ -w "$d" ] && echo yes || echo 'NO (or missing)')"
  fi
done
kv "root free" "$(df -hT / | awk 'NR==2{print $4" of "$2}')"

sec "firewall"
kv "ufw present" "$(command -v ufw || echo MISSING)"
kv "ufw active" "$(ufw status 2>/dev/null | head -1)"
kv "forward policy" "$(awk -F= '/DEFAULT_FORWARD_POLICY/{print $2}' /etc/default/ufw 2>/dev/null || echo 'read needs root')"
if ufw status numbered 2>/dev/null | grep -qiE '53|SUBMIT'; then
  kv "guest rules seen" "$(ufw status numbered 2>/dev/null | grep -iE '53|ALLOW IN.*virbr0' | tr '\n' '|')"
else
  kv "guest rules seen" "none readable (needs sudo, or they were never added)"
fi
kv "route-allow trap" "$(ufw status 2>/dev/null | grep -c 'ALLOW FWD') ALLOW FWD lines (these match nothing for host-delivered traffic)"

sec "the edge, and what the panel already owns here"
kv "docker" "$(command -v docker || echo 'no docker: is Portcullis even on this host?')"
kv "docker networks" "$(docker network ls --format '{{.Name}}' 2>/dev/null | tr '\n' ' ')"
for p in /opt/panel /opt/armarium-repo /opt/servitor-repo "$REPO"; do
  kv "$p" "$([ -d "$p" ] && echo present || echo absent)"
done
kv "this checkout" "$REPO"
kv "armarium systemd unit" "$(systemctl list-unit-files 'armarium*' 2>/dev/null | awk 'NR>1 && NF{printf "%s(%s) ", $1, $2}')"
kv "traefik dynamic dir" "$(ls -1 /opt/panel/compose/traefik/dynamic 2>/dev/null | tr '\n' ' ')"

sec "ports and the app itself"
for v in ARMARIUM_PORT ARMARIUM_SUBMIT_PORT ARMARIUM_GUEST_PORT; do
  p="${!v:-}"
  [ -z "$p" ] && { kv "$v" "UNSET in .env"; continue; }
  kv "$v" "$p -> $(ss -ltn 2>/dev/null | awk -v p=":$p" '$4 ~ p"$"{print "LISTENING"; f=1} END{if(!f)print "free"}')"
done
kv "python" "$(python3 --version 2>&1)"
kv "venv in checkout" "$([ -x "$REPO/.venv/bin/python" ] && echo yes || echo 'no: run make venv')"
kv "edge key set" "$([ -n "${ARMARIUM_EDGE_KEY:-}" ] && echo 'yes (loopback-only rule lifted)' || echo 'no -> app binds loopback only')"
kv "router base" "${ARMARIUM_ROUTER_BASE_URL:-unset (provider settings in the DB win)}"
kv "edge probe" "$(curl -fsS -m 3 "http://${ARMARIUM_BIND:-127.0.0.1}:${ARMARIUM_PORT:-0}/healthz" -o /dev/null -w '%{http_code}' 2>/dev/null || echo 'no answer')"

sec "what this repo's own doctor says from this host"
if [ -x "$REPO/.venv/bin/python" ]; then
  ( cd "$REPO" && ./deploy/doctor.sh 2>&1 | tail -14 )
else
  kv "doctor" "no venv: run make venv, then deploy/doctor.sh"
fi
