#!/usr/bin/env bash
# Armarium server setup — the one-time prep, idempotent, and honest about what it cannot prove.
#
# What it does: packages, the app's service user, the state directories it owns and the unit that runs it,
# the checkout's venv and .env (with secrets generated only if absent), the host firewall rules the scraper
# VM needs, the guest image build and domain definition, and the boot unit. Every step checks the world
# before changing it, so re-running this is how you *verify* a server, not how you break one.
#
# What it does NOT do: it will not create the edge route, will not touch Traefik or Authelia, and will
# not put a token in a file in this repo. Until the Portcullis merge in deploy/portcullis/ exists, the app
# binds loopback only and that is the intended first state — see RUNBOOK step 6 and fragments.md.
#
#   sudo deploy/setup.sh --dry-run     print every step, change nothing (runnable as a non-root user)
#   sudo deploy/setup.sh               do it
#   sudo deploy/setup.sh --no-image    skip the guest image build (it is long and needs root + network);
#                                      the boot unit is still installed, because that is not image work
#   sudo deploy/setup.sh --no-packages skip `pacman -Syu`, which upgrades the whole host, not just the
#                                      packages this app needs (see the package block below)
#   sudo deploy/setup.sh --env PATH    read and write the configuration in PATH, not $REPO/.env; the
#                                      installed unit's `EnvironmentFile=` says so, and deploy/doctor.sh,
#                                      sync.sh and update.sh take the same file through ARMARIUM_ENV_FILE
set -euo pipefail
# Unlike the survey, setup cannot be a lone file: it builds the guest image, creates the venv, installs the
# unit and defines the domain, and all of that reads files out of the checkout. So the directory above this
# script is found by looking for the repo's own shape rather than by trusting `dirname`/`..`, which succeeds
# on any path and once made this script go looking for `//.env`.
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
  # A --dry-run is meant to be readable by an unprivileged user — that is how you review what a deploy
  # would do to a server before you are standing on it — so the refusal is for real changes only.
  [ "$DRY" = "1" ] && { echo "  (dry run: $1 would need root)"; return 0; }
  [ "$(id -u)" = "0" ] || { echo "$1 needs root" >&2; exit 2; }
}

echo "== Armarium setup"
# One name for "where is the configuration", everywhere in this repo: `deploy/guest/build.sh` and
# `local-loop.sh` already read `$ARMARIUM_ENV_FILE`, and `deploy/doctor.sh`, `sync.sh` and `update.sh` do
# too. `--env` wins over it because an explicit argument beats an inherited one. Without this the
# box that keeps its secrets outside the checkout installs a unit reading one file and a doctor reading
# another — and the doctor reports on paths the service never got.
ENV_FILE="${ENV_ARG:-${ARMARIUM_ENV_FILE:-}}"
[ -n "$ENV_FILE" ] || ENV_FILE="$REPO/.env"
if [ ! -f "$ENV_FILE" ] && [ "$DRY" = "1" ] && [ -f "$REPO/.env.example" ]; then
  # A dry run on a fresh clone has no .env yet, and refusing to show the plan is a waste of the one
  # invocation that costs nothing. So the example file is read — labelled, because those paths are the
  # repo's defaults and not this operator's decisions, and the first real run must come from a real .env.
  ENV_FILE="$REPO/.env.example"
  echo "  NOTE: no .env yet, so the paths below come from .env.example. Not your topology — your defaults." >&2
fi
[ -f "$ENV_FILE" ] || { echo "no $REPO/.env: copy .env.example and set the paths (setup does not invent your topology)" >&2; exit 2; }
echo "  settings from $ENV_FILE"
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
# Host and server are both Arch-family (the server runs CachyOS), so there is one package manager here,
# not a try-everything ladder: an apt branch in a script that only ever runs under pacman is a branch
# nobody tests, and the guest image is Arch too (`deploy/guest/build.sh` bootstraps an Arch root), so the
# stack agrees on one distro family on purpose.
#   dnsmasq — libvirt's default network is what answers the guest's DNS at the host address; without it
#             the box boots, resolves nothing, and every scrape fails somewhere far from here.
#   ufw     — not installed by default on Arch, and RUNBOOK step 3 is written in `ufw` terms.
if ! command -v pacman >/dev/null; then
  echo "no pacman: this script assumes the Arch-family host the RUNBOOK describes." >&2
  echo "Install qemu-desktop, libvirt, dnsmasq, ufw, iproute2, curl, rsync, python by hand," >&2
  echo "then continue at RUNBOOK step 3." >&2
  PKGS=()
