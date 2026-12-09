#!/usr/bin/env bash
# armarium survey — read-only facts about a host, in the shape Armarium's deploy depends on.
#
# SELF-CONTAINED ON PURPOSE: one file, no repo, no .env, no venv, no root required. Copy it over alone
# (`scp deploy/survey.sh server:`), run it, paste the whole output back. It is the pre-flight for a box
# that has nothing installed yet, so every section degrades to a line saying what it could not read
# instead of failing — a survey that aborts on the first missing thing is a survey that tells you nothing
# about the eleven things after it.
#
#   sudo ./survey.sh                 one command, everything readable
#   ./survey.sh                      works without root too: it re-runs itself under sudo when it can,
#                                    and marks the handful of lines it could not read
#
# Nothing is created, changed, installed, enabled or restarted, and it reads the same facts as any user —
# root only widens what the kernel, libvirt and ufw will disclose. One run, one paste.
set -uo pipefail

ROUTER=""
for a in "$@"; do case "$a" in
  --router) ;;                                  # value consumed on the next pass below
  -h|--help) sed -n '2,16p' "$0"; exit 0 ;;
esac; done
case "${1:-}" in --router) ROUTER="${2:-}" ;; esac

# Elevate when it can, because the interesting lines — ufw's actual ruleset, DEFAULT_FORWARD_POLICY,
# libvirt's domain and network state, which process holds a port — are root-read, and a survey that
# prints "unreadable without root" six times is the same survey run twice. Interactive sudo is only
# attempted on a TTY: piped through ssh with no terminal, a password prompt is a hang, so there it is
# `-n` or nothing, and the lines say which happened.
if [ "$(id -u)" != 0 ] && [ "${ARMARIUM_SURVEY_ROOT:-}" != "1" ] && command -v sudo >/dev/null 2>&1; then
  if [ -t 0 ]; then sudo -v && exec sudo ARMARIUM_SURVEY_ROOT=1 "$0" "$@"
  elif sudo -n true 2>/dev/null; then exec sudo -n ARMARIUM_SURVEY_ROOT=1 "$0" "$@"; fi
  echo "note: continuing unprivileged — ufw rules, the forward policy and libvirt state will be marked unreadable."
fi

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." 2>/dev/null && pwd || true)"
ENV_FILE=""
for c in "$REPO/.env" "/opt/armarium-repo/.env" "$PWD/.env"; do
  # Only a file that actually carries Armarium settings. The first real run happened to sit in the panel's
  # checkout, sourced the panel's .env, and printed it as the app's settings file — harmless only because
  # that file had no ARMARIUM_ names in it, which is not a fact about .env files in general.
  [ -n "$c" ] && [ -f "$c" ] && grep -q '^ARMARIUM_' "$c" 2>/dev/null && { ENV_FILE="$c"; break; }
done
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

if [ -n "$ENV_FILE" ]; then load_env "$ENV_FILE"; fi
# The router is a setting, not a fact about the box: before the install there is nothing to read it from,
# and asking for an argument that the answer might contradict is how a survey becomes a test of the survey.
[ -n "$ROUTER" ] || ROUTER="${ARMARIUM_ROUTER_BASE_URL:-}"

sec() { printf '\n== %s\n' "$1"; }
kv()  { printf '%-28s %s\n' "$1" "${2:-<none>}"; }
has() { command -v "$1" >/dev/null 2>&1 && echo "yes ($(command -v "$1"))" || echo "MISSING"; }

printf '== survey\n'
kv "run at" "$(date -Is)"
kv "as user" "$(id -un) (uid $(id -u))$([ "$(id -u)" = 0 ] || echo '  unprivileged: elevation was not possible, so lines below marked unreadable stayed unreadable')"
kv "env file" "${ENV_FILE:-none found (expected before the install: settings come from the DB and .env later)}"
kv "mode" "$([ -f "${REPO:-/nonexistent}/deploy/guest/build.sh" ] && echo 'inside a checkout' || echo 'standalone file (all app-specific lines will say so; that is the pre-install answer)')"

sec "host"
kv "hostname" "$(hostname 2>/dev/null)"
kv "os" "$(awk -F= '/^PRETTY_NAME=/{gsub(/"/,"",$2);print $2}' /etc/os-release 2>/dev/null)"
kv "kernel" "$(uname -r)"
kv "arch" "$(uname -m)"
kv "pacman" "$(has pacman)"
kv "git" "$(has git)"
kv "uptime" "$(uptime -p 2>/dev/null)"
kv "time sync" "$(timedatectl show -p NTPSynchronized --value 2>/dev/null || echo 'timedatectl unreadable')"

