#!/usr/bin/env bash
# Armarium doctor — the host wrapper.
#
# `python -m app.doctor` certifies everything a process holding the database can certify (database,
# object store, adapters materialised, guest health, its firewall and allowlist digests, the router the
# agent will be pointed at) and — unless `--local` — the host half it cannot see from inside itself: the
# systemd unit, the libvirt domain and network, the two firewall rules the guest needs, and who owns the
# state directories. So this wrapper runs it *without* `--local`, once, and then asks the one question
# neither side can answer: whether the port a browser is routed to answers at all.
#
# Run it as root, or the firewall checks answer `skip`: `ufw status` needs it, and a skipped check is a
# check nobody sees.
#
# Exit code is the doctor's own: 0 ok, 1 warn, 2 fail. Green before the service is restarted, and after
# every sync — and it is the gate `deploy/update.sh` demands.
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"
# One name for "which file is the configuration": `ARMARIUM_ENV_FILE`, the variable `deploy/setup.sh
# --env` writes into the installed unit's `EnvironmentFile=` and that `deploy/guest/build.sh` already
# reads. A doctor that always opened `$REPO/.env` while the service reads a file elsewhere certifies a
# deployment that is not running here — and on a box that kept its secrets outside the checkout, that is
# the only report the operator has.
ENV_FILE="${ARMARIUM_ENV_FILE:-$REPO/.env}"
# Literal parse, never `source`: a secret is allowed to contain `$(...)` or a backtick, and nothing here
# is entitled to run it. Same rule as app/env.py, deploy/setup.sh and the guest's own units.
if [ -f "$ENV_FILE" ]; then
  # `deploy/setup.sh` leaves the env file `root:armarium 0640`, because the service group has to read it
  # and nobody needs to write it. So on the server this script needs sudo — which it needs anyway for
  # `ufw status` and `virsh -c qemu:///system`. Say that in one line instead of letting an unreadable
  # file read as "there is no configuration here" and letting the checks run against the built-in
  # defaults, which is how a doctor starts reporting about a box nobody configured.
  if [ ! -r "$ENV_FILE" ]; then
    echo "cannot read $ENV_FILE (deploy/setup.sh makes it root:armarium 0640): run 'sudo make doctor'"
    exit 2
  fi
  echo "  settings from $ENV_FILE"
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in [A-Za-z_]*) ;; *) continue ;; esac
    case "$line" in *=*) ;; *) continue ;; esac
    n="${line%%=*}"; v="${line#*=}"
    v="${v%\"}"; v="${v#\"}"; v="${v%\'}"; v="${v#\'}"
    export "$n=$v"
  done < "$ENV_FILE"
fi
PY="${PYTHON:-$REPO/.venv/bin/python}"
[ -x "$PY" ] || { echo "no venv at $PY: run 'make venv' first" >&2; exit 2; }
# Two facts about this tree, said here rather than guessed downstream. `ARMARIUM_REPO_ENV` is the *file*
# the edge-key comparison reads, and the honest answer is the file this script was told to read; `ARMARIUM_REPO`
# is the *directory*, which is where `deploy/guest/images/manifest.json` — the only record of the address
# baked into the guest's disk — actually is. They are not the same place as soon as a server keeps its
# secrets outside the checkout with `--env /etc/armarium/armarium.env`, which is what the RUNBOOK tells it
# to do, and deriving one from the other is how `guest_image_address` went looking for a manifest in
# `/etc/deploy/guest/images/` and left a live guest's address un-checked. Rule 40's own failure, wearing a
# SKIP: a domain that reports `running` while every dispatch to it times out. Whatever the env file itself
# says wins, so this is a floor and not an override.
export ARMARIUM_REPO_ENV="${ARMARIUM_REPO_ENV:-$ENV_FILE}"
export ARMARIUM_REPO="${ARMARIUM_REPO:-$REPO}"

status=0
"$PY" -m app.doctor "$@" || status=$?
# `set -e` used to end this script at the line above, so `status` was never assigned and the edge probe
# below was dead code: a deployment could not tell "the doctor said fail" apart from "the doctor said
# fail and nothing else was checked". Capture it, then keep going while there is something to learn.
case "$status" in
  0) ;;
  1) echo "    doctor: WARN" >&2 ;;
  *) echo "    doctor: FAIL" >&2 ;;
esac

PORT="${ARMARIUM_PORT:-0}"
HOST="${ARMARIUM_BIND:-127.0.0.1}"
if command -v curl >/dev/null && [ "$PORT" != "0" ]; then
  if curl -fsS -m 5 "http://${HOST}:${PORT}/healthz" >/dev/null; then
    echo "    edge probe ok: ${HOST}:${PORT}/healthz answered"
  else
    echo "    FAIL edge probe: nothing answered on ${HOST}:${PORT}/healthz" >&2
    echo "         (is the unit up? systemctl status armarium — and is the bind address this box?)" >&2
    [ "$status" -gt 1 ] || status=2
  fi
fi
exit "$status"