else
  INSTALL=(pacman -Syu --noconfirm)
  PKGS=(qemu-desktop libvirt dnsmasq ufw iproute2 curl rsync python)
fi

if [ "${#PKGS[@]}" -gt 0 ] && [ "$PKG" = "1" ]; then
  need_root "package install"
  # `pacman -Syu` is a FULL SYSTEM UPGRADE, not an install of the eight names below: on a running server
  # it can move the kernel, glibc, libvirt, docker and the toolchain the panel's containers are built
  # against, and a kernel move means the box needs a reboot the script cannot ask for. That is an
  # operator's decision on a box that is already serving a fleet, so the step says what it is before it
  # does it, and `--no-packages` skips it on a host whose packages are already current.
  echo "  packages: ${INSTALL[*]} ${PKGS[*]}"
  echo "            (-Syu upgrades EVERY package on this host, not only these; --no-packages to skip)"
  # shellcheck disable=SC2068
  run sudo "${INSTALL[@]}" ${PKGS[@]}
elif [ "$PKG" != "1" ]; then
  echo "  --no-packages: assumed present ($(command -v qemu-img >/dev/null && echo qemu || echo 'no qemu-img'), $(command -v virsh >/dev/null && echo virsh || echo 'no virsh'), $(command -v dnsmasq >/dev/null && echo dnsmasq || echo 'no dnsmasq'), $(command -v ufw >/dev/null && echo ufw || echo 'no ufw'))"
fi

# --- state the app owns ----------------------------------------------------------------
# The store holds every stored translation forever (immutable objects); the adapter directory holds the
# materialised modules the app loaded at start-up. Both must outlive the checkout and both are on the
# volume they name in .env — an adapter directory on a tmpfs means adapters vanish at reboot while the
# table still says they are active, which is a doctor WARN and not a crash, so nobody notices.
need_root "directory creation"
run install -d -m 0750 "$(dirname "$ARMARIUM_DB")" "$(dirname "$ARMARIUM_STORE")" "$ARMARIUM_ADAPTER_DIR"
volume_of() { # volume_of <path> — the filesystem that *will* hold it, by the nearest ancestor that exists
  # On the first run of this script none of these directories exist yet, and `df` of a path that is not
  # there prints an error on stderr and nothing on stdout. The comparison this replaces then asked
  # `"" != "/dev/nvme0n1p2"`, got "true", and told the operator the store was on its own volume — a
  # clean bill of health from the one check that exists to catch a store landing on the root filesystem,
  # handed out on exactly the fresh server where it matters (AGENTS rule 50's shape: a check that cannot
  # measure must say so, never report the good answer).
  local p="$1"
  while [ ! -e "$p" ] && [ "$p" != "/" ]; do p="$(dirname "$p")"; done
  df --output=source "$p" 2>/dev/null | tail -1 | tr -d ' '
}
ROOT_VOLUME="$(volume_of /)"
for d in "$(dirname "$ARMARIUM_STORE")" "$ARMARIUM_ADAPTER_DIR"; do
  # A store that is really a directory on the root filesystem, or an adapter directory on a tmpfs, both
  # pass every test and both lose the deployment: the store is forever, and adapters must outlive a reboot.
  vol="$(volume_of "$d")"
  if [ -z "$vol" ]; then
    echo "  NOTE cannot tell which volume $d will be on (df said nothing) — check it yourself" >&2
  elif [ "$vol" != "$ROOT_VOLUME" ]; then
    echo "  $d is on $vol, not the root volume ($ROOT_VOLUME)"
  else
    echo "  NOTE $d is on the root volume ($ROOT_VOLUME): the RUNBOOK puts state on the data volume named in .env" >&2
  fi
done
if [ "$(cd "$REPO" && pwd)" != "$APP_REPO" ] && [ "$DRY" = "0" ]; then
  echo "  note: this checkout is $(cd "$REPO" && pwd), the panel expects $APP_REPO — install with:"
  echo "        git clone <remote> $APP_REPO   (or move this checkout there) and re-run setup there"
