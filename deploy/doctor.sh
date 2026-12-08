#!/usr/bin/env bash
# Armarium doctor — the host wrapper. `python -m app.doctor` certifies everything readable from
# this box (database, store, adapters materialised, guest health, router reachability, the guest's
# own firewall and allowlist digests). What the app cannot see from inside its own process is the
# edge: whether the port the browser is routed to answers at all. That is probed here, live, once.
#
# Exit code is the doctor's: green before the service is restarted, and after every sync.
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"
[ -f .env ] && while IFS= read -r line; do case "$line" in [A-Za-z_]*) n=${line%%=*}; v=$(printf '%s' "$line" | cut -s -d= -f2-); export "$n=$v";; esac; done < ./.env
PY="${PYTHON:-$REPO/.venv/bin/python}"
[ -x "$PY" ] || { echo "no venv at $PY: run 'make venv' first" >&2; exit 2; }
"$PY" -m app.doctor "$@"
status=$?
[ "$status" -eq 0 ] || exit "$status"
PORT="${ARMARIUM_PORT:-0}"
HOST="${ARMARIUM_BIND:-127.0.0.1}"
if [ "$status" -eq 0 ] && command -v curl >/dev/null && [ "$PORT" != "0" ]; then
  if curl -fsS -m 5 "http://${HOST}:${PORT}/healthz" >/dev/null; then
    echo "    edge probe ok: ${HOST}:${PORT}/healthz answered"
  else
    echo "    FAIL edge probe: nothing answered on ${HOST}:${PORT}/healthz" >&2
    exit 1
  fi
fi
