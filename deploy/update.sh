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
DRY=0; REF=""; STACK_TOUCHED=0; DEPS_MAX_AGE_ARG=""
while [ $# -gt 0 ]; do case "$1" in
  --ref)
    if [ $# -lt 2 ] || [ -z "$2" ]; then echo "--ref needs a revision (try --ref <sha>)" >&2; exit 2; fi
    REF="$2"; shift 2;;
  --deps-max-age)
    if [ $# -lt 2 ] || [ -z "$2" ]; then echo "--deps-max-age needs a value (try --deps-max-age <positive integer>)" >&2; exit 2; fi
    DEPS_MAX_AGE_ARG="$2"; shift 2;;
  --dry-run) DRY=1; shift;;
  --unit) echo "--unit is gone: the app is three compose services now, and 'docker compose up -d' recreates" \
    "whichever changed. Roll back with --ref <previous sha>." >&2; exit 2;;
  *) echo "unknown argument: $1 (try --ref, --dry-run, --deps-max-age)" >&2; exit 2;; esac; done
if [ "$DRY" = "0" ]; then
  # Deps age floor (Servitor's IMAGE_MAX_AGE_DAYS, default 7): computed immediately after
  # argument parsing, before the DB / in-flight / docker / --ref preflights, the precondition
  # doctor and any git checkout, so a bad value is reported as itself and the helper still
  # exists when --ref moves to a sha that predates it. Exported before the first build so a
  # rollback rebuild gets the same bucket. --deps-max-age beats .env/shell; otherwise .env
  # (loaded above) beats shell, then 7.
  if [ -n "$DEPS_MAX_AGE_ARG" ]; then ARMARIUM_DEPS_MAX_AGE_DAYS="$DEPS_MAX_AGE_ARG"; else ARMARIUM_DEPS_MAX_AGE_DAYS="${ARMARIUM_DEPS_MAX_AGE_DAYS:-7}"; fi
  if ! ARMARIUM_DEPS_BUCKET="$("$REPO/deploy/deps_bucket.sh" "$ARMARIUM_DEPS_MAX_AGE_DAYS")"; then exit 2; fi
  export ARMARIUM_DEPS_BUCKET
  echo "  deps bucket $ARMARIUM_DEPS_BUCKET (deps re-resolve every $ARMARIUM_DEPS_MAX_AGE_DAYS days, or on a pyproject edit)"
fi
[ -n "${ARMARIUM_DB:-}" ] || { echo "ARMARIUM_DB unset: refusing to update a box whose state this is not" >&2; exit 2; }
[ -f "$ARMARIUM_DB" ] || { echo "$ARMARIUM_DB does not exist: the stack has never run here. Start it" \
  "(docker compose up -d armarium-worker) — it creates its own database, and this script must not do it as root" >&2; exit 2; }

RUNNING=$("$PY" - <<'PY'
import os, sqlite3
db = sqlite3.connect(os.environ["ARMARIUM_DB"], timeout=5)
print(db.execute("select count(*) from agent_runs where state in ('dispatched','running')").fetchone()[0])
PY
) || { echo "cannot read agent_runs from $ARMARIUM_DB with $PY: preflight, not an in-flight gate (exit 2)" >&2; exit 2; }
case "$RUNNING" in ''|*[!0-9]*) echo "cannot read agent_runs from $ARMARIUM_DB with $PY: unexpected reply $RUNNING (exit 2)" >&2; exit 2;; esac
if [ "$RUNNING" != "0" ]; then
  echo "$RUNNING agent run(s) in flight: an update would restart the app under a model that is " \
       "still answering. Wait for the queue to drain (Operations -> queue), then run this again." >&2
  exit 1
fi
# Usage/preflight validation, before the precondition doctor runs: a bad --ref or a missing docker
# must be reported as itself, not masked by a slow doctor run (exit 2: nothing was touched).
command -v docker >/dev/null || { echo "docker is not installed here: this box cannot run the app" >&2; exit 2; }
if [ -n "$REF" ]; then
  git rev-parse --verify "${REF}^{commit}" >/dev/null || { echo "$REF is not a commit in this checkout" >&2; exit 2; }