fi

# --- secrets, only if absent -----------------------------------------------------------
# Three of them, and the previous version of this block wrote one. The other two were left blank in the
# fresh .env with nothing said about them, which is how a first deploy ended up unable to scrape anything:
#   ARMARIUM_SUBMIT_TOKEN  empty => the machine listener answers 403 to every post, and a guest image
#                                baked with the same empty value exits at startup and flaps under
#                                `Restart=always`. Nothing in the app refuses to start, so the UI worked
#                                and no chapter ever moved.
#   ARMARIUM_LLM_API_KEY   empty => no translation. It is *not* generated here: it is the panel's
#                                `LLM_API_KEY` (the fleet router key the LLM compose deploys), because
#                                this app is one client of a router the panel already owns the key to.
# Existing values are never overwritten: rotating the edge key invalidates every injected header at once,
# which arrives as "the app is broken" rather than as a rotation.
env_has() { grep -q "^$1=." "$ENV_OUT" 2>/dev/null; }
env_put() { # env_put <NAME> <value>: set or replace one line, literally, never appending a duplicate
  local name="$1" value="$2"
  if [ "$DRY" = "1" ]; then echo "  would: set $name in $ENV_OUT"; return 0; fi
  if grep -q "^${name}=" "$ENV_OUT"; then
    python3 - "$ENV_OUT" "$name" "$value" <<'PY'
import sys

# Written in Python rather than sed because a secret is allowed to contain `|`, `&` or `\`, and every
# sed replacement delimiter and metacharacter turns one of those into a silently mangled value.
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

# Secrets go where the configuration was read from — `--env PATH` exists precisely so a box can keep its
# env outside the checkout, and a script that reads one file and writes secrets into another leaves an
# operator with two half-configured files. Only the dry-run fallback to .env.example redirects, and then
# to the file the real run would create.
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

# The model key comes from the panel, not from this script. Portcullis owns it (`LLM_API_KEY` in
# /opt/panel/.env, the one fleet key the LLM compose blocks deploy with); Armarium holds a copy under
# its own name so the app and the guest image never have to read a file outside their own tree.
if env_has ARMARIUM_LLM_API_KEY; then
  echo "  ARMARIUM_LLM_API_KEY already set: left alone"
else
  PANEL_ENV_FILE="$(python3 "$REPO/deploy/guest/parse_env.py" --only ARMARIUM_PANEL_ENV "$ENV_FILE" 2>/dev/null || true)"
  if [ -z "$PANEL_ENV_FILE" ]; then
    # The name is in .env.example, so a dry run against that file still finds it. If it is in neither,
    # say so: this script's own rule is that it does not guess a path.
    PANEL_ENV_FILE="$(python3 "$REPO/deploy/guest/parse_env.py" --only ARMARIUM_PANEL_ENV "$REPO/.env.example" 2>/dev/null || true)"
  fi
  KEY=""
  if [ -z "$PANEL_ENV_FILE" ]; then
    echo "  WARN ARMARIUM_PANEL_ENV is unset, so this script will not go looking for the panel's .env."
    echo "       Set it (see .env.example) or paste LLM_API_KEY onto ARMARIUM_LLM_API_KEY by hand."
  fi
  for want in LLM_API_KEY OMNISSIAH_API_KEY; do
    [ -n "$PANEL_ENV_FILE" ] || break
    # The panel's .env is 0600 root, so the read goes through sudo when this shell is not privileged
    # enough. `--only` prints nothing but the value, so no other secret can leak into this terminal.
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
# Two rules, and the second one is the bug that cost a whole evening: the guest resolves site names
# through the host's resolver, and an ICMP ping is answered while every TCP connect to the host times
# out, so the box looks alive and can reach nothing. `allow`, never `route allow` — this traffic is
# delivered to the host, and a FORWARD rule matches nothing while looking exactly right in
# `ufw status numbered`.
HOST_IF="virbr0"
# Pinned, not defaulted: a bare `virsh` reads whatever URI the caller's environment says, and for anybody
# who is not root that is the *session* URI, which has no networks and no domains in it. AGENTS rule 40
# learned this from the doctor and the same trap was sitting here — `./deploy/setup.sh --dry-run` as a
# normal user (which `need_root` above invites: a dry run is meant to be reviewable before the box is
# touched) printed "no virbr0 to read — apply RUNBOOK step 3 by hand" on a box whose default network is
# defined, active and autostarted. The boot unit defines the guest on the system URI as root, so the
# system URI is the only one worth asking.
VIRSH_SYS="virsh -c qemu:///system"
if command -v virsh >/dev/null; then
  # Arch ships libvirt with no default network defined-and-started, and `virsh net-autostart` is not the
  # install default: a reboot later, virbr0 has no address, the guest gets no lease, and the queue stalls
  # on a box that looks healthy. Idempotent, so this is also the repair.
  need_root "libvirt default network"
  if ! command -v dnsmasq >/dev/null 2>&1; then
    echo "  dnsmasq is missing: libvirt's default network cannot start without it, and the guest has no" >&2
    echo "  resolver at all (systemd-resolved listens on loopback only, which a VM cannot reach)." >&2
  fi
  # Started before anything is asked of it. `virsh net-start` against a daemon that is not running
  # fails, and this script runs under `set -e`, so the fresh box — the only one this block exists for —
  # died on its own repair instead of performing it.
  run systemctl enable --now libvirtd
  # No pipe in this test, and that is the point. `cmd | grep -q PATTERN` does not answer "is the pattern in
  # the output" under `set -o pipefail`: `grep -q` exits the instant it matches, the producer is still
  # writing, takes SIGPIPE, and the pipeline's status becomes 141 — which `if` reads as *no match*. So
  # `virsh net-info default | grep -qi 'Active:.*yes'` answers NO on a box whose network is up (measured on
  # this host: one pipeline, MATCH without pipefail and NOMATCH with it). This script then ran
  # `net-start default` against an active network, got "already active", and `set -e` ended the setup four
  # steps in — which made `deploy/setup.sh` unable to run a second time on any box where the network had
  # been started, and RUNBOOK step 2 starts it before step 4 runs this. Capture, then test the string: one
  # process, so there is nothing to SIGPIPE.
  net_is_active() {
    local out
    out="$($VIRSH_SYS net-info default 2>/dev/null || true)"
    [[ "$out" == *"Active:"*"yes"* ]]
  }
  if net_is_active; then
    echo "  libvirt default network active"
  else
    # `net-info` says two different things when it fails: "no such network" (the fresh box, which is what
    # this block exists for) and "cannot reach the daemon right now" — and enabling libvirtd above can be
    # exactly such a moment, because the socket units are re-created and a query in the second after it
    # says nothing at all. Taking the first reading of a failed query as "not defined" and running
    # `net-start` is what killed a re-run of this script here: the network was active, `net-start` answered
    # "already active", and `set -e` ended the setup four steps in — on the one line whose whole purpose is
    # to be a repair. So: attempt, then ask again, and only call it a failure if the network is *still*
    # not up. The RUNBOOK calls re-running this script the way to verify a server; that has to be true.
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
  # The bridge's name comes out of the XML; the bridge's *address and subnet* come out of the kernel.
  # Both halves of that split were learned the hard way, on this box, with the network demonstrably up:
  #   - libvirt prints attributes in SINGLE quotes (`<ip address='192.168.122.1' netmask='...'/>`), and
  #     the sed that used to read them matched `<ip address="...">` — double quotes. It matched nothing,
  #     HOST_IP came back empty, the whole firewall block below was skipped, and the script printed
  #     "no virbr0 to read (libvirt net 'default' not defined?)" one line after printing "libvirt default
  #     network active". Two silences that read as one, in the script the RUNBOOK calls the way to verify
  #     a server — and the guest's two INPUT rules went unwritten on a box that had been through setup.
  #   - even with the quotes fixed, the XML gives an address and a netmask, and what a firewall rule needs
  #     is a *network*: `from 192.168.122.1` admits the host and refuses the guest. The kernel already
  #     holds that, in CIDR form, because it is the kernel that put the address on the bridge — and it is
  #     also the answer that is true of the packets about to be sent, as opposed to the one libvirt
  #     intends. (`app/doctor_host.check_guest_network` is where libvirt's intent gets compared with
  #     `.env`; that question is the other one, and it stays there.)
  # Quote-agnostic on the one attribute that is still read, for the same reason `app/doctor_host.py` is.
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
    NET_WHY="$NET_WHY be written against a bridge that carries nothing (RUNBOOK step 3; look with:"
    NET_WHY="$NET_WHY ip -4 addr show $BRIDGE)"
  elif [ -n "$NET_XML" ]; then
    NET_WHY="libvirt's 'default' network names no <bridge name=...>, which is a definition this script"
    NET_WHY="$NET_WHY cannot use: $VIRSH_SYS net-dumpxml default"
  fi
else HOST_IP=""; GUEST_NET=""; NET_WHY="virsh is not installed: RUNBOOK step 2 and step 3 are manual here"; fi
if command -v ufw >/dev/null && [ -n "$HOST_IP" ] && [ -n "$GUEST_NET" ]; then
  need_root "firewall rules"
  # One read of the firewall for all three questions, and the judgement is not written here: it is
  # `deploy/ufw_rule.sh`, which `test/unit/test_doctor_host.py` feeds the same captured `ufw status` output
  # it feeds `app/doctor_host._rule_present`, because a grep in a shell script and a matcher in the doctor
  # drifting apart is how a re-run of this script offers to add a rule that is already there. What both
  # had to learn, measured 2026-12-09 on a box with the rules installed and the guest scraping: plain
  # `ufw status` renders an ingress rule as a bare `ALLOW` and only `verbose`/`numbered` render `ALLOW IN`,
  # so the grep this replaced (`… ALLOW IN …`, plus an earlier `<port>.*ALLOW IN.*<iface>`) matched no
  # ingress rule in the output it was given — it re-offered both rules on every run, and `ufw_guest_dns`
  # FAILED on a working box. It also had to learn that `ALLOW FWD` is the `route allow` rule — FORWARD,
  # which delivers nothing to the host — and that a rule's trailing `# comment` is somebody's prose.
  UFW_STATUS="$(ufw status)"
  ufw_has_in_rule() { # ufw_has_in_rule <port> <proto> [destination]
    # A rule for a *different* destination is not this rule. Bind the app somewhere else and the old
    # line stays in `ufw status numbered`, looking correct, matching nothing the guest now sends.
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
  # The submit rule's destination is *not* the bridge gateway by default: it is the address the app
  # tells the guest to come back to, which `Config.submit_url()` derives as `ARMARIUM_SUBMIT_HOST` or,
  # when that is empty, `ARMARIUM_BIND`. On a laptop those are the same address; on the server the app
  # may bind the docker host-gateway address so Traefik can reach it, and a rule hardcoded to
  # 192.168.122.1 then looks exactly right in `ufw status numbered` while matching nothing the guest
  # sends — every scrape dying on "submit failed" with the listener healthy.
  SUBMIT_HOST="${ARMARIUM_SUBMIT_HOST:-}"
  [ -n "$SUBMIT_HOST" ] || SUBMIT_HOST="${ARMARIUM_BIND:-$HOST_IP}"
  case "$SUBMIT_HOST" in ""|0.0.0.0|"::"|"*") SUBMIT_HOST="" ;; esac
  # AGENTS rule 51, applied at the moment it is cheap: a loopback submit address with a guest configured
  # is not a rule waiting to be written, it is a guest that cannot report anything. The URL the app hands
  # the guest is derived from the address the app bound, so with ARMARIUM_BIND=127.0.0.1 (what
  # .env.example ships, and right up until the edge merge) the guest is told to post to its own door —
  # and a `ufw ... to 127.0.0.1` rule matches nothing that can ever arrive on virbr0. Writing that rule
  # and printing "submit-port rule present" is how a box ends with a firewall that looks configured and a
  # every-scrape-dies-on-submit failure; `app.doctor` says the same thing as `submit_address`, but here it
  # is one line and no guest has been built yet.
  SUBMIT_UNREACHABLE=0
  case "$SUBMIT_HOST" in 127.*|localhost) SUBMIT_UNREACHABLE=1 ;; esac
  if [ "$SUBMIT_UNREACHABLE" = "1" ]; then
    echo "  NOT added: ARMARIUM_BIND is $SUBMIT_HOST, so the guest would be told to post its results to"
    echo "   127.0.0.1 — inside the guest that is the guest's own door, and no rule on $HOST_IF can fix"
    echo "   that. This is the expected state before the edge merge (RUNBOOK step 6), and nothing can"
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
  # The third rule the guest needs goes the other way — out — and is deliberately not added here: it is
  # a FORWARD rule, and where `DEFAULT_FORWARD_POLICY` is DROP that policy sits at the same nft priority
  # as the rule and can win it by load order, so the fix may be `ufw default allow routed` rather than a
  # new rule. That is a decision about this host, RUNBOOK step 3 writes it down, and `app.doctor` answers
  # whether it is true as `vm_egress_rule`.
  echo "  NOT added, by hand (RUNBOOK step 3): sudo ufw route allow from ${ARMARIUM_VM_IP}/32 comment 'armarium VM egress'"
