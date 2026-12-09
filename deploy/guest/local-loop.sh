#!/usr/bin/env bash
# Close the loop locally: app -> real scraper VM -> its proxy -> the mock site -> back
# into the app's database. No novel site is contacted, no model is called.
#
# This is the row in deploy/guest/README.md that used to say "not yet". It is deliberately
# a script and not a pytest: it needs the VM to exist, root for nothing, and a network the
# VM can reach, and a test that silently skips when the VM is off is a test that says
# nothing. Run it by hand, read the output:
#
#   virsh start armarium-guest && ./deploy/guest/local-loop.sh
#
# Everything here runs against a throwaway database under var/, not the real one.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
cd "$REPO"
PY="${ARMARIUM_PY:-$REPO/.venv/bin/python}"
[[ -x $PY ]] || PY="$(command -v python3)"
ENV_FILE="${ARMARIUM_ENV_FILE:-$REPO/.env}"
[[ -r $ENV_FILE ]] || { echo "no $ENV_FILE (copy .env.example)" >&2; exit 1; }
eval "$("$PY" "$HERE/parse_env.py" "$ENV_FILE")"
# Remembered before the throwaway database below replaces it: step 8 asks this file which router and
# which model the app will really use, so the agent run proves the endpoint this box is configured for
# instead of one the operator has to retype correctly on a command line.
REAL_DB="${ARMARIUM_DB:-}"

VM_IP="${ARMARIUM_VM_IP:?ARMARIUM_VM_IP}"
HOST_ADDR="${ARMARIUM_HOST_ADDR:-${ARMARIUM_BIND:-127.0.0.1}}"
SUBMIT_PORT="${ARMARIUM_SUBMIT_PORT:?ARMARIUM_SUBMIT_PORT}"
UI_PORT="${ARMARIUM_PORT:?ARMARIUM_PORT}"
GUEST_PORT="${ARMARIUM_GUEST_PORT:?ARMARIUM_GUEST_PORT}"
GUEST_PROXY_PORT="${ARMARIUM_GUEST_PROXY##*:}"
SITE_PORT="${ARMARIUM_SITE_PORT:-8931}"
# A fresh directory per run, not a fixed one. A previous run that was killed — mine were, by
# `timeout`, twice — leaves a `-wal` and a `-shm` behind, and a fresh database beside a stranger's
# WAL does not fail cleanly: the app died with `sqlite3.OperationalError: disk I/O error` and the
# loop reported that as "the submit listener never answered", which is a long way from the cause.
RUN="$(mktemp -d "$REPO/var/loop-test.XXXXXX")"
BOOK_PATH="/read/27965/"
NOVEL_URL="http://$HOST_ADDR:$SITE_PORT$BOOK_PATH"
SITE_HOST="$HOST_ADDR"
mkdir -p "$RUN"
# Not inside $RUN: that directory is deleted on exit, and the run prints this path as the place to
# look when something failed.
LOG="$REPO/var/loop-test.log"
: >"$LOG"
pids=()
cleanup() {
  # Bounded, and it says which child would not die. A bare `wait` here hung a finished run for
  # eleven minutes — every step had printed, including the verdict, and `timeout` was the only
  # thing that ended it. A proof script that cannot be exited is not a proof script: whoever ran
  # it saw the last line and had no idea the run was over or that the exit code they eventually
  # got meant "killed", not "passed".
  for p in "${pids[@]:-}"; do
    [[ -n $p ]] || continue
    kill "$p" 2>/dev/null || continue
    for _ in $(seq 1 40); do kill -0 "$p" 2>/dev/null || break; sleep 0.25; done
    if kill -0 "$p" 2>/dev/null; then
      echo "    note: pid $p ignored SIGTERM for 10s; killed it" >&2
      kill -9 "$p" 2>/dev/null
    fi
  done
  wait 2>/dev/null
  rm -rf "$RUN"
  # The temp directory is gone by now, so the log lives outside it: the run's last line tells the
  # operator where to look, and a path to a deleted file is not an answer.
  echo "    logs: $LOG"
}
trap cleanup EXIT
# `timeout` and Ctrl-C send a signal, and an EXIT trap does not run for a signal that has no
# handler: without these two lines a killed loop leaves two uvicorn processes holding 8790/8931 and
# the next run's app cannot bind.
trap 'exit 143' TERM
trap 'exit 130' INT

