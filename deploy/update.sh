#!/usr/bin/env bash
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"
ENV_FILE="${ARMARIUM_ENV_FILE:-$REPO/.env}"
if [ -f "$ENV_FILE" ]; then
  [ -r "$ENV_FILE" ] || { echo "cannot read $ENV_FILE (deploy/setup.sh makes it root:armarium 0640): run this with sudo" >&2; exit 2; }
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
UNIT="armarium"; DRY=0; REF=""
while [ $# -gt 0 ]; do case "$1" in
  --unit) UNIT="$2"; shift 2;; --ref) REF="$2"; shift 2;; --dry-run) DRY=1; shift;;
  *) echo "unknown argument: $1 (try --unit, --ref, --dry-run)" >&2; exit 2;; esac; done
[ -n "${ARMARIUM_DB:-}" ] || { echo "ARMARIUM_DB unset: refusing to update a box whose state this is not" >&2; exit 2; }
[ -f "$ARMARIUM_DB" ] || { echo "$ARMARIUM_DB does not exist: the service has never run here. Start it" \
  "(systemctl start armarium@worker) — it creates its own database, and this script must not do it as root" >&2; exit 2; }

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
git_at() { git -C "$REPO" rev-parse --short HEAD 2>/dev/null || echo "not a git checkout"; }
git_where() {
  local ref
  ref="$(git -C "$REPO" symbolic-ref --short HEAD 2>/dev/null || true)"
  [ -n "$ref" ] && printf '%s' "$ref" || printf 'detached'
}
git_remote() { git -C "$REPO" remote get-url origin 2>/dev/null || printf 'no remote configured'; }
echo "  checkout: $(git_at) ($(git_where)) from $(git_remote)"
if [ -z "$REF" ]; then
  echo "  no --ref: restaging $(git_at) exactly as it stands. This script does not fetch, so if you"
  echo "  expected new code, move the checkout first (git fetch, then git checkout <ref>) or pass --ref."
fi
if [ -n "$REF" ]; then
  git rev-parse --verify "$REF" >/dev/null || { echo "$REF is not a revision in this checkout" >&2; exit 2; }
  say "git checkout $REF"
  [ "$DRY" = "1" ] || git checkout --detach "$REF"
fi
say ".venv/bin/pip install -c constraints.txt -e . (restage the app package)"
if [ "$DRY" = "0" ]; then
  [ -f constraints.txt ] || echo "  no constraints.txt: installing whatever pip resolves (make lock writes one)" >&2
  .venv/bin/pip install -q $( [ -f constraints.txt ] && printf -- '-c constraints.txt' ) -e .
fi
say "systemctl restart ${UNIT}@{ui,submit,worker} and wait for /healthz"
if [ "$DRY" = "0" ]; then
  for role in ui submit worker; do systemctl restart "${UNIT}@${role}"; done
  for _ in $(seq 1 30); do
    curl -fsS -m 3 "http://${ARMARIUM_BIND:-127.0.0.1}:${ARMARIUM_PORT:-0}/healthz" >/dev/null && break
    sleep 2
  done
  curl -fsS -m 3 "http://${ARMARIUM_BIND:-127.0.0.1}:${ARMARIUM_PORT:-0}/healthz" >/dev/null || {
    echo "${UNIT}@ui restarted but never answered /healthz: it is running broken and the doctor will say why" >&2
    exec "$REPO/deploy/doctor.sh"; }
  say "and that the queue loop reported a heartbeat"
  HEALTH="http://${ARMARIUM_BIND:-127.0.0.1}:${ARMARIUM_PORT:-0}/healthz"
  if "$PY" - "$HEALTH" <<'PYHB'
import sys
import time

import httpx

end = time.monotonic() + 60
last = None
while time.monotonic() < end:
    try:
        body = httpx.get(sys.argv[1], timeout=3.0).json()
        last = body.get("worker_age_s")
        stale = body.get("worker_stale_s")
        if last is not None and stale is not None and float(last) < float(stale):
            raise SystemExit(0)
    except (httpx.HTTPError, TypeError, ValueError) as e:
        last = repr(e)
    time.sleep(2)
print(f"  last /healthz said: worker_age_s={last}", file=sys.stderr)
raise SystemExit(1)
PYHB
  then
    echo "  worker heartbeat is fresh"
    echo "  update done: $(git_at) ($(git_where)) is running, venv restaged against constraints.txt"
  else
    echo "$UNIT@worker answers /healthz through the panel but no queue loop is beating: journalctl -u ${UNIT}@worker" >&2
    exec "$REPO/deploy/doctor.sh"
  fi
fi
say "doctor"
[ "$DRY" = "1" ] || exec "$REPO/deploy/doctor.sh"