sec "virtualisation (no KVM, no scraper VM, no scraping)"
kv "virt flags" "$(grep -m1 -cE 'vmx|svm' /proc/cpuinfo 2>/dev/null | sed 's/^0$/NONE in first CPU block/')"
kv "/dev/kvm" "$(ls -l /dev/kvm 2>/dev/null | awk '{print $1, $3, $4}' || true)"
kv "/dev/net/tun" "$([ -c /dev/net/tun ] && echo present || echo 'MISSING: libvirt guests cannot get networking')"
kv "kvm modules" "$(lsmod 2>/dev/null | awk '/^kvm/{printf "%s ", $1}')"
kv "qemu-system-x86_64" "$(has qemu-system-x86_64)"
kv "qemu-img" "$(has qemu-img)"
kv "virsh" "$(has virsh)"
kv "libvirtd active/enabled" "$(systemctl is-active libvirtd 2>/dev/null)/$(systemctl is-enabled libvirtd 2>/dev/null)"
kv "cpus / memory" "$(nproc) cpus, $(awk '/MemTotal/{printf "%.0f GB", $2/1048576}' /proc/meminfo)"
kv "mem available" "$(awk '/MemAvailable/{printf "%.1f GB", $2/1048576}' /proc/meminfo)  (the VM wants 8 GB per pins.json; the manifest records what was actually built)"

sec "libvirt default network (this is the guest's DNS; Arch ships it off)"
if command -v virsh >/dev/null 2>&1; then
  # The system URI, pinned. A bare `virsh` reads whatever the caller's environment says, and for anybody
  # who is not root that is `qemu:///session` — a namespace with no networks and no domains in it. This
  # survey is the one document a first deploy is planned from, and un-elevated it used to print "default
  # active <none>" two lines above "virbr0 UP 192.168.122.1/24": a believable report about a network that
  # is up, which is the trap `deploy/setup.sh` and `app/doctor_host.py` already pin the URI to avoid.
  VSH="virsh -c qemu:///system"
  kv "net-list" "$($VSH net-list --all 2>/dev/null | tr -s ' ' | tr '\n' '|' || echo unreadable)"
  kv "default.xml template" "$([ -f /etc/libvirt/qemu/networks/default.xml ] && echo present || echo 'MISSING: net-define has nothing to define')"
  kv "default active" "$($VSH net-info default 2>/dev/null | awk -F': *' '/^Active/{print $2}')"
  kv "default autostart" "$($VSH net-info default 2>/dev/null | awk -F': *' '/^Autostart/{print $2}')"
  # The address the *kernel* holds, not the one the XML holds. libvirt prints its attributes in single
  # quotes, and the sed here matched `<ip address="...">` — so this line read empty on a host whose
  # virbr0 was up and addressed, in the one document a first deploy is planned from. The XML also gives
  # an address and a netmask rather than the CIDR a firewall rule needs.
  kv "virbr0 address/net" "$(ip -o -4 addr show virbr0 2>/dev/null | awk 'NR==1{print $4}')  $(ip -o -4 route show dev virbr0 2>/dev/null | awk '$1 ~ /\// && $2 == "proto"{print $1; exit}')  (the network the guest is on: a firewall rule needs this CIDR, and the XML only gives an address and a netmask)"
  kv "default network XML" "$($VSH net-dumpxml default 2>/dev/null | tr -d '\n' | sed -n "s:.*\(<ip [^>]*>\).*:\1:p")  (as libvirt states it — single quotes, which is why nothing here greps for a double-quoted attribute)"
  kv "virbr0 up" "$(ip -br addr show virbr0 2>/dev/null | tr -s ' ')"
  kv "dnsmasq binary" "$(has dnsmasq)  (libvirt's default network will not start without it)"
  kv "who answers :53" "$(ss -lntu 2>/dev/null | awk '$5 ~ /:53$/{print $5}' | tr '\n' ' ')  (127.0.0.5x is systemd-resolved on loopback: reachable by the host only, so the guest cannot use it — the guest's resolver is dnsmasq on virbr0, which needs the default network up)"
  kv "domains" "$($VSH list --all 2>/dev/null | awk 'NR>2 && NF{printf "%s(%s) ", $2, $3}')"
  # A running guest on a host whose only virtual network is inactive is the interesting case: it means an
  # existing VM gets its networking some other way, and Armarium's domain template should learn which.
  # Quote-agnostic on purpose: libvirt prints `type='bridge'`, and a matcher written for `type="bridge"`
  # answers nothing — which is how this line hid the fact that the fleet's other VM sits on a docker
  # bridge, the one topology decision of this deployment.
  for d in $($VSH list --name 2>/dev/null); do
    kv "iface of $d" "$($VSH domiflist "$d" 2>/dev/null | awk 'NR>3 && NF{printf "%s %s %s ", $1, $5, $6}')"
    kv "  network of $d" "$($VSH dumpxml "$d" 2>/dev/null | awk '/<interface/,/<\/interface>/' | grep -oE "type=[\"'][^\"']*[\"']|<source [^/]*/>" | tr '\n' ' ')"
  done
