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
[ -x "$PY" ] || { echo "no venv at $PY: run 'make venv' first" >&2; exit 2; }
for name in ARMARIUM_VM_IP ARMARIUM_SUBMIT_TOKEN ARMARIUM_DB ARMARIUM_STORE; do
  [ -n "${!name:-}" ] || { echo "$name is unset: this box does not know where its guest or its state are" >&2; exit 2; }
done
[ -f "$ARMARIUM_DB" ] || { echo "$ARMARIUM_DB does not exist: the service has never run here, and the" \
  "database is its file to create (systemctl start armarium@worker), not this script's as root" >&2; exit 2; }
DRY=0
[ "${1:-}" = "--dry-run" ] && DRY=1

"$PY" - "$DRY" <<'PY'
import sys

from app.db import DB
from app.env import DEFAULT_GUEST_PORT
from app.store import Store
from app.vm_client import VMClient, VMError
from app.worker import Worker

dry = sys.argv[1] == "1"
import os
db, store = DB.open(os.environ["ARMARIUM_DB"]), Store(os.environ["ARMARIUM_STORE"])
vm = VMClient(os.environ["ARMARIUM_VM_IP"], int(os.environ.get("ARMARIUM_GUEST_PORT") or DEFAULT_GUEST_PORT),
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
    print(f"    guest holds, this database does not: {', '.join(extra)} — quarantine it (Operations, or"
          " 'python -m app.adapters_runtime quarantine --site <id>') or restore the row")
worker = Worker(db, store, vm=vm, adapter_dir=os.environ.get("ARMARIUM_ADAPTER_DIR") or None)
if dry:
    print("--dry-run: nothing pushed")
    raise SystemExit(0)
print("allowlist:", worker.sync_allowlist() or "already agreed")
print("adapters:", worker.sync_adapters() or "already agreed")
PY
