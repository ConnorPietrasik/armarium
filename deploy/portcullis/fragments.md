# Panel-side fragments — the Portcullis merge, piece by piece

Everything here belongs in the **panel repo**. Each fragment names the file and the place; they ship as one `make update`, because a route without the Authelia rule is an open door and a route without the edge middleware is a 401 that names neither the key nor the middleware. The order is step 6's checklist.

## 1. `setup/01-secrets.sh` — the edge credential has to arrive, not be invented

**Do not generate an `ARMARIUM_EDGE_KEY` there**: Armarium generates its own and leaves it in `/opt/armarium-repo/.env` for the operator to carry over — `sudo grep '^ARMARIUM_EDGE_KEY=' /opt/armarium-repo/.env`. The panel's value and the app's value must be the *same string* — two generators would guarantee a disagreement.

```sh
# armarium: the edge credential Traefik injects and the app re-checks on every route. The value is
# Armarium's, in /opt/armarium-repo/.env — generating a second one here 401s every request. Leave the
# panel's "not filled in" sentinel when the app's checkout is not on this box: §2 and §3 both know it.
armarium_edge_seed="$(sudo grep -m1 -E '^[[:space:]]*ARMARIUM_EDGE_KEY[[:space:]]*=' /opt/armarium-repo/.env 2>/dev/null | cut -d= -f2- || true)"
sed -i -e "s|__ARMARIUM_EDGE_KEY__|${armarium_edge_seed:-REPLACE_ME}|g" "$REPO_ROOT/.env"
```

**On an already-installed server this fragment does nothing by itself**: `01-secrets.sh` exits immediately on "`.env` already exists — leaving it alone", so the operator has to manually add `ARMARIUM_EDGE_KEY=<value found in /opt/armarium-repo/.env>` to **the panel checkout's own `.env`** and `check_armarium_edge_key()` below will prove the two files agree. Still add the sed line — that's what ensures a *future* regeneration doesn't ship a placeholder. When the fill line does run on a box with the app already installed, it copies the app's value rather than asking for one — the only way this fragment could produce a working site without an operator in the middle.

Note: `ARMARIUM_SUBMIT_TOKEN` is **not** a panel secret: it is the machine credential between the app and the guest (`deploy/setup.sh` generates it, `deploy/guest/build.sh` bakes it into the image). It never appears in the panel's Traefik config, and a rotation means re-staging or rebuilding the box — say so in the app docs, or the person who rotates it will see the silence as an app bug.

## 2. `setup/common.sh` — substitute, then refuse to ship leftovers

`stack_sync_configs` (`setup/common.sh:118`) runs a `sudo sed -i` on exactly **two** files: `$target/traefik/traefik.yml`, `$target/traefik/dynamic/middlewares.yml`. Add `__ARMARIUM_EDGE_KEY__` to that sed list *and* the leftover-placeholder grep (`__ACME_EMAIL__|__ACME_CA_SERVER__|__PANEL_TOKEN__|__SERVITOR_EDGE_KEY__|__SEARXNG_SECRET__`) a few lines below it — the sed without the grep would mean the new token isn't covered by the assert that catches it if nobody substitutes it.

Write it like this, as three lines rather than one, and in this order:

```sh
  # armarium: read it guarded, then refuse to ship an empty or unfilled one. `common.sh` is
  # `set -euo pipefail`, so a bare "$ARMARIUM_EDGE_KEY" here dies half-way through the sync; sed
  # answers an unset variable by writing nothing, so an empty substitution passes the leftover grep and
  # ships an empty header, which the app refuses exactly like a wrong one. `REPLACE_ME` is the third
  # shape, and §1 is what writes it.
  # Escaped with `sed_escape_replacement` because a secret may contain `&`, which sed reads as "the text
  # just matched" — and this is the only place the substituted bytes exist, so it is the only place they
  # can be checked.
  armarium_edge_key="${ARMARIUM_EDGE_KEY:-}"
  if grep -q '__ARMARIUM_EDGE_KEY__' "$REPO_ROOT/compose/traefik/dynamic/middlewares.yml" \
     && { [ -z "$armarium_edge_key" ] || [ "$armarium_edge_key" = '__ARMARIUM_EDGE_KEY__' ] \
          || [ "$armarium_edge_key" = 'REPLACE_ME' ]; }; then
    die "ARMARIUM_EDGE_KEY is empty or still a placeholder in \$REPO_ROOT/.env and compose/traefik/dynamic/middlewares.yml defines armarium-edge: copy the value out of /opt/armarium-repo/.env (sudo grep '^ARMARIUM_EDGE_KEY=' /opt/armarium-repo/.env). An empty or placeholder value ships as a header the app refuses, and every armarium request 401s."
  fi
  v_armarium_edge_key="$(sed_escape_replacement "$armarium_edge_key")"
  -e "s|__ARMARIUM_EDGE_KEY__|${v_armarium_edge_key}|g" \
```

