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
# Literal parse, never `source`: a secret is allowed to contain `$(...)` or a backtick, and nothing here
# is entitled to run it. Same rule as app/env.py, deploy/setup.sh and the guest's own units.
if [ -f .env ]; then
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in [A-Za-z_]*) ;; *) continue ;; esac
    n="${line%%=*}"; v="${line#*=}"
    case "$line" in *=*) ;; *) continue ;; esac
    v="${v%\"}"; v="${v#\"}"; v="${v%\'}"; v="${v#\'}"
    export "$n=$v"
  done < ./.env
fi
PY="${PYTHON:-$REPO/.venv/bin/python}"
[ -x "$PY" ] || { echo "no venv at $PY: run 'make venv' first" >&2; exit 2; }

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