else
  kv "virsh" "not installed"
fi

sec "image build prerequisites (deploy/guest/build.sh, Arch bootstrap, loop mounts)"
for b in mkinitcpio bsdtar mkfs.ext4 truncate rsync curl python3 sudo; do kv "$b" "$(has $b)"; done
kv "root for loop mounts" "$([ "$(id -u)" = 0 ] && echo yes || echo 'no: run the build with sudo')"
if [ -n "$REPO" ] && [ -f "$REPO/deploy/guest/build.sh" ] && [ "$REPO" != "/" ]; then
  kv "this checkout" "$REPO (survey is running from inside a repo: re-run deploy/survey.sh there)"
    # `sed -n '1,2p'`, not `head -2`: this script runs `set -uo pipefail`, so `head` leaving the pipe
  # early kills `ls` with SIGPIPE and the pipeline's status is 141 — a line that only wants the newest
  # two images is one SIGPIPE away from reporting none at all.
  kv "built images" "$(ls -1t "$REPO"/deploy/guest/images/*.qcow2 2>/dev/null | sed -n '1,2p' | tr '\n' ' ')"
else
  kv "checkout" "no repo beside this script (expected: the survey goes over first)"
fi

sec "state volumes (the store is forever; adapters must survive a reboot)"
for v in ARMARIUM_DB ARMARIUM_STORE ARMARIUM_ADAPTER_DIR; do
  d="${!v:-}"
  if [ -z "$d" ]; then
    kv "$v" "UNSET (no .env yet: expected pre-install)"
  else
    kv "$v" "$d"
    kv "  filesystem" "$(df -hT "$d" 2>/dev/null | awk 'NR==2{print $2, $6, "free "$4, "on "$7}')"
    kv "  writable" "$([ -w "$d" ] && echo yes || echo 'NO (missing or read-only)')"
  fi
done
for d in / /var/lib /opt /models /home; do
  kv "$d" "$(df -hT "$d" 2>/dev/null | awk 'NR==2{print $2, "free "$4, "of "$3}')"
done

sec "firewall"
kv "ufw" "$(has ufw)"
# `sed -n '1p'`, not `head -1`, and this one changes what an operator reads: `ufw status` answers with a
# dozen lines, `head` exits after the first, `ufw` dies of SIGPIPE, and under `pipefail` the pipeline is
# a failure — so the `|| echo` branch fires and this line reads "unreadable without root" on a box
# where ufw answered perfectly well. The survey is the document a first deploy is planned from, and a
# firewall that reads as absent when it is present is the worst kind of survey answer.
kv "ufw active" "$(ufw status 2>/dev/null | sed -n '1p' || echo 'unreadable without root')"
kv "forward policy" "$(awk -F= '/DEFAULT_FORWARD_POLICY/{print $2}' /etc/default/ufw 2>/dev/null || echo 'unreadable without root')"
kv "nft vs iptables" "$(awk -F= '/^IPT_BACKEND/{print $2}' /etc/default/ufw 2>/dev/null)"
if ufw status numbered >/dev/null 2>&1; then
  kv "virbr0 rules" "$(ufw status numbered 2>/dev/null | grep -i 'virbr0' | tr -s ' ' | tr '\n' '|')"
  kv "ALLOW FWD lines" "$(ufw status 2>/dev/null | grep -c 'ALLOW FWD')  (host-delivered traffic needs plain allow; a FORWARD rule matches nothing and looks correct)"
else
  kv "rules" "unreadable: re-run with sudo"
fi