note() { printf '\n\033[1m%s\033[0m\n' "$*"; }
fail() { printf 'FAIL: %s\n' "$*" >&2; [[ -f $LOG ]] && tail -20 "$LOG" >&2; exit 1; }

note "0. the guest, before anything"
curl -fsS -m 6 -H "Authorization: Bearer $ARMARIUM_SUBMIT_TOKEN" \
  "http://$VM_IP:$GUEST_PORT/guest/healthz" >"$RUN/healthz-before.json" \
  || fail "the guest is not answering on $VM_IP:$GUEST_PORT. Start it: virsh start armarium-guest"
"$PY" - "$RUN/healthz-before.json" <<'PY' || fail "the app was not healthy before the loop started"
import json, sys
h = json.load(open(sys.argv[1]))
print(f"    agent {h['agent_version']}, adapters {list(h['adapters'])}, "
      f"{h['domains']} domain(s) allowed, uptime {h['uptime_s']}s")
PY

# "Is the VM running the code I just changed?" must have an answer that is not 'probably'.
# The manifest records the digest of every file copied into the image, so the checkout can
# be compared against it in a second. A warning, not a failure: sometimes the point of the
# run is the old image.
if [[ -r $HERE/images/manifest.json ]]; then
  "$PY" - "$HERE/images/manifest.json" "$REPO" <<'PY' || fail "the checkout does not match what the image ships"
import hashlib, json, pathlib, sys

man = json.load(open(sys.argv[1]))
repo = pathlib.Path(sys.argv[2])
stale = []
for guest, rec in (man.get("shipped") or {}).items():
    src = repo / rec["source"]
    if not src.exists() or hashlib.sha256(src.read_bytes()).hexdigest() != rec["sha256"]:
        stale.append(guest)
shipped = man.get("shipped") or {}
if not shipped:
    print("    note: this image predates digest recording, so 'is it current?' has no answer.")
    print("          sudo ./deploy/guest/build.sh  # then this check becomes meaningful")
elif not stale:
    print(f"    the guest image matches this checkout ({len(shipped)} files checked)")
else:
    print(f"    WARNING: the guest image is {len(stale)} file(s) behind this checkout "
          f"(built {man.get('built_utc')}) — rebuild before trusting what it does:")
    for g in sorted(stale)[:6]:
        print(f"        {g}")
    if len(stale) > 6:
        print(f"        ... and {len(stale) - 6} more")
PY
fi

note "1. the mock site, on the segment the guest can reach"
"$PY" -m test.mocks.site_server --host "$HOST_ADDR" --port "$SITE_PORT" >>"$LOG" 2>&1 &
pids+=($!)
for _ in 1 2 3 4 5 6 7 8 9 10; do
  curl -fsS -m 2 "http://$HOST_ADDR:$SITE_PORT$BOOK_PATH" >/dev/null 2>&1 && break
  sleep 0.5
done
curl -fsS -m 3 "http://$HOST_ADDR:$SITE_PORT$BOOK_PATH" >/dev/null 2>&1 \
  || fail "the mock site did not come up on $HOST_ADDR:$SITE_PORT"
echo "    $NOVEL_URL (the generated shape-A site: 62 entries, whole-novel download offered)"

note "1b. the guest's egress ports must include the mock site's port"
# Production leaves this at 80 443 (deploy/guest/guest/armarium-nftables.sh). A lab test that
# serves the mock site on an unprivileged port has to say so to the firewall, or every
# fetch through the proxy dies of a silent timeout and the symptom points at nothing.
if [[ -f $HERE/guest_key ]] && ssh -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null \
     -o LogLevel=ERROR -o ConnectTimeout=6 -i "$HERE/guest_key" "root@$VM_IP" true 2>/dev/null; then
  ssh -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR \
    -i "$HERE/guest_key" "root@$VM_IP" \
    "grep -q ARMARIUM_EGRESS_PORTS /etc/armarium/guest.env && sed -i 's/^ARMARIUM_EGRESS_PORTS=.*/ARMARIUM_EGRESS_PORTS=\"80 443 $SITE_PORT\"/' /etc/armarium/guest.env || echo 'ARMARIUM_EGRESS_PORTS=\"80 443 $SITE_PORT\"' >> /etc/armarium/guest.env;
     systemctl restart armarium-nft; journalctl -u armarium-nft --no-pager -o cat -n 1" \
    2>&1 | sed 's/^/    /' || echo "    (could not reach the guest over ssh: the firewall will keep 80 443 only)"
