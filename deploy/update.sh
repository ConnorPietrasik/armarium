#!/usr/bin/env bash
# Armarium update — what one is allowed to touch, and in what order.
#
# The deploy is a host checkout plus a systemd unit (the Servitor shape), so an update is: refuse
# if a model is mid-chapter, take the new code, restage the venv, restart, wait for /healthz, run
# the doctor. It does NOT touch the database, the object store, the adapter directory or the guest
# image: stored translations are immutable and an adapter the app did not install must not be
# replaced by a file a script wrote. The guest is only *told* about new adapters by the worker, by
# digest, so an update never rsyncs into the box.
#
# What this script cannot prove from a dev box, and says so instead of pretending: the checkout
# source (there is no remote yet), the systemd unit name (pass --unit), and the guest image, which
# is built by `make guest` on purpose and never by an update.
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"
[ -f .env ] && while IFS= read -r line; do case "$line" in [A-Za-z_]*) n=${line%%=*}; v=$(printf '%s' "$line" | cut -s -d= -f2-); export "$n=$v";; esac; done < ./.env
PY="${PYTHON:-$REPO/.venv/bin/python}"
UNIT="armarium"; DRY=0; REF=""
while [ $# -gt 0 ]; do case "$1" in
  --unit) UNIT="$2"; shift 2;; --ref) REF="$2"; shift 2;; --dry-run) DRY=1; shift;;
  *) echo "unknown argument: $1" >&2; exit 2;; esac; done
[ -n "${ARMARIUM_DB:-}" ] || { echo "ARMARIUM_DB unset: refusing to update a box whose state this is not" >&2; exit 2; }

RUNNING=$("$PY" - <<'PY'
import os, sqlite3
db = sqlite3.connect(os.environ["ARMARIUM_DB"], timeout=5)
print(db.execute("select count(*) from agent_runs where state in ('dispatched','running')").fetchone()[0])
PY
)
if [ "$RUNNING" != "0" ]; then
  echo "$RUNNING agent run(s) in flight: an update would restart the app under a model that is " \
       "still answering. Wait for the queue to drain (Operations -> queue), then run this again." >&2
  exit 1
fi
say() { if [ "$DRY" = "1" ]; then echo "would: $*"; else echo "doing: $*"; fi; }
if [ -n "$REF" ]; then
  git rev-parse --verify "$REF" >/dev/null || { echo "$REF is not a revision in this checkout" >&2; exit 2; }
  say "git checkout $REF"
  [ "$DRY" = "1" ] || git checkout --detach "$REF"
fi
say ".venv/bin/pip install -e . (restage the app package)"
[ "$DRY" = "1" ] || .venv/bin/pip install -q -e .
say "systemctl restart $UNIT and wait for /healthz"
if [ "$DRY" = "0" ]; then
  systemctl restart "$UNIT"
  for _ in $(seq 1 30); do
    curl -fsS -m 3 "http://${ARMARIUM_BIND:-127.0.0.1}:${ARMARIUM_PORT:-0}/healthz" >/dev/null && break
    sleep 2
  done
  curl -fsS -m 3 "http://${ARMARIUM_BIND:-127.0.0.1}:${ARMARIUM_PORT:-0}/healthz" >/dev/null || {
    echo "$UNIT restarted but never answered /healthz: it is running broken and the doctor will say why" >&2
    exec "$REPO/deploy/doctor.sh"; }
fi
say "doctor"
[ "$DRY" = "1" ] || exec "$REPO/deploy/doctor.sh"