The `grep` guard is conditional on the middleware block having been merged, because Armarium is not always installed the way `SERVITOR_EDGE_KEY` is. A `die` beside the sed, where it belongs, is also safe: it lands before any file is copied.

## 3. `setup/07-doctor.sh` — `check_armarium_edge_key()`

`setup/common.sh` has all the helpers (`stack_sync_configs` etc) but `setup/07-doctor.sh` only sources `setup/envload.sh`, never `common.sh`. A helper in `common.sh` would therefore be "command not found" when called from 07-doctor.sh → `make update` would roll back the fleet for a function that isn't in this file.

```sh
# armarium: the key Traefik injects must equal the key the app expects. The app does no authentication
# of its own, so a missing or mismatched key is not a warning — the site is up and every route 401s.
#
# Read both files with `sudo grep`: they are root-owned 0600/0640 and this runs as the operator, so a
# plain read comes back empty and reports "not filled in" about a key that is sitting there.
# Trim, then strip one pair of matching quotes, so a value quoted on one side and bare on the other is
# the SAME key. Neither branch ever prints a value: either side may be the only readable record.
check_armarium_edge_key() { # 0 agree, 1 unusable/empty/placeholder, 2 mismatch — the caller decides how loud
  local a b
  a="$(sudo grep -m1 -E '^[[:space:]]*ARMARIUM_EDGE_KEY[[:space:]]*=' "$REPO_ROOT/.env" 2>/dev/null | cut -d= -f2- || true)"
  b="$(sudo grep -m1 -E '^[[:space:]]*ARMARIUM_EDGE_KEY[[:space:]]*=' /opt/armarium-repo/.env 2>/dev/null | cut -d= -f2- || true)"
  a="$(armarium_key_norm "$a")"; b="$(armarium_key_norm "$b")"
  [ -n "$a" ] || { echo "armarium: ARMARIUM_EDGE_KEY is not filled in $REPO_ROOT/.env"; return 1; }
  # A placeholder is 1 and not 2: "the panel has not been given Armarium's key yet" is routed-but-not-
  # installed, which this section is told to warn about, and reporting it as drift rolls the fleet back.
  [ "$a" = 'REPLACE_ME' ] && { echo "armarium: $REPO_ROOT/.env still holds the REPLACE_ME placeholder — copy the value out of /opt/armarium-repo/.env"; return 1; }
  [ -n "$b" ] || { echo "armarium: no ARMARIUM_EDGE_KEY in /opt/armarium-repo/.env"; return 1; }
  [ "$a" != "$b" ] || return 0
  echo "armarium: the panel's ARMARIUM_EDGE_KEY and /opt/armarium-repo/.env disagree — every request 401s"
  return 2
}
armarium_key_norm() {
  local v="$1"
  v="${v#"${v%%[![:space:]]*}"}"; v="${v%"${v##*[![:space:]]}"}"
  case "$v" in '"'*'"') v="${v:1:${#v}-2}" ;; "'"*"'") v="${v:1:${#v}-2}" ;; esac
  printf '%s' "$v"
}
```

The panel doesn't have a `secret_value` helper so this has to read the value out of the `.env` file like the panel's own scripts do — never `source` the file (the secret is allowed to contain `$(...)`, and a shell would run the secret — same reason as `deploy/guest/parse_env.py`).

There are two checks, and they aren't the same:

* `stack_sync_configs` before the sed (the §2 block, inline in `common.sh`): cannot call `check_armarium_edge_key()` (it is in the wrong file), so re-derives the single fact needed *there*: is the value to be substituted empty or a placeholder (the only place where an empty header can be prevented before it is copied to the deployed tree, `die` is fine because `common.sh` has `-e` set).
* `setup/07-doctor.sh` in the `armarium` section (called from §4 below): `bad` on a mismatch (return code 2) because it's panel-owned config to fix (the fix is in this repo's files), `warn` when return code 1 (routed from here but no value to compare), `ok` when 0.

`/opt/armarium-repo` is what the panel-do actions below assume for the app directory, if it ends up elsewhere, change it here and in `deploy/setup.sh`.

## 4. The panel's doctor — an `armarium` section, absent means skip

The panel's `make update` takes a snapshot of `/opt/panel` (`.update-snapshot-*`) and rolls back on a failed doctor run (which it does twice per update, before and after the service restart), so this doctor section is load-bearing during an update. The servitor section is a template, but: **do not report red based on the results of the armarium doctor** — `deploy/doctor.sh` fails (exit code 2) in a lot of cases that have nothing to do with the panel config being synced (`vm_egress_rule` will fail on every box until somebody adds the forwarded rule manually, `vm_dispatch` will fail on a box that has not had `deploy/dispatch-route.sh` run — libvirt's firewall for the NAT network refuses new connections to the guest's segment, ufw's routed policy does not clear that, and `deploy/setup.sh` is what installs the rule and the unit and timer that re-apply it, `vm_agent_model_key` will fail if you rotated the router key without rebuilding the guest, `containers` and the edge probe will fail while `armarium-ui` is being recreated or stopped on purpose, `vm` will fail when the guest is off, etc). A `bad` is reserved for what this section can check itself (the panel's files): the edge key and the panel-do registry. The servitor section works on the same principle.

```sh
# `section` is the real helper (setup/07-doctor.sh:104) and the verbs under it are ok/warn/skip/bad/hint.
# `deploy/doctor.sh` forwards its arguments to `python -m app.doctor` ("$@") and has no machine format: it
# prints and exits 0 ok / 1 warn / 2 fail.
section "armarium (translation agent VM)"
# Gated on the route, the way the servitor section is gated on `servitor_defined`: a project this edge
# does not route is not this panel's business and must not be able to answer about it.
armarium_route="$(grep -l 'armarium\.pietrasik\.top' \
    "$REPO_ROOT"/compose/traefik/dynamic/*.yml /opt/panel/traefik/dynamic/*.yml 2>/dev/null | sed -n '1p' || true)"
if [ -z "$armarium_route" ]; then
  skip "no armarium route in this stack (not installed here)"
else
  # Panel-owned facts first: allowed to be bad, because the fix lives in this repo's files.
  # `check_armarium_edge_key` is §3's function, defined in THIS file — a helper in common.sh would be
  # "command not found" here, and 127 falls through the `case` into `*)` → `bad` → the fleet rolls back.
  # The `rc=$?` after the assignment is the trick: one call yields both the sentence and the verdict.
  # Do not call it twice (two root-owned reads) and do not pipe it into `head` — under `pipefail` the
  # writer dies of SIGPIPE and the substitution comes back empty. That is why this file says `sed -n '1p'`.
  armarium_key_msg="$(check_armarium_edge_key 2>&1)"
  armarium_key_rc=$?
  case "$armarium_key_rc" in
    0) ok "ARMARIUM_EDGE_KEY agrees between the panel and /opt/armarium-repo" ;;
    1) warn "armarium edge key unusable — $armarium_key_msg"
       hint "copy the value from /opt/armarium-repo/.env into this checkout's own .env (sudo grep '^ARMARIUM_EDGE_KEY=' /opt/armarium-repo/.env); it is Armarium's key — never generate one here" ;;
    *) bad "ARMARIUM_EDGE_KEY drift between the panel and the app — every armarium request 401s"
       hint "make the two .env files hold the SAME value, then make update" ;;
  esac
  # A panel-do binary older than the merge makes the panel's armarium buttons 500 forever, and the only
  # way to see that from the host is to ask the binary. Capture the list once and test the string: do
  # not write `… --list | grep -q …`, because `grep -q` exits at the match, the writer is still writing,
  # and `pipefail` makes that 141 — so a registry that HAS the action reads as NO MATCH, and here a
  # `bad` is `update_rollback_or_die` restoring the whole fleet.
  armarium_panel_do="$(sudo -u panel sudo -n /usr/local/libexec/panel-do --list 2>/dev/null || true)"
  if [[ "$armarium_panel_do" == *'"name":"armarium-status"'* ]]; then
    ok "armarium-* actions present in the panel-do registry"
  else
    bad "panel-do registry missing armarium-status — the panel's armarium actions are dead"
    hint "make panel-do (the installed /usr/local/libexec/panel-do predates the armarium entries)"
  fi
  # Armarium's own facts: printed, never bad. This is the part a rewrite gets wrong.
  if [ ! -x /opt/armarium-repo/deploy/doctor.sh ]; then
    warn "armarium is routed here but /opt/armarium-repo/deploy/doctor.sh is not installed (run deploy/setup.sh)"
  else
    # `--host` because this runs on the server with sudo: without the host half the containers,
    # the libvirt domain, the guest's rules, the published bindings and the state-directory ownership
    # are never asked. Capture the exit code and never let it end the section:
    # `armarium doctor` FAILED is a warn here, whatever it says about the translation VM.
    status=0
    ( cd /opt/armarium-repo && sudo -E ./deploy/doctor.sh --host ) || status=$?
    case "$status" in
      0) ok "armarium doctor" ;;
      1) warn "armarium doctor warned — see its lines above" ;;
      *) warn "armarium doctor FAILED — see its lines above (not a stack fault: re-run it, or panel → armarium-doctor)" ;;
    esac
  fi
fi
```