fi
say() { if [ "$DRY" = "1" ]; then echo "would: $*"; else echo "doing: $*"; fi; }
wait_healthz() { # 0 once /healthz answers; the caller decides what a failure means
  local _i
  for _i in $(seq 1 30); do
    curl -fsS -m 3 "http://${ARMARIUM_PROBE_HOST:-127.0.0.1}:${ARMARIUM_PORT:-8790}/healthz" >/dev/null && return 0
    sleep 2
  done
  curl -fsS -m 3 "http://${ARMARIUM_PROBE_HOST:-127.0.0.1}:${ARMARIUM_PORT:-8790}/healthz" >/dev/null
}
heartbeat_ok() { # 0 once a queue loop reports a fresh beat through /healthz
  "$PY" - "http://${ARMARIUM_PROBE_HOST:-127.0.0.1}:${ARMARIUM_PORT:-8790}/healthz" <<'PYHB'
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
}
preserve_previous_image() { # tag armarium:$PREV_SHA as armarium:rollback-$PREV_SHA, before any build
  [ -n "${PREV_SHA:-}" ] || return 0
  docker image inspect "armarium:$PREV_SHA" >/dev/null 2>&1 || return 0
  docker image tag "armarium:$PREV_SHA" "armarium:rollback-$PREV_SHA"
}
rollback_to() { # rollback_to <sha>: restore the previous checkout and its image
  local sha="$1" current_tag="${ARMARIUM_IMAGE_TAG:-}"
  echo "  rolling back to $sha" >&2
  git -C "$REPO" checkout --detach "$sha" || return 1
  export ARMARIUM_IMAGE_TAG="$sha"
  if [ -f "$ENV_FILE" ]; then env_put ARMARIUM_IMAGE_TAG "$sha" || return 1; fi
  if docker image inspect "armarium:rollback-$sha" >/dev/null 2>&1; then
    # A build of this same sha overwrote armarium:$sha; the preserved copy is the previous build.
    docker image tag "armarium:rollback-$sha" "armarium:$sha" || return 1
  elif [ "$sha" != "$current_tag" ] && docker image inspect "armarium:$sha" >/dev/null 2>&1; then
    : # distinct tag, never overwritten by this update
  else
    docker compose build || return 1
  fi
  docker compose up -d --remove-orphans || return 1
  wait_healthz || return 1
  heartbeat_ok || return 1
  return 0
}
fail_update() { # the new code did not verify: restore what was running, then say so (4 = restored, doctor green or WARN only; 5 = not)
  echo "update to $(git_at) did not verify" >&2
  if [ "${STACK_TOUCHED:-0}" = "0" ]; then
    # Only `docker compose build` can fail before the up: nothing was started or stopped, so
    # there is nothing to roll back to. Exit 2 (running stack untouched — the --ref checkout may
    # already have moved), not 5 (broken stack).
    echo "  the image did not build: the running stack is untouched" >&2
    exit 2
  fi
  if [ -z "${PREV_SHA:-}" ]; then
    echo "  no previous image recorded in .env (ARMARIUM_IMAGE_TAG): cannot roll back" >&2
    "$REPO/deploy/doctor.sh" || true
    exit 5
  fi
  if rollback_to "$PREV_SHA"; then
    echo "  rolled back to $PREV_SHA (health + heartbeat); running the doctor on it" >&2
    rb_rc=0; "$REPO/deploy/doctor.sh" || rb_rc=$?
    if [ "$rb_rc" -eq 0 ]; then
      echo "  rolled back to $PREV_SHA and it verifies (health + heartbeat + doctor): the update is reverted, not half-applied" >&2
      exit 4
    fi
    if [ "$rb_rc" -eq 1 ]; then
      echo "  rolled back to $PREV_SHA: health + heartbeat ok, doctor WARN only (exit 1) — keeping $PREV_SHA" >&2
      exit 4
    fi
    echo "  the rollback to $PREV_SHA answers /healthz but its doctor FAILs (exit $rb_rc): docker compose ps / logs" >&2
    exit 5
  fi
  echo "  the rollback to $PREV_SHA did not verify either: docker compose ps / logs" >&2
  "$REPO/deploy/doctor.sh" || true
  exit 5
}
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
# The image running before this update: the rollback target if the new one does not verify. It
# comes from .env (the tag the last successful up wrote), not from HEAD — an operator who moved
# the checkout first has already overwritten HEAD with the new sha, and a same-sha rebuild would
# overwrite the previous image under the same tag. preserve_previous_image() tags that image
# aside before any build runs, so rollback_to() has something to restore in both cases.
PREV_SHA=""
if [ -n "${ARMARIUM_IMAGE_TAG:-}" ] && git rev-parse --verify "${ARMARIUM_IMAGE_TAG}^{commit}" >/dev/null 2>&1; then
  PREV_SHA="$ARMARIUM_IMAGE_TAG"
fi
PREV_COMMIT=""
if [ -n "$PREV_SHA" ]; then
  PREV_COMMIT="$(git rev-parse --verify "${PREV_SHA}^{commit}" 2>/dev/null || true)"
fi
TARGET_COMMIT=""
if [ -n "$REF" ]; then
  TARGET_COMMIT="$(git rev-parse --verify "${REF}^{commit}" 2>/dev/null || true)"
else
  TARGET_COMMIT="$(git rev-parse --verify 'HEAD^{commit}' 2>/dev/null || true)"