else
  # Two different silences, and the operator cannot tell them apart from here: a network nobody defined
  # (which this block would have defined) and a system URI this user is not allowed to read — the second
  # one is what `--dry-run` as a normal user hits, and it reads exactly like the first.
  if [ "$DRY" = "1" ] && [ "$(id -u)" != "0" ] && command -v virsh >/dev/null; then
    echo "  no virbr0 read: a dry run as $(id -un) may not be allowed to read qemu:///system. The three"
    echo "  rules below need root and need virbr0; step 3 has them verbatim for the real run." >&2
  else
    echo "  ${NET_WHY:-no virbr0 to read — apply RUNBOOK step 3 by hand}" >&2
  fi
fi

# --- firewall: what the edge needs from the host -----------------------------------------
# The third ingress rule, and the only one that points the other way: Traefik's container to the app's UI
# port. The app is a host process and the proxy is a container, so a request for the public hostname is a
# connection from the docker segment into INPUT — and INPUT is DROP. That this needs a rule of its own is
# not a theory about this app: Portcullis ships exactly one for `panel-api` over the same segment
# (`allow from <edge subnet> to 172.17.0.1 port 8010 proto tcp`), its doctor fails when that rule is
# missing or scoped to a stale range, and it proves the path with curl run *inside an edge container*.
# Armarium's own route file already assumes the segment is admitted — that assumption is the whole reason
# the edge credential exists, since a neighbour container is reachable and indistinguishable — and nothing
# in this repo wrote or checked the rule. Without it a merged route 502s with *nothing in the app's log*,
# which is the identical symptom a loopback bind produces, and step 4's warning about the bind then sends
# an operator to the wrong file with a working firewall and a broken site.
#
# Deliberately outside the virbr0 block above: this rule has nothing to do with libvirt, and a rule the
# edge needs must not go unwritten because the libvirt network happened to be down when setup ran.
if command -v ufw >/dev/null; then
  UI_BIND="${ARMARIUM_BIND:-}"
  case "$UI_BIND" in
    "" | 127.* | localhost | ::1)
      # Not a failure: it is the state step 4 tells a pre-merge box to sit in, and the app itself refuses
      # any other bind while the edge key is unset. Saying it here is what makes step 6 a checklist and
      # not a mystery.
      echo "  NOT added: the UI rule. The app binds ${UI_BIND:-nothing}, so nothing off this host can reach"
      echo "   it and the rule would admit traffic that cannot exist. Name the address Traefik's container"
      echo "   can reach in ARMARIUM_BIND (RUNBOOK step 4) and re-run this to get the rule."
      ;;
    *)
      need_root "the UI firewall rule"
      UI_STATUS="$(ufw status 2>/dev/null || true)"
      # Where Traefik's packets come from. docker is the fact and the env is the fallback, in that order:
      # this fleet's edge network is an *auto*-subnet, so the range the guest firewall is configured with
      # (ARMARIUM_EDGE_SUBNET, docker0's range by default) is not necessarily the range the proxy is on —
      # and a rule written from the wrong one admits nobody while looking configured.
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
# Root runs this script, and the two `make` calls below import from the checkout — so without this the
# first thing a root-run setup leaves in an operator's tree is root-owned `__pycache__` directories,
# which is the same mistake AGENTS rule 50 made of the database: a tool that runs as root creating state
# somebody else owns. A `PYTHONPYCACHEPREFIX` under /tmp would be worse than the problem (a world-writable
# prefix is a directory where a planted .pyc gets imported by root), so the answer is to write none.
export PYTHONDONTWRITEBYTECODE=1
run make -C "$REPO" venv
echo "  gates on this box:"
run make -C "$REPO" check