The section skips on no checkout/no libvirt/no defined domain. It won't re-derive what `app.doctor` already certifies (guest nft state, adapter registry, guest address) — deriving that on the panel would create a second definition of what those mean. And it won't translate the app doctor's own FAIL into `bad` because the panel doctor has a rollback attached to it.

## 5. `panel-do` actions

The actions are a single map in `panel-do/main.go` of `{Summary, Group, Args []*regexp.Regexp, Timeout time.Duration, Confirm bool, Run ...}` — `Group` is set in the real map even though servitor's illustrative `servitor_actions.go` omits it.

The five Armarium actions are written in portcullis's own `panel-do/main.go`, beside the servitor ones — this repo keeps no copy of that code, so there is nothing here to drift out of step with it. What they have to do is the table below. `setup/04-panel-do.sh` asserts the arity of every no-argument action during `make panel-do` — add the armarium five beside the servitor ones in the same commit, or an action that silently begins accepting an argument will ignore it.

| Action | What its Run runs | Refuses when |
|---|---|---|
| `armarium-status` | `virsh domstate armarium-guest`, `GET /healthz` on the app (`worker_age_s` included) | — (degrades to a string on probe error; status is a viewer, not a gate). No credential in the request (`/healthz` is the one route the edge gate exempts — unlike servitor status, this doesn't need a secret on argv or stdin) |
| `armarium-doctor` | `deploy/doctor.sh --host` (app doctor + the host part, which needs root) | — (every check that can't run here says skip) |
| `armarium-sync` | `deploy/sync.sh` (active adapters by digest, only what differs) | the guest doesn't answer |
| `armarium-update` | `deploy/update.sh` | — (a queue that will not empty is held, waited for, settled and gone past: the update does not refuse for in-flight work. It still refuses on a usage/preflight error, a doctor FAIL, or a heartbeat that never turns fresh) |
| `armarium-vm-restart` | `virsh reboot armarium-guest` | — (safe by construction, the guest has nothing persistent to lose and the app re-pushes whatever a reboot costs it) |

All three that run scripts will run `checkManagedScript` first (like portcullis does to its auto-update clone scripts and servitor does too), as they run as root out of a checkout that an admin can edit. None of them takes an argument — an argument would be one the whitelist would have to pattern match (so rollback is still an ssh act, step 7).

The timeout is important: `panel-api` restricts actions to `timeout + 10` seconds (capped at 660), so the servitor actions are at 600 with a comment explaining why. `deploy/update.sh` rebuilds the image, recreates the containers and waits for a new worker heartbeat — so use the same timeout and keep the comment. `Confirm: true` on update/sync/vm-restart, `false` on status/doctor.

None of them deletes an object (the store is immutable), moves a translation pointer or edits an adapter file (a drafted adapter is quarantined, never edited in place — `python -m app.adapters_runtime quarantine --site <id>` is the operator's route to that, no panel action needed, same door as the pipeline). The purge (`app/purge.py`) is **not** wired to the panel at all: it's the one act in this system that destroys stored bytes and it doesn't want a button.

## 6. `setup/08-update.sh` — the tail, and the flag to turn it off

`make update` ends with the servitor update tail (`setup/08-update.sh:272`) controlled by `${SERVITOR_UPDATE:-1}` — the default is 1 so the documented "0 to opt-out" is true; add the equivalent for Armarium the same way, after the servitor part. Same non-gating contract as the servitor one.

Add this to the env variable documentation above in that file, next to `SERVITOR_UPDATE`:

```sh
#   ARMARIUM_UPDATE=1           run the armarium (translation VM) update as a best-effort tail AFTER the
#                               host gates pass (0 = skip). Non-gating, exactly like the servitor one:
#                               armarium's failure never rolls the host stack back.
#
#                               Its rollback is NOT the panel's snapshot: that covers /opt/panel and
#                               knows nothing about an image built from /opt/armarium-repo. Roll back
#                               by setting ARMARIUM_IMAGE_TAG back to the previous sha in the app's
#                               .env and running `docker compose up -d` — the old image is still on
#                               the box, so that needs no build.
```

and this after the servitor block (before `update_set_status updated`):

```sh
if [[ "${ARMARIUM_UPDATE:-1}" == "1" ]]; then
  # Gated on the route in either tree, the way the servitor tail gates itself: an edge that does not route
  # armarium has no business updating it, and a panel install that has not merged the fragments must sit
  # still rather than warn on every tick.
  armarium_defined=0
  grep -rqs "armarium\.pietrasik\.top" "$REPO_ROOT/compose/traefik/dynamic/" 2>/dev/null && armarium_defined=1
  grep -rqs "armarium\.pietrasik\.top" /opt/panel/traefik/dynamic/ 2>/dev/null && armarium_defined=1
  if (( ! armarium_defined )); then
    info "armarium: no route in the repo or deployed tree (not installed) — skipping its update"
  elif [[ ! -x /opt/armarium-repo/deploy/update.sh ]]; then
    warn "armarium: route defined but /opt/armarium-repo/deploy/update.sh is missing — skipping its update (first install: deploy/setup.sh; its doctor section covers the gap)"
  else
    # Re-warm sudo before the exec, for the servitor tail's own reason: this point of an update is reached
    # minutes after the last sudo, the health gate and doctor can outlive the timestamp, and a prompt in a
    # detached auto-update tick hangs the run with no terminal to answer it in.
    sudo -v
    # Every root-executed script in the checkout passes managed_script_check, or the tail skips loudly:
    # a writable path in the chain makes the root script replaceable. Armarium's list is its five deploy
    # scripts — update.sh, and the siblings it calls or that share its env contract.
    managed_ok=1
    for s in update.sh deps_bucket.sh sync.sh doctor.sh guest/build.sh; do
      if ! managed_script_check "/opt/armarium-repo/deploy/$s"; then
        managed_ok=0
        break
      fi
    done
    if (( ! managed_ok )); then
      warn "armarium: a managed script in /opt/armarium-repo/deploy (update/deps_bucket/sync/doctor/guest-build.sh) failed the managed-script check — a writable path in the checkout chain is a replaceable root script (chmod go-w the offending path, never chown panel) — skipping its update"
    else
      info "armarium: rebuilding the app (deps re-resolve only on a pyproject edit or the ARMARIUM_DEPS_MAX_AGE_DAYS bucket rollover, recreate, fresh worker heartbeat; non-gating)"
      # The drain wait is set short here on purpose: this action is capped at 660s by panel-api, and an
      # update killed mid-drain leaves the queue held until the flag expires (the doctor's `queue_drain`
      # says so, and `python -m app.drain --release` in /opt/armarium-repo clears it by hand). Sixty
      # seconds is enough for a run that is about to answer. One that is not is *not* closed here —
      # `reap` only closes runs past the guest's own `agent_timeout_s` plus a grace — it is left
      # dispatched, and an answer that posts later is still applied, so nothing is lost by not waiting.
      # No `UPDATE_DOCTOR` pass-through: unlike servitor's, `deploy/update.sh` always finishes with its own
      # doctor and has no switch to skip it. Its exit codes are distinct, and the tail says which one
      # happened: 0 updated and doctor green; 2 usage/preflight (bad revision, no docker, unreadable queue —
      # nothing touched), a drain that failed part-way (stack untouched, though runs it had already
      # settled stay settled) or a build failure (running stack untouched, though the checkout may already
      # have moved); 3 updated, doctor WARN only (stack kept); 4 update did not verify, rolled back and the
      # rollback passes health and heartbeat with the doctor green or WARN only; 5 update did not verify
      # and the rollback did not verify either (the only code that may leave a broken stack); 6
      # precondition doctor FAIL (nothing touched). 1 is no longer produced: a drain of in-flight agent
      # runs used to refuse the update when it timed out, and now settles and goes on. A rollback to the
      # running or an older sha skips the precondition — it must not be gated on the failure it is
      # restoring from. Printing 4 as a failed update is how an operator stops believing the line — it is
      # a reverted update, not a broken one.
      # `deploy/update.sh` preserves a caller-supplied ARMARIUM_DRAIN_TIMEOUT_S over .env, so the
      # 60s above survives even when .env sets a longer wait.
      # ARMARIUM_ENV_FILE is forwarded guarded and defaults to empty: Armarium reads
      # `${ARMARIUM_ENV_FILE:-$REPO/.env}`, so empty means "the checkout's own .env" and a panel that keeps
      # the app's configuration elsewhere passes it through. Never `$ARMARIUM_ENV_FILE` bare — this script
      # is `set -u`.
      set +e
      sudo ARMARIUM_ENV_FILE="${ARMARIUM_ENV_FILE:-}" ARMARIUM_DRAIN_TIMEOUT_S="${ARMARIUM_DRAIN_TIMEOUT_S:-60}" \
        /opt/armarium-repo/deploy/update.sh
      armarium_rc=$?
      set -e
      case "$armarium_rc" in
        0) ok "armarium: updated" ;;
        2) warn "armarium update rejected (rc=2) — usage/preflight error (bad revision, no docker, unset ARMARIUM_DB, unreadable queue, unwritable .env), nothing touched, or the image did not build (running stack untouched, checkout may have moved); /opt/armarium-repo/deploy/update.sh says what" ;;
        3) warn "armarium: updated, doctor WARN only (rc=3) — stack kept, read the doctor lines above" ;;
        4) warn "armarium update did not verify (rc=4): rolled back to the previous sha; health and heartbeat pass and the doctor is green or WARN only — the update is reverted, not half-applied" ;;
        5) warn "armarium update did not verify (rc=5) and the rollback did not verify either — the stack may be broken: docker compose ps / logs in /opt/armarium-repo" ;;
        6) warn "armarium update refused (rc=6) — precondition doctor FAIL, nothing was touched; fix the doctor, then re-run" ;;
        *) warn "armarium update exited $armarium_rc — /opt/armarium-repo/deploy/update.sh says what it did" ;;
      esac
    fi
  fi
fi
```

If the tail ever has to rebuild a guest image (`make guest`), copy servitor's domstate guard and flip the default to `ARMARIUM_UPDATE=0`.

The panel has an existing "waiting for update" flag (see step 7) for the service restart: while it's set, doctor will certify the running state and report the new one as a warning (restart in progress isn't a broken server).

## Never, in any of this

* No route until fragments 1-3 are merged and `check_armarium_edge_key()` passes. Loopback-only is a good first deploy for this app (the app will enforce it).
* No route for the submit port ever — it carries a machine token both ways and the guest reaches it via `virbr0`, never through the edge.
* No Dockerfile/image build/registry — the app is a host checkout like Servitor is.
