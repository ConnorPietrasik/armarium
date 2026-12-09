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
#   sudo deploy/setup.sh --no-image    skip the guest image build (it is long and needs root + network)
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
DRY=0; IMAGE=1; ENV_ARG=""
while [ $# -gt 0 ]; do case "$1" in
  --dry-run) DRY=1; shift;;
  --no-image) IMAGE=0; shift;;
  --repo) REPO="${2:?}"; shift 2;;   # not resolved with cd: a bad path must reach the check below
  --env) ENV_ARG="${2:?}"; shift 2;;
  *) echo "unknown argument: $1 (try --dry-run, --no-image, --repo PATH, --env PATH)" >&2; exit 2;;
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
ENV_FILE="$ENV_ARG"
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
for name in ARMARIUM_DB ARMARIUM_STORE ARMARIUM_ADAPTER_DIR ARMARIUM_VM_IP ARMARIUM_SUBMIT_PORT; do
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

if [ "${#PKGS[@]}" -gt 0 ]; then
  need_root "package install"
  # shellcheck disable=SC2068
  run sudo "${INSTALL[@]}" ${PKGS[@]}
fi

# --- state the app owns ----------------------------------------------------------------
# The store holds every stored translation forever (immutable objects); the adapter directory holds the
# materialised modules the app loaded at start-up. Both must outlive the checkout and both are on the
# volume they name in .env — an adapter directory on a tmpfs means adapters vanish at reboot while the
# table still says they are active, which is a doctor WARN and not a crash, so nobody notices.
need_root "directory creation"
run install -d -m 0750 "$(dirname "$ARMARIUM_DB")" "$(dirname "$ARMARIUM_STORE")" "$ARMARIUM_ADAPTER_DIR"
for d in "$(dirname "$ARMARIUM_STORE")" "$ARMARIUM_ADAPTER_DIR"; do
  # A store that is really a directory on the root filesystem, or an adapter directory on a tmpfs, both
  # pass every test and both lose the deployment: the store is forever, and adapters must outlive a reboot.
  [ "$(df --output=source "$d" 2>/dev/null | tail -1)" != "$(df --output=source / 2>/dev/null | tail -1)" ] \
    && echo "  $d is on its own volume" \
    || echo "  NOTE $d is on the root volume: the RUNBOOK puts state on the data volume named in .env" >&2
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
  if ! $VIRSH_SYS net-info default 2>/dev/null | grep -qi 'Active:.*yes'; then
    run $VIRSH_SYS net-define /etc/libvirt/qemu/networks/default.xml || true
    run $VIRSH_SYS net-start default
    run $VIRSH_SYS net-autostart default
  else
    echo "  libvirt default network active"
  fi
  NET_XML="$($VIRSH_SYS net-dumpxml default 2>/dev/null || true)"
  HOST_IP="$(printf '%s\n' "$NET_XML" | sed -n 's:.*<ip address="\([^"]*\)".*:\1:p' | head -1 | cut -d/ -f1 || true)"
  GUEST_NET="$(printf '%s\n' "$NET_XML" | sed -n 's:.*<ip address="\([^"]*\)".*:\1:p' | head -1 || true)"
else HOST_IP=""; GUEST_NET=""; fi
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
  submit_rule=(ufw allow in on "$HOST_IF")
  if [ -n "$SUBMIT_HOST" ]; then
    submit_rule+=(to "$SUBMIT_HOST")
  else
    echo "  ARMARIUM_BIND is a wildcard: the submit rule is written for any destination on $HOST_IF"
  fi
  submit_rule+=(port "$ARMARIUM_SUBMIT_PORT" proto tcp from "$GUEST_NET")
  if ! ufw_has_in_rule "$ARMARIUM_SUBMIT_PORT" tcp "$SUBMIT_HOST"; then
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
    echo "  no virbr0 to read (libvirt net 'default' not defined?) — apply RUNBOOK step 3 by hand" >&2
  fi
fi

# --- the app itself ---------------------------------------------------------------------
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
if [ "$DRY" = "1" ]; then
  echo "  would: write $DROP: ReadWritePaths=${STATE_DIRS[*]} $PREFIX/var"
else
  install -d -m 0755 "$(dirname "$DROP")"
  {
    echo "# generated by deploy/setup.sh from $ENV_FILE — change .env and re-run setup, not this file"
    echo "[Service]"
    printf 'ReadWritePaths=%s\n' "${STATE_DIRS[*]} $PREFIX/var"
  } > "$DROP"
  systemctl daemon-reload
fi
run systemctl enable "$SERVICE"
echo "  not started by this script: run deploy/doctor.sh, then 'systemctl start $SERVICE'."
echo "  (the unit is $SERVICE, the checkout it points at is $PREFIX; update.sh takes --unit ${SERVICE%.service})"

# --- the guest: image, domain, boot unit --------------------------------------------------
if [ "$IMAGE" = "1" ] && command -v virsh >/dev/null; then
  need_root "image build and domain definition"
  if [ "$DRY" = "1" ]; then echo "  would: build the guest image (long; root + network) unless --no-image"; else
    run "$REPO_DEPLOY/guest/build.sh"
    run $VIRSH_SYS define "$REPO/deploy/guest/domain.xml"
    run $VIRSH_SYS start armarium-guest || echo "  domain did not start: check deploy/guest/README.md (rule 26: a rebuilt image is not the running guest)"
  fi
  if [ -f /etc/systemd/system/armarium-vm-boot.service ]; then echo "  boot unit installed"; else
    run install -m 0644 "$REPO/deploy/guest/armarium-vm-boot.service" /etc/systemd/system/
    run systemctl daemon-reload
    run systemctl enable armarium-vm-boot
  fi
else
  echo "  skipping the guest (no virsh, or --no-image). RUNBOOK steps 1-2 before the app can scrape anything." >&2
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
