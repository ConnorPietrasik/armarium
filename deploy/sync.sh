#!/usr/bin/env bash
# Armarium host -> guest config sync. Deliberately NOT a copy: the guest is told what it is
# allowed to fetch (the site allowlist) and which adapters to load, by digest, through the same
# two methods the worker runs on every pass (`Worker.sync_allowlist`, `Worker.sync_adapters`).
# A script that rsynced these files instead would be a second definition of the contract, and
# the failure mode of a second definition is that one of them is wrong and both look healthy.
#
# It pushes nothing new: it *asks the guest what it holds* and asks the app what it should hold,
# and only a difference moves. `--dry-run` reports the difference and stops there, which is what
# to run before a deploy and what the doctor's `--json` consumer can call.
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"
# `ARMARIUM_ENV_FILE`: the one name for "which file is the configuration" (build.sh, local-loop.sh,
# setup.sh --env, deploy/doctor.sh, deploy/update.sh). This script pushes the allowlist and the adapters
# out of the database named in that file, so a file chosen here rather than inherited is a sync that
# reconciles one deployment's state into another deployment's guest.
ENV_FILE="${ARMARIUM_ENV_FILE:-$REPO/.env}"
if [ -f "$ENV_FILE" ]; then
  # root:armarium 0640 after deploy/setup.sh — and the machine token this script authenticates with is in
  # it, so an unreadable file is a missing privilege, not an empty allowlist to push.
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
[ -x "$PY" ] || { echo "no venv at $PY: run 'make venv' first" >&2; exit 2; }
for name in ARMARIUM_VM_IP ARMARIUM_SUBMIT_TOKEN ARMARIUM_DB ARMARIUM_STORE; do
  [ -n "${!name:-}" ] || { echo "$name is unset: this box does not know where its guest or its state are" >&2; exit 2; }
done
# Read as root, and SQLite creates what it opens — see the same guard in deploy/update.sh.
[ -f "$ARMARIUM_DB" ] || { echo "$ARMARIUM_DB does not exist: the service has never run here, and the" \
  "database is its file to create (systemctl start armarium), not this script's as root" >&2; exit 2; }
DRY=0
[ "${1:-}" = "--dry-run" ] && DRY=1

"$PY" - "$DRY" <<'PY'
import sys
from app.db import DB
from app.store import Store
from app.vm_client import VMClient, VMError
from app.worker import Worker

dry = sys.argv[1] == "1"
import os
db, store = DB.open(os.environ["ARMARIUM_DB"]), Store(os.environ["ARMARIUM_STORE"])
vm = VMClient(os.environ["ARMARIUM_VM_IP"], int(os.environ.get("ARMARIUM_GUEST_PORT", "0") or 0),
              os.environ["ARMARIUM_SUBMIT_TOKEN"])
try:
    health = vm.healthz()
except VMError as e:
    sys.exit(f"the guest is not answering on its agent port: {e.reason}")
print(f"guest agent {health.get('agent_version')}, {len(health.get('adapter_digests') or {})} adapter(s) loaded")
from app import adapters_runtime

want = dict(adapters_runtime.digest_map(db, store) or {})
have = dict(health.get("adapter_digests") or {})
stale = sorted((set(want) - set(have)) | {s for s, d in want.items() if s in have and have[s] != d})
extra = sorted(set(have) - set(want))
print(f"app expects {len(want)} adapter(s), guest holds {len(have)}; disagrees on: {stale or 'none'}")
if extra:
    # Not a sync problem: the box is loading a module this database does not have a row for. That is
    # either a quarantine the guest has not been told about or a store that moved, and a script that
    # quietly pushed 0 adapters over it would leave both sides believing they agree.
    print(f"    guest holds, this database does not: {', '.join(extra)} — quarantine it (Operations, or"
          " 'python -m app.adapters_runtime quarantine --site <id>') or restore the row")
worker = Worker(db, store, vm=vm, adapter_dir=os.environ.get("ARMARIUM_ADAPTER_DIR") or None)
if dry:
    print("--dry-run: nothing pushed")
    raise SystemExit(0)
print("allowlist:", worker.sync_allowlist() or "already agreed")
print("adapters:", worker.sync_adapters() or "already agreed")
PY
