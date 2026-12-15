#!/usr/bin/env bash
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"
ENV_FILE="${ARMARIUM_ENV_FILE:-$REPO/.env}"
if [ -f "$ENV_FILE" ]; then
  [ -r "$ENV_FILE" ] || { echo "cannot read $ENV_FILE: run this with sudo" >&2; exit 2; }
  echo "  settings from $ENV_FILE"
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in [A-Za-z_]*) ;; *) continue ;; esac
    case "$line" in *=*) ;; *) continue ;; esac
    n="${line%%=*}"; v="${line#*=}"
    v="${v%\"}"; v="${v#\"}"; v="${v%\'}"; v="${v#\'}"
    export "$n=$v"
  done < "$ENV_FILE"
fi
# The host venv is still needed: this script reads the queue out of the database directly, and the
# doctor it ends with runs from this checkout.
PY="${PYTHON:-$REPO/.venv/bin/python}"
DRY=0; REF=""
while [ $# -gt 0 ]; do case "$1" in
  --ref) REF="$2"; shift 2;; --dry-run) DRY=1; shift;;
  --unit) echo "--unit is gone: the app is three compose services now, and 'docker compose up -d' recreates" \
    "whichever changed. Roll back with --ref <previous sha>." >&2; exit 2;;
  *) echo "unknown argument: $1 (try --ref, --dry-run)" >&2; exit 2;; esac; done
[ -n "${ARMARIUM_DB:-}" ] || { echo "ARMARIUM_DB unset: refusing to update a box whose state this is not" >&2; exit 2; }
[ -f "$ARMARIUM_DB" ] || { echo "$ARMARIUM_DB does not exist: the stack has never run here. Start it" \
  "(docker compose up -d armarium-worker) — it creates its own database, and this script must not do it as root" >&2; exit 2; }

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
env_put() { # env_put <NAME> <value>: set or replace one line of .env, literally, never appending a duplicate
  python3 - "$ENV_FILE" "$1" "$2" <<'PY'
import sys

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
}
git_at() { git -C "$REPO" rev-parse --short HEAD 2>/dev/null || echo "not a git checkout"; }
git_where() {
  local ref
  ref="$(git -C "$REPO" symbolic-ref --short HEAD 2>/dev/null || true)"
  [ -n "$ref" ] && printf '%s' "$ref" || printf 'detached'
}
git_remote() { git -C "$REPO" remote get-url origin 2>/dev/null || printf 'no remote configured'; }
if [ -z "$REF" ]; then
  echo "  no --ref: rebuilding $(git_at) exactly as it stands. This script does not fetch, so if you"
  echo "  expected new code, move the checkout first (git fetch, then git checkout <ref>) or pass --ref."
fi
if [ -n "$REF" ]; then
  git rev-parse --verify "$REF" >/dev/null || { echo "$REF is not a revision in this checkout" >&2; exit 2; }
  say "git checkout $REF"
  [ "$DRY" = "1" ] || git checkout --detach "$REF"
fi
# The image tag is the checkout's sha, so the running container always says which revision it is and
# rollback is a checkout plus this script again. A dirty tree gets the same tag as a clean one, which
# is why it is named here rather than left to be discovered.
DIRTY=""
[ -n "$(git -C "$REPO" status --porcelain 2>/dev/null)" ] && DIRTY=" + local edits"
echo "  checkout: $(git_at) ($(git_where))$DIRTY from $(git_remote)"
# ARMARIUM_IMAGE_TAG comes from the checkout, not from .env: the tag that gets built is the tag that
# describes the code just checked out, and an operator who re-runs this with --ref lands on the old
# image without editing anything.
export ARMARIUM_IMAGE_TAG="$(git -C "$REPO" rev-parse --short HEAD 2>/dev/null || echo dev)"
command -v docker >/dev/null || { echo "docker is not installed here: this box cannot run the app" >&2; exit 2; }
say "docker compose build (the image installs against constraints.txt — see deploy/docker/Dockerfile)"
if [ "$DRY" = "0" ]; then
  [ -f constraints.txt ] || echo "  no constraints.txt: the image build will fail without it (make lock writes one)" >&2
  docker compose build || { echo "the image did not build: the running stack is untouched" >&2; exit 1; }
fi
say "docker compose up -d (recreates only what changed) and wait for /healthz"
if [ "$DRY" = "0" ]; then
  # .env must carry the tag being deployed *before* the up: a later bare `docker compose up -d`
  # or `make up` interpolates it, and the previous image is still on the box, so a stale tag is
  # a silent rollback. Writing it first means nothing between here and the health wait can leave
  # .env pointing at the old image.
  [ -f "$ENV_FILE" ] && env_put ARMARIUM_IMAGE_TAG "$ARMARIUM_IMAGE_TAG"
  docker compose up -d --remove-orphans || { echo "compose could not bring the stack up" >&2; exec "$REPO/deploy/doctor.sh"; }
  for _ in $(seq 1 30); do
    curl -fsS -m 3 "http://${ARMARIUM_PROBE_HOST:-127.0.0.1}:${ARMARIUM_PORT:-0}/healthz" >/dev/null && break
    sleep 2
  done
  curl -fsS -m 3 "http://${ARMARIUM_PROBE_HOST:-127.0.0.1}:${ARMARIUM_PORT:-0}/healthz" >/dev/null || {
    echo "armarium-ui was recreated but never answered /healthz: it is running broken and the doctor will say why" >&2
    exec "$REPO/deploy/doctor.sh"; }
  say "and that the queue loop reported a heartbeat"
  HEALTH="http://${ARMARIUM_PROBE_HOST:-127.0.0.1}:${ARMARIUM_PORT:-0}/healthz"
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
    echo "  update done: $(git_at) ($(git_where)) is running, image rebuilt against constraints.txt"
  else
    echo "armarium-ui answers /healthz but no queue loop is beating: docker compose logs armarium-worker" >&2
    exec "$REPO/deploy/doctor.sh"
  fi
fi
say "doctor"
[ "$DRY" = "1" ] || exec "$REPO/deploy/doctor.sh"