# --- the service: user, unit, and what it is allowed to write -------------------------------
# One unit, one process, three jobs inside it: the UI, the machine listener and the queue loop
# (`--role all`). The unit used to be the part nobody wrote, so the RUNBOOK's "start the app" meant a
# `python -m app.main` under a shell or a unit somebody invented at 2am — always missing the worker,
# because `--role all` did not start one either, and a server like that translates nothing while its
# queue looks full. Both halves are fixed here, so they have to stay together.
SERVICE=armarium.service
SVC_USER=armarium
need_root "service user, unit, and ownership of the state directories"
if id -u "$SVC_USER" >/dev/null 2>&1; then
  echo "  user $SVC_USER exists (uid $(id -u "$SVC_USER"))"
else
  run useradd --system --home-dir /nonexistent --shell /usr/sbin/nologin "$SVC_USER"
fi
# Everything the app writes, named in .env and nowhere else. The library is included because the cast
# files are the truth and a service that cannot write them cannot file a name it just translated.
STATE_DIRS=( "$(dirname "$ARMARIUM_DB")" "$(dirname "$ARMARIUM_STORE")" "$ARMARIUM_ADAPTER_DIR" )
[ -n "${ARMARIUM_LIBRARY:-}" ] && STATE_DIRS+=( "$ARMARIUM_LIBRARY" )
for d in "${STATE_DIRS[@]}"; do
  run install -d -m 0750 -o "$SVC_USER" -g "$SVC_USER" "$d"
  # `-R` only when something is actually wrong: a store with six hundred thousand objects is not
  # recursively chowned on every re-run of a script that is meant to be a way of verifying a server.
  if [ "$DRY" = "0" ] && [ -n "$(find "$d" ! -user "$SVC_USER" -print -quit 2>/dev/null)" ]; then
    echo "  doing: chown -R $SVC_USER $d"; chown -R "$SVC_USER:$SVC_USER" "$d"
  elif [ "$DRY" = "1" ]; then echo "  would: chown -R $SVC_USER $d (if anything in it is not already owned)"; fi