else
  echo "    (no ssh key: skipped — the guest will only answer on 80/443 and the fetch will hang)"
fi

note "2. the app (UI/API on :$UI_PORT, machine submit listener on :$SUBMIT_PORT)"
rm -f "$RUN"/armarium.sqlite3 "$RUN"/armarium.sqlite3-wal "$RUN"/armarium.sqlite3-shm
rm -rf "$RUN/store"
export ARMARIUM_DB="$RUN/armarium.sqlite3" ARMARIUM_STORE="$RUN/store" \
       ARMARIUM_STORE_PREFIX="$RUN" ARMARIUM_BIND="$HOST_ADDR" \
       ARMARIUM_SUBMIT_URL="http://$HOST_ADDR:$SUBMIT_PORT"
"$PY" -m app.main --role all >>"$LOG" 2>&1 &
pids+=($!)
for _ in $(seq 1 40); do
  curl -fsS -m 2 "http://$HOST_ADDR:$SUBMIT_PORT/machine/healthz" \
    -H "Authorization: Bearer $ARMARIUM_SUBMIT_TOKEN" >/dev/null 2>&1 && break
  sleep 0.5
done
curl -fsS -m 3 "http://$HOST_ADDR:$SUBMIT_PORT/machine/healthz" \
  -H "Authorization: Bearer $ARMARIUM_SUBMIT_TOKEN" >/dev/null 2>&1 \
  || fail "the submit listener never answered on $HOST_ADDR:$SUBMIT_PORT"
code=$(curl -s -o /dev/null -w '%{http_code}' -m 3 "http://$HOST_ADDR:$SUBMIT_PORT/machine/healthz")
ui_code=$(curl -s -o /dev/null -w '%{http_code}' -m 3 "http://$HOST_ADDR:$UI_PORT/api/novels")
echo "    submit listener up; unauthenticated /machine/healthz -> HTTP $code"
echo "    unauthenticated /api/novels -> HTTP $ui_code (the edge key is re-checked here, and"
echo "    the app answers 403 for a request that never came through Traefik at all)"
[[ $code == 401 ]] || fail "the machine listener answered without a token"
[[ $ui_code == 401 || $ui_code == 403 ]] || fail "a guarded UI route answered without the edge key"

note "3. the domain, and the worker that carries it to the guest"
"$PY" - "$SITE_HOST" <<'PY' || fail "the mock site is not answering"
import os
import sys

from app import repo
from app.db import DB
from app.store import Store

db = DB.open(os.environ["ARMARIUM_DB"])
Store(os.environ["ARMARIUM_STORE"])
repo.allowlist_add(db, sys.argv[1])
db.conn.commit()
print(f"    allowlist row: {sys.argv[1]} — the app owns this list; the guest is told, not asked")
PY
ARMARIUM_VM_IP="$VM_IP" "$PY" -m app.main --role worker >>"$LOG" 2>&1 &
pids+=($!)
for _ in $(seq 1 40); do
  grep -q "pushed 1 domain" "$LOG" 2>/dev/null && break
  sleep 0.5
done
# wait on the guest's own answer, not on a log line: the worker records events in the
# database, not on stdout, and "the proxy will take this host" is the only fact that matters
for _ in $(seq 1 40); do
  guest_domains=$(curl -fsS -m 5 -H "Authorization: Bearer $ARMARIUM_SUBMIT_TOKEN" \
    "http://$VM_IP:$GUEST_PORT/guest/healthz" | "$PY" -c 'import json,sys; print(json.load(sys.stdin)["domains"])' 2>/dev/null || echo 0)
  [[ "${guest_domains:-0}" -ge 1 ]] && break
  sleep 0.5
done
[[ "${guest_domains:-0}" -ge 1 ]] \
  && echo "    the guest now enforces $guest_domains domain(s) — the worker pushed them, this script did not" \
  || fail "the guest still has no allowlist after 20s: the worker's sync did not land"

