#!/usr/bin/env bash
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"
ENV_FILE="${ARMARIUM_ENV_FILE:-$REPO/.env}"
if [ -f "$ENV_FILE" ]; then
  if [ ! -r "$ENV_FILE" ]; then
    echo "cannot read $ENV_FILE: run 'sudo make doctor'"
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
export ARMARIUM_REPO_ENV="${ARMARIUM_REPO_ENV:-$ENV_FILE}"
export ARMARIUM_REPO="${ARMARIUM_REPO:-$REPO}"

status=0
"$PY" -m app.doctor "$@" || status=$?
case "$status" in
  0) ;;
  1) echo "    doctor: WARN" >&2 ;;
  *) echo "    doctor: FAIL" >&2 ;;
esac

# 8790 is the compose/app default when ARMARIUM_PORT is unset; an explicit 0 opts out.
PORT="${ARMARIUM_PORT:-8790}"
# The UI publishes to loopback only, so the probe comes from loopback: ARMARIUM_BIND is the address
# the listener binds *inside* the container and is not reachable from here.
HOST="${ARMARIUM_PROBE_HOST:-127.0.0.1}"
if command -v curl >/dev/null && [ "$PORT" != "0" ]; then
  if curl -fsS -m 5 "http://${HOST}:${PORT}/healthz" >/dev/null; then
    echo "    edge probe ok: ${HOST}:${PORT}/healthz answered"
  else
    echo "    FAIL edge probe: nothing answered on ${HOST}:${PORT}/healthz" >&2
    echo "         (is it up? docker compose ps — and is ARMARIUM_PROBE_HOST this host's loopback?)" >&2
    [ "$status" -gt 1 ] || status=2
  fi
fi
exit "$status"