done
if [ -f "$ENV_FILE" ]; then
  # root owns it and the service group may read it: systemd reads EnvironmentFile as root, and the app
  # also reads .env from its working directory (it only `setdefault`s, so the environment wins), and 0600
  # root would make that read raise inside the service user.
  run chown "root:$SVC_USER" "$ENV_FILE"; run chmod 0640 "$ENV_FILE"
fi
UNIT_SRC="$REPO/deploy/systemd/$SERVICE"
[ -f "$UNIT_SRC" ] || { echo "  $UNIT_SRC is missing; the unit cannot be installed from nowhere" >&2; exit 2; }
# Two different directories, and conflating them is a unit that cannot start. The *prefix* is the
# checkout: `WorkingDirectory=`, `ExecStart=` and `ReadWritePaths=` all describe the code and its venv.
# The env file is the configuration, and `--env PATH` exists precisely so a box can keep its secrets
# somewhere other than the checkout — so it must NOT become the prefix. Deriving the prefix from
# `dirname "$ENV_FILE"` (which this line used to do) meant `setup.sh --env /etc/armarium/armarium.env`
# installed a unit with `WorkingDirectory=/etc/armarium`, `ExecStart=/etc/armarium/.venv/bin/python` and
# `EnvironmentFile=/etc/armarium/.env`: a service that fails at start, on a box where everything above it
# in this script printed `doing:`.
PREFIX="$REPO"
ENV_ABS="$(cd "$(dirname "$ENV_FILE")" && pwd)/$(basename "$ENV_FILE")"
if [ "$DRY" = "1" ]; then
  echo "  would: install /etc/systemd/system/$SERVICE from $UNIT_SRC, prefix $PREFIX, env $ENV_ABS"