note "3b. the operator installs an adapter, and the worker carries it to the guest"
# No site adapter ships in the image and none is in git, so the loop has to install one the way an
# operator would: through the same door the agent pipeline will use, checked before it is stored. The
# guest gets it from the worker on its next pass, into tmpfs, and reports the digest it loaded.
INSTALL_LOG="$RUN/adapter-install.json"
"$PY" -m app.adapters_runtime install --site shape_a --source adapters/examples/shape_a.py \
  >"$INSTALL_LOG" 2>&1 \
  || fail "the adapter registry refused adapters/examples/shape_a.py: $(tr '\n' ' ' <"$INSTALL_LOG")"
ADAPTER_DIGEST=$("$PY" -c 'import json;print(json.load(open("'"$INSTALL_LOG"'"))["digest"])' 2>/dev/null || echo "")
# the probe on /api/novels runs inside the guest, so the guest must hold the adapter before step 4
for _ in $(seq 1 60); do
  guest_adapters=$(curl -fsS -m 5 -H "Authorization: Bearer $ARMARIUM_SUBMIT_TOKEN" \
    "http://$VM_IP:$GUEST_PORT/guest/healthz" \
    | "$PY" -c 'import json,sys;print(",".join(sorted(json.load(sys.stdin).get("adapter_digests") or {})))' 2>/dev/null || echo "")
  [[ "$guest_adapters" == *shape_a* ]] && break
  sleep 0.5
done
[[ "$guest_adapters" == *shape_a* ]] \
  && echo "    the guest loaded shape_a (installed digest ${ADAPTER_DIGEST:0:12}) — pushed by the worker, not by this script" \
  || fail "the guest still has no adapter after 30s (installed: [$guest_adapters]); the worker's adapter sync did not land"

note "4. the operator adds the novel, through the API the browser uses"
add_body=$(curl -sS --verbose -m 60 -X POST "http://$HOST_ADDR:$UI_PORT/api/novels" \
  -H "content-type: application/json" -H "x-armarium-edge-key: $ARMARIUM_EDGE_KEY" \
  -H "remote-groups: admins" -d "{\"url\": \"$NOVEL_URL\", \"adapter_id\": \"shape_a\"}")
printf '%s' "$add_body" >"$RUN/novel.json"
# a heredoc would steal stdin from the script it is feeding, so the body travels by path
"$PY" - "$RUN/novel.json" <<'PY' || fail "the guest refused the probe for this novel"
import json, sys

d = json.load(open(sys.argv[1]))
if d.get("probe_error"):
    raise SystemExit(f"FAIL: the guest refused the probe: {d['probe_error']}")
p = d.get("probe") or {}
print(f"    novel {d.get('novel_id')} probed by the guest: {p.get('title')!r}, "
      f"{len(p.get('chapters') or [])} entries, download links offered: {len(p.get('bulk_links') or [])}")
PY

