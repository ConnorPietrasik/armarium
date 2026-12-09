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
# `ARMARIUM_ENV_FILE` is the one name for "which file is the configuration" in this repo (build.sh,
# local-loop.sh, setup.sh --env and deploy/doctor.sh all use it). This script reads the queue straight out
# of the database named in that file, and it does it as root, so reading a *different* file from the one
# the service loads means checking some other deployment's queue while this one is mid-chapter.
ENV_FILE="${ARMARIUM_ENV_FILE:-$REPO/.env}"
if [ -f "$ENV_FILE" ]; then
  # root:armarium 0640 after deploy/setup.sh, so without sudo this is a file that exists and says nothing
  # — and an empty environment here is a KeyError on ARMARIUM_DB out of the python below, which reads as a
  # broken script rather than as the missing privilege it is.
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
# And it has to exist. This script reads the queue as root, and SQLite creates what it opens: against a
# database the service has never started, that is a root-owned file in a directory `armarium` owns, and
# the unit then boots, binds both ports and cannot write its own queue. Creating it is the service's job.
[ -f "$ARMARIUM_DB" ] || { echo "$ARMARIUM_DB does not exist: the service has never run here. Start it" \
  "(systemctl start armarium) — it creates its own database, and this script must not do it as root" >&2; exit 2; }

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
# Which code is this update actually installing? Without `--ref` the script performs no git operation at
# all — it restages the working tree as it stands — and it never fetches, because the deploy is a checkout
# the operator moves on purpose (the same rule portcullis's own update follows: it never pulls). Both facts
# are invisible from the output, and "doing: systemctl restart" followed by "worker heartbeat is fresh" is
# exactly how an update that installed nothing gets reported as finished. So say what is checked out, and
# say what was not fetched.
git_at() { git -C "$REPO" rev-parse --short HEAD 2>/dev/null || echo "not a git checkout"; }
git_where() {
  local ref
  ref="$(git -C "$REPO" symbolic-ref --short HEAD 2>/dev/null || true)"
  [ -n "$ref" ] && printf '%s' "$ref" || printf 'detached'
}
git_remote() { git -C "$REPO" remote get-url origin 2>/dev/null || printf 'no remote configured'; }
echo "  checkout: $(git_at) ($(git_where)) from $(git_remote)"
if [ -z "$REF" ]; then
  # No backticks in a double-quoted string here, on purpose: `$( )` is how this repo writes a command it
  # means, and a backtick pair inside "..." runs a command as whoever is running the script (root) and
  # pastes its output into the message. That is AGENTS rule 6a's bug, one line further along.
  echo "  no --ref: restaging $(git_at) exactly as it stands. This script does not fetch, so if you"
  echo "  expected new code, move the checkout first (git fetch, then git checkout <ref>) or pass --ref."
fi
if [ -n "$REF" ]; then
  git rev-parse --verify "$REF" >/dev/null || { echo "$REF is not a revision in this checkout" >&2; exit 2; }
  say "git checkout $REF"
  [ "$DRY" = "1" ] || git checkout --detach "$REF"
fi
# `-c constraints.txt`: an update that restages the package must not also upgrade the web framework
# under it. The ranges in pyproject.toml say what the app accepts; the constraints say what was tested,
# and an update is the moment those two could otherwise disagree.
say ".venv/bin/pip install -c constraints.txt -e . (restage the app package)"
if [ "$DRY" = "0" ]; then
  [ -f constraints.txt ] || echo "  no constraints.txt: installing whatever pip resolves (make lock writes one)" >&2
  .venv/bin/pip install -q $( [ -f constraints.txt ] && printf -- '-c constraints.txt' ) -e .
fi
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
  # ...and the queue loop has to be inside it. `/healthz` answers from the listener, so a unit that came
  # up with two listeners and a dead worker used to pass this check and then do nothing all night; the
  # heartbeat is the second question, and it is the one that asks whether anybody is at work.
  say "and that the queue loop reported a heartbeat"
  HEALTH="http://${ARMARIUM_BIND:-127.0.0.1}:${ARMARIUM_PORT:-0}/healthz"
  if "$PY" - "$HEALTH" <<'PYHB'
import sys
import time

import httpx

# /healthz answers `worker_age_s`: how long ago the queue loop last passed, or null until one has.
# A unit that comes up with two listeners and no worker passes every HTTP check there is, so this is
# the check that asks whether anything is actually going to read the queue.
end = time.monotonic() + 60
last = None
while time.monotonic() < end:
    try:
        body = httpx.get(sys.argv[1], timeout=3.0).json()
        last = body.get("worker_age_s")
        if last is not None and float(last) < 120:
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
    echo "$UNIT answers /healthz but the worker heartbeat is missing or old: journalctl -u $UNIT" >&2
    exec "$REPO/deploy/doctor.sh"
  fi
fi
say "doctor"
[ "$DRY" = "1" ] || exec "$REPO/deploy/doctor.sh"