sec "edge, panel, and neighbours"
kv "docker" "$(has docker)"
kv "docker networks" "$(docker network ls --format '{{.Name}}' 2>/dev/null | tr '\n' ' ')"
for p in /opt/panel /opt/armarium-repo /opt/servitor-repo /opt/servitor/app; do
  kv "$p" "$([ -d "$p" ] && echo present || echo absent)"
done
# Read off this host, not guessed: `/opt/panel/traefik/dynamic` and `/opt/panel/authelia/configuration.yml`.
# A merge aimed at a directory that does not exist is a merge that silently does nothing.
kv "traefik dynamic" "$(ls -1 /opt/panel/traefik/dynamic 2>/dev/null | tr '\n' ' ')"
kv "armarium route present" "$(ls /opt/panel/traefik/dynamic/armarium.yml 2>/dev/null || echo 'not yet')"
kv "middlewares defined" "$(awk '/^  [a-z0-9_-]+:/{gsub(/[: ]/,\"\");print}' /opt/panel/traefik/dynamic/middlewares.yml 2>/dev/null | tr '\n' ' ')"
kv "authelia rules" "$(grep -c 'domain:' /opt/panel/authelia/configuration.yml 2>/dev/null) domain: rules; apps seen: $(grep -oE 'domain: [a-z0-9.*-]+' /opt/panel/authelia/configuration.yml 2>/dev/null | awk '{print $2}' | tr '\n' ' ')"
kv "docker network gateways" "$(docker network inspect $(docker network ls -q) --format '{{.Name}} {{range .IPAM.Config}}{{.Gateway}}{{end}}' 2>/dev/null | tr '\n' '|')  (the gateway of the network Traefik is on is the address REPLACE_ME_HOST becomes in deploy/portcullis/traefik-dynamic/armarium.yml)"
kv "armarium units" "$(systemctl list-unit-files 'armarium*' 2>/dev/null | awk 'NR>1 && NF{printf "%s(%s) ", $1, $2}')"
kv "servitor units" "$(systemctl list-unit-files 'servitor*' 2>/dev/null | awk 'NR>1 && NF{printf "%s(%s) ", $1, $2}')"

sec "ports, DNS, reachability"
for v in ARMARIUM_PORT ARMARIUM_SUBMIT_PORT ARMARIUM_GUEST_PORT; do
  p="${!v:-}"
  if [ -z "$p" ]; then kv "$v" "UNSET (no .env yet)"; else
    kv "$v" "$p -> $(ss -ltn 2>/dev/null | awk -v p=":$p" '$4 ~ p"$"{print "LISTENING"; f=1} END{if(!f)print "free"}')"
  fi
done
kv "listening tcp" "$(ss -ltn 2>/dev/null | awk 'NR>1{print $4}' | awk -F: '{print $NF}' | sort -un | tr '\n' ' ')"
kv "names resolve" "$(getent hosts one.one.one.one >/dev/null 2>&1 && echo yes || echo 'NO: outbound DNS is broken, which the guest inherits via the host resolver')"
kv "/etc/hosts entries" "$(grep -vc '^\s*#\|^\s*$' /etc/hosts 2>/dev/null)  (the host resolver answers for these and nothing else; stale entries here once sent a guest to the wrong box)"
if [ -n "$ROUTER" ]; then
  # No -f: a 401 is a *successful* network answer here (the router is up and asking for a key, which
  # /models does not need but this router still demands), and the one thing worth separating from it is
  # code 000 — no connection at all, which is DNS, TLS or a firewall, not a credential.
  RCODE="$(curl -sS -m 8 -o /dev/null -w '%{http_code}|%{time_total}' "$ROUTER/models" 2>/dev/null || echo '000|0')"
  kv "router" "$ROUTER -> $(case "${RCODE%%|*}" in
      000) echo 'NO CONNECTION (DNS, TLS or firewall: the guest gets one exception to this address, so a host that cannot reach it is a box that will never translate)';;
      401|403) echo "HTTP ${RCODE%%|*} in ${RCODE##*|}s — reachable, refusing unauthenticated (fine)";;
      *) echo "HTTP ${RCODE%%|*} in ${RCODE##*|}s";; esac)"
else
  kv "router probe" "skipped: no ARMARIUM_ROUTER_BASE_URL anywhere yet (normal before the install)"
fi

printf '\n== end of survey\n'
printf 'Paste the whole thing back. Nothing was created, changed, installed, enabled or restarted.\n'