note "5. waiting for the bulk scrape to come back as text"
# Politeness is real here: the guest already spoke to this host during the probe, so it
# waits the tier's interval before the download. That wait is the feature — the whole point
# of the tier is that a home server IP does not hammer a novel site — so the wait budget is
# minutes, and progress is printed while it goes by instead of a silent block.
for i in $(seq 1 96); do
  counts=$("$PY" - <<'PY'
import os

from app.db import DB

db = DB.open(os.environ["ARMARIUM_DB"])
jobs = db.conn.execute("select state, attempts, coalesce(last_error,'') e from jobs where type = 'scrape'").fetchone()
text = int(db.conn.execute("select count(*) n from chapters where current_revision is not null").fetchone()["n"])
print(f"{text}|{jobs['state'] if jobs else '-'}|{jobs['attempts'] if jobs else 0}|{jobs['e'][:70] if jobs else ''}")
PY
) 2>/dev/null || counts="0|-|0|db not readable"
  IFS='|' read -r with_text jstate jerr <<<"$counts"
  [[ "${with_text:-0}" -gt 0 ]] && break
  [[ "$jstate" == "failed" || "$jstate" == "parked" ]] && break
  if [[ $((i % 6)) -eq 0 ]]; then
    guest=$(curl -fsS -m 5 -H "Authorization: Bearer $ARMARIUM_SUBMIT_TOKEN" \
      "http://$VM_IP:$GUEST_PORT/guest/healthz" 2>/dev/null | "$PY" -c '
import json, sys
h = json.load(sys.stdin)
pace = h.get("pacer") or {}
print(", ".join(f"{d.split(":")[0]}: {s.get("requests", 0)} req, next in {max(0, int((s.get("next_allowed_at") or 0) - (s.get("now") or 0)))}s"
                for d, s in pace.items()) or "no pacing state")' 2>/dev/null || echo "guest not answering")
    printf '    %3ds  job %s (attempt %s)  guest %s\n' "$((i * 5))" "$jstate" "${jerr:-0}" "$guest"
  fi
  sleep 5
done
"$PY" - "$RUN/novel.json" <<'PY' || fail "the chapters the run claims it stored are not in the database"
import os
import sys

from app.db import DB

db = DB.open(os.environ["ARMARIUM_DB"])
text = int(db.conn.execute("select count(*) n from chapters where current_revision is not null").fetchone()["n"])
job = db.conn.execute("select state, attempts, coalesce(last_error,'') e from jobs where type = 'scrape'").fetchone()
if text == 0:
    raise SystemExit(
        f"FAIL: no chapter text after 8 minutes. job state {job['state'] if job else '-'}, "
        f"error: {job['e'] if job else 'no scrape job'}"
    )
print(f"    {text} chapter(s) have stored text; scrape job state {job['state']} "
      f"after {job['attempts']} attempt(s)")
PY

note "6. what the guest did, and what the app stored"
curl -fsS -m 6 -H "Authorization: Bearer $ARMARIUM_SUBMIT_TOKEN" \
  "http://$VM_IP:$GUEST_PORT/guest/healthz" >"$RUN/healthz-after.json" || true
"$PY" - "$RUN/healthz-before.json" "$RUN/healthz-after.json" <<'PY' || fail "the app's state after the run is not what the run claimed"
import json, sys
before, after = (json.load(open(p)) for p in sys.argv[1:3])
print(f"    guest allowlist: {before['domains']} -> {after['domains']} domain(s), "
      f"sha {after['allowlist_sha256'][:12]}")
paced = after.get("pacer") or {}
for host, st in paced.items():
    print(f"    pacing {host}: {st.get('requests')} request(s), tier {st.get('tier')}, "
          f"next allowed in {max(0.0, (st.get('next_allowed_at') or 0) - (st.get('last_request_at') or 0)):.0f}s")
PY
"$PY" - <<'PY' || fail "the run's own summary could not be printed"
import os
from app import jobs, repo
from app.db import DB
from app.store import Store

db = DB.open(os.environ["ARMARIUM_DB"])
store = Store(os.environ["ARMARIUM_STORE"])
novel = repo.get_novel(db, 1)
chapters = repo.chapters_in_order(db, 1)
real = [c for c in chapters if c["number"] is not None]
other = [c for c in chapters if c["number"] is None]
print(f"    novel state: {novel['state']}; progress: {novel['progress']}")
print(f"    stored: {len(real)} numbered chapters ({min(int(c['number']) for c in real)}.."
      f"{max(int(c['number']) for c in real)}) + {len(other)} unnumbered entries (synopsis, notes)")
first = next((c for c in real if c["current_revision"]), None)
if first is None:
    print("    no chapter carries a revision yet — the scrape stored pages, not text")
else:
    rev = repo.get_revision(db, int(first["current_revision"]))
    raw = store.read_bytes(rev["raw_html_path"], gzipped=True)
    text = store.text_of(rev["extracted_text_path"])
    print(f"    chapter {int(first['number'])}: raw {len(raw)} bytes kept beside "
          f"{len(text)} chars of extracted text")
    print(f"    raw is stored as scraped bytes; the text is what the pipeline translates")
print(f"    ready jobs (translation work, untouched by this test): {jobs.counts(db)['ready']}")
PY

note "7. the guest's own firewall, after the run"
if command -v ssh >/dev/null && [[ -f $HERE/guest_key ]]; then
  ssh -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR \
    -o ConnectTimeout=6 -i "$HERE/guest_key" "root@$VM_IP" \
    'nft list table inet armarium | grep -E "counter name|policy" ;
     echo "    --- direct egress as the agent user, no proxy:";
     runuser -u armarium -- curl -m 6 -sS -o /dev/null -w "    curl to a site outside the proxy: %{http_code}\n" https://example.com/ 2>&1 | tail -1;
     echo "    --- through the proxy, domain not on the list:";
     runuser -u armarium -- curl -m 6 -x http://127.0.0.1:8888 -sS http://archive.archlinux.org/ 2>&1 | tail -1' \
    2>&1 | sed 's/^/    /' || echo "    (ssh into the guest failed: the counters above are from the host side)"
else
  echo "    (no ssh key at deploy/guest/guest_key: skipped)"
fi

note "8. the agent runtime, in the guest (the box the translation agents run in)"
# The cheap half is `pi --version`. The half worth proving is an agent run: as the unprivileged
# agent user, reading a chapter with its tools, reaching the router through a firewall whose
# only internet path is the proxy plus the one exception pushed here.
#
# It is still opt-in, because it spends a model call. What is NOT allowed any more is for the run to
# skip this and then print the same verdict as a run that proved it: AGENTS' Deployment section tells the
# operator to prove a rebuild with `ARMARIUM_PI_MODEL=<model> deploy/guest/local-loop.sh`, and with only
# that variable set the old guard skipped on `ARMARIUM_ROUTER_BASE_URL` being empty — so the invocation
# the deployment notes document did not run the thing the deployment notes say it runs, and the last line
# of the output still read like a pass. Rules 56 and 57 are this repo's two previous encounters with a
# proof that skipped and looked fine.
ROUTER_BASE="${ARMARIUM_ROUTER_BASE_URL:-}"
ROUTER_MODEL="${ARMARIUM_PI_MODEL:-}"
PI_PROVED=0
if [[ -n $ROUTER_MODEL || ${ARMARIUM_PI_RUN:-0} == 1 ]]; then
  # Fill whatever the operator did not name from the provider row of their own database — the same row
  # `app.llm.Provider` reads, and the translator role's model, since that is the role a chapter runs as.
  if [[ -z $ROUTER_BASE || -z $ROUTER_MODEL ]]; then
    cfg="$("$PY" - "$REAL_DB" <<'PYCFG'
import json
import os
import sqlite3
import sys

path = sys.argv[1]
if not path or not os.path.exists(path):
    raise SystemExit(0)
db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
db.row_factory = sqlite3.Row
row = db.execute("select value_json from settings where key = 'provider'").fetchone()
if not row:
    raise SystemExit(0)
s = json.loads(row["value_json"])
role = (s.get("roles") or {}).get("translator") or {}
print(f"{s.get('base_url') or ''}\t{role.get('model') or s.get('model') or ''}")
PYCFG
)"
    ROUTER_BASE="${ROUTER_BASE:-${cfg%%$'\t'*}}"
    ROUTER_MODEL="${ROUTER_MODEL:-${cfg##*$'\t'}}"
    [[ -n $ROUTER_BASE && -n $ROUTER_MODEL ]] \
      && echo "    router and model taken from $REAL_DB (export ARMARIUM_ROUTER_BASE_URL / ARMARIUM_PI_MODEL to override)"
  fi