fi
# A rollback is a move to the running sha or an older one: gating it on the doctor of the stack
# it replaces would refuse exactly the recovery the operator is asking for.
IS_ROLLBACK=0
if [ -n "$TARGET_COMMIT" ] && [ -n "$PREV_COMMIT" ] && git merge-base --is-ancestor "$TARGET_COMMIT" "$PREV_COMMIT" 2>/dev/null; then
  IS_ROLLBACK=1
fi
# Precondition, before anything is touched: a pre-existing FAIL would make a post-update failure
# unreadable, so refuse rather than revert a healthy stack over it (Portcullis's 08-update
# precondition, same shape). A WARN (exit 1) is not a failure: it does not block.
#
# A forward update is judged from the running image's own code (PREV_SHA, in a throwaway
# worktree), never from the checkout about to replace it — an operator who moved the checkout
# first would otherwise be gated on the new doctor against the old stack. A rollback skips
# the precondition entirely; the final doctor after the up is its gate.
if [ "$DRY" = "1" ]; then
  say "doctor (precondition)"
elif [ "$IS_ROLLBACK" = "1" ]; then
  echo "  target is the running image or an older sha: skipping the precondition doctor — the final doctor gates" >&2
else
  pre_rc=0
  if [ -n "$PREV_COMMIT" ]; then
    pre_dir="$(mktemp -d)" || { echo "cannot make a scratch directory for the precondition doctor (exit 2)" >&2; exit 2; }
    pre_wt="$pre_dir/worktree"
    if ! git worktree add --detach "$pre_wt" "$PREV_COMMIT" >/dev/null 2>&1; then
      rm -rf "$pre_dir"
      echo "cannot check out $PREV_SHA for the precondition doctor: refusing rather than judging the running stack with the new code" >&2
      exit 2
    fi
    ARMARIUM_ENV_FILE="$ENV_FILE" ARMARIUM_REPO="$REPO" ARMARIUM_REPO_ENV="$ENV_FILE" PYTHON="$PY" \
      "$pre_wt/deploy/doctor.sh" || pre_rc=$?
    git worktree remove --force "$pre_wt" >/dev/null 2>&1 || rm -rf "$pre_wt"
    git worktree prune >/dev/null 2>&1 || true
    rm -rf "$pre_dir"
  else
    "$REPO/deploy/doctor.sh" || pre_rc=$?
  fi
  if [ "$pre_rc" -eq 1 ]; then
    echo "  doctor WARN before the update: proceeding — a warning is not a failure" >&2
  elif [ "$pre_rc" -ne 0 ]; then
    echo "doctor FAIL before the update (exit $pre_rc): nothing was touched; fix it, then re-run" >&2
    exit 6
  fi
fi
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
  say "git checkout $REF"
  if [ "$DRY" = "0" ]; then git checkout --detach "$REF" || { echo "cannot check out $REF (dirty tree?): preflight, nothing was started (exit 2)" >&2; exit 2; }; fi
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
say "docker compose build (deps float within pyproject.toml's ranges when the bucket rolls over or pyproject changes — see deploy/docker/Dockerfile)"
if [ "$DRY" = "0" ]; then
  preserve_previous_image || { echo "could not preserve the previous image for rollback: aborting before the build" >&2; exit 2; }
  docker compose build || fail_update
fi
say "docker compose up -d (recreates only what changed) and wait for /healthz"
if [ "$DRY" = "0" ]; then
  # .env must carry the tag being deployed *before* the up: a later bare `docker compose up -d`
  # or `make up` interpolates it, and the previous image is still on the box, so a stale tag is
  # a silent rollback. Writing it first means nothing between here and the health wait can leave
  # .env pointing at the old image.
  if [ -f "$ENV_FILE" ]; then env_put ARMARIUM_IMAGE_TAG "$ARMARIUM_IMAGE_TAG" || { echo "cannot write ARMARIUM_IMAGE_TAG to $ENV_FILE: preflight, the stack was not touched (exit 2)" >&2; exit 2; }; fi
  STACK_TOUCHED=1
  docker compose up -d --remove-orphans || fail_update
  wait_healthz || fail_update
  say "and that the queue loop reported a heartbeat"
  heartbeat_ok || fail_update
  echo "  worker heartbeat is fresh"
  echo "  update done: $(git_at) ($(git_where)) is running (deps re-resolved if the bucket rolled over or pyproject changed)"
fi
say "doctor"
if [ "$DRY" = "1" ]; then
  :
else
  final_rc=0; "$REPO/deploy/doctor.sh" || final_rc=$?
  if [ "$final_rc" -eq 1 ]; then
    echo "doctor WARN only (exit 1): keeping $(git_at) — a warning is not a failure" >&2
    exit 3
  fi
  [ "$final_rc" -eq 0 ] || fail_update
fi