else
  python3 - "$UNIT_SRC" "/etc/systemd/system/$SERVICE" "$PREFIX" "$ENV_ABS" <<'PYUNIT'
import sys

src, dst, prefix, env_abs = sys.argv[1:5]
out = []
for line in open(src, encoding="utf-8").read().splitlines():
    # The marker is the checkout; the env file is wherever this run was told to read it from, and the
    # unit must say so literally because systemd expands nothing.
    if line.startswith("EnvironmentFile="):
        out.append(f"EnvironmentFile={env_abs}")
    else:
        out.append(line.replace("/opt/armarium-repo", prefix))
open(dst, "w", encoding="utf-8").write("\n".join(out) + "\n")
PYUNIT
  chmod 0644 "/etc/systemd/system/$SERVICE"
fi
# systemd cannot interpolate an EnvironmentFile value into `ReadWritePaths=`, and `ProtectSystem=strict`
# with the store on another volume is a service that starts and then cannot write a file — so the paths
# .env names are written into a drop-in at install time. Regenerated from .env on every run: edit .env
# and re-run this script, never the drop-in.
DROP="/etc/systemd/system/$SERVICE.d/state.conf"
# `ProtectHome=true` in the shipped unit makes /home, /root and /run/user invisible to the service, and a
# checkout under one of them therefore has no python: the unit dies at EXEC with
# `Unable to locate executable /home/you/…/.venv/bin/python: No such file or directory` — about a file that
# is plainly there, and which a `runuser -u armarium` test run by hand *executes fine*, because the shell
# test has no sandbox and the unit does. Measured here on the first run of this script: the unit installed,
# enabled, and refused to start. The checkout the RUNBOOK names (/opt/armarium-repo) is outside the
# protected homes, so this only bites a box running the app from a home directory — which is every dev box
# and every first attempt. `read-only` keeps the point of the setting (the service cannot read or write
# anybody's files) while letting it execute its own code, and everything it writes is named in
# `ReadWritePaths=` below, elsewhere.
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
  systemctl daemon-reload