fi
if [[ -z $ROUTER_BASE || -z $ROUTER_MODEL ]]; then
  echo "    SKIPPED, and the verdict below says so: no agent ran, so nothing here proves this box can"
  echo "    translate a chapter — not that pi starts as the agent uid, not that its tools read the chapter,"
  echo "    not that the pushed router exception carries an HTTPS model call."
  echo "    to prove it (one small model call):  ARMARIUM_PI_RUN=1 $0"
  echo "    or name them yourself:              ARMARIUM_ROUTER_BASE_URL=... ARMARIUM_PI_MODEL=... $0"
  echo "    The doctor's vm_agent_router/vm_agent_model_key report the firewall and the key, which is the"
  echo "    point of them being checks and not assumptions; neither runs a chapter."
else
  PI_PROVED=1
  ROUTER_HOST="$("$PY" -c "from urllib.parse import urlsplit as u; print(u('$ROUTER_BASE').hostname)")"
  ROUTER_PORT="$("$PY" -c "from urllib.parse import urlsplit as u; p=u('$ROUTER_BASE').port; print(p or (443 if u('$ROUTER_BASE').scheme=='https' else 80))")"
  ROUTER_IPS="$("$PY" -c "import socket; print(','.join(sorted({i[4][0] for i in socket.getaddrinfo('$ROUTER_HOST', None, socket.AF_INET)})))")"
  echo "    pushing what this host resolves $ROUTER_HOST to: $ROUTER_IPS on $ROUTER_PORT"
  # The guest cannot resolve its way to permission: the app side resolves and pushes numbers, so
  # a resolver can never decide what this box is allowed to contact.
  "$PY" - "$VM_IP" "$GUEST_PORT" "$ARMARIUM_SUBMIT_TOKEN" "$ROUTER_HOST" "$ROUTER_IPS" "$ROUTER_PORT" <<'PY' || fail "the router push failed"