fi
run systemctl enable "$SERVICE"
echo "  not started by this script: run deploy/doctor.sh, then 'systemctl start $SERVICE'."
echo "  (the unit is $SERVICE, the checkout it points at is $PREFIX; update.sh takes --unit ${SERVICE%.service})"

# --- the guest: image, domain, boot unit --------------------------------------------------
# Two separate things, and `--no-image` used to skip both: building the disk (long, needs network, and
# already done on a server that has built one) and installing the boot unit (two seconds, and the only
# thing that starts the domain after a host reboot). Conflating them meant the flag an operator reaches
# for when the image is already built also skipped the unit whose absence `app.doctor` answers as
# `vm_boot_unit` — the guest comes back `shut off` from every reboot and the queue looks busy.
if command -v virsh >/dev/null; then
  need_root "boot unit"
  if [ -f /etc/systemd/system/armarium-vm-boot.service ]; then echo "  boot unit installed"; else
    run install -m 0644 "$REPO/deploy/guest/armarium-vm-boot.service" /etc/systemd/system/
    run systemctl daemon-reload
    run systemctl enable armarium-vm-boot
    # Enabled is not started. On a box that is already up — which is every box this line ever runs on —
    # systemd will not run the unit until the next boot, so the domain stays down for the rest of the
    # session and the operator is told it is handled. `--now` is the whole point of the unit existing.
    run systemctl start armarium-vm-boot
  fi
  if [ "$IMAGE" = "1" ]; then
    need_root "image build and domain definition"
    if [ "$DRY" = "1" ]; then echo "  would: build the guest image (long; root + network)"; else
      run "$REPO_DEPLOY/guest/build.sh"
      run $VIRSH_SYS define "$REPO/deploy/guest/domain.xml"
      run $VIRSH_SYS start armarium-guest || echo "  domain did not start: check deploy/guest/README.md (rule 26: a rebuilt image is not the running guest)"
    fi
  else
    echo "  --no-image: the guest image was not rebuilt or defined. RUNBOOK steps 1-2 before the app can scrape anything."
  fi
else
  echo "  no virsh: skipping the guest work (the boot unit needs it). RUNBOOK steps 1-2 before the app can scrape anything." >&2
fi

echo "== done. Not done on purpose:"
echo "   * the service is enabled but not started: deploy/doctor.sh first, then systemctl start armarium"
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