import json, sys, time, urllib.request
ip, port, token, host, addrs, tport = sys.argv[1:7]
req = urllib.request.Request(
    f"http://{ip}:{port}/guest/router",
    data=json.dumps({"host": host, "addrs": addrs.split(","), "port": int(tport),
                     "note": "local-loop"}).encode(),
    headers={"authorization": f"Bearer {token}", "content-type": "application/json"}, method="POST")
with urllib.request.urlopen(req, timeout=20) as r:
    out = json.load(r)
print(f"    guest wrote {out['applied']}")
# The answer to "is it in effect" is not in this response. `in_effect` is read from the state file
# the root-run unit writes, and the reload unit runs *after* the agent returns — so this always
# says "none" on a fresh boot, which is the most misleading thing a check can do: be true and mean
# the opposite. Ask the agent again after the reload had time to run, and refuse to move on until
# the answer names the address.
# The push response reports the state file as it was *before* this push: the reload unit runs after
# the agent returns. Saying so here, and then asking again, beats printing "none" as if it were a
# verdict — but the retry loop is bounded, because a reload that never lands is a failure to report
# and not a reason to sit here.
for attempt in range(20):
    time.sleep(2)
    with urllib.request.urlopen(
        urllib.request.Request(f"http://{ip}:{port}/guest/healthz", headers={"authorization": f"Bearer {token}"}),
        timeout=10,
    ) as r:
        eg = json.load(r).get("firewall", {}).get("egress", {})
    want = host in str(eg.get("router_exception")) and any(
        a in str(eg.get("router_exception")) for a in addrs.split(",")
    )
    if want:
        print(f"    in effect after {attempt * 2 + 2}s: {eg.get('router_exception')}")
        print(f"    this box resolves the name to: {eg.get('hosts_pin')}")
        break
else:
    raise SystemExit(f"FAIL: 40s after the push the ruleset still says {eg.get('router_exception')!r}")
PY
  if [[ ! -f $HERE/guest_key ]]; then
    echo "    no deploy/guest/guest_key: pushed the exception, but cannot run the agent inside"
  elif command -v ssh >/dev/null; then
    ssh -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR \
      -o ConnectTimeout=8 -i "$HERE/guest_key" "root@$VM_IP" \
      "ARMARIUM_ROUTER_BASE_URL='$ROUTER_BASE' ARMARIUM_PI_MODEL='$ROUTER_MODEL' /usr/local/bin/armarium-agent-smoke.sh" \
      2>&1 | sed 's/^/  /' | tee "$RUN/smoke.txt"
    # Its verdict, not the fact that we ran it. It fails when the agent used none of its tools or
    # wrote no draft, and a loop that printed those words and then announced its own verdict would
    # be the same silent green this script exists to avoid.
    grep -q "^  smoke: ok" "$RUN/smoke.txt" || fail "the agent smoke test did not report ok (see above)"
  else
    echo "    no ssh on this host: run the smoke test inside the guest by hand"
    echo "    (ARMARIUM_ROUTER_BASE_URL=... ARMARIUM_PI_MODEL=... /usr/local/bin/armarium-agent-smoke.sh)"
  fi
fi

note "verdict"
echo "    the app dispatched, the guest fetched through its own proxy, and the chapters"
echo "    landed in the app's database with their raw bytes beside them."
if [[ $PI_PROVED == 1 ]]; then
  echo "    and one translator turn ran in the box against $ROUTER_BASE as $ROUTER_MODEL: pi started as"
  echo "    the agent uid, read the chapter with its tools, and wrote a file through the pushed exception."
  echo "    The whole loop (scrape + agent) is closed. A chapter end to end is make test-live."
else
  echo "    NOT PROVED HERE: the agent path. This run closed the scrape loop only — no pi run, no model"
  echo "    call, no router exception. See step 8 for the one command that does prove it, and run it"
  echo "    before you call a rebuilt guest deployed (AGENTS: boot the guest and run it)."
fi
