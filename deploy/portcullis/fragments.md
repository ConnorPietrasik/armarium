# Panel-side fragments — the Portcullis merge, piece by piece

Everything here belongs in the **panel repo**. Each fragment names the file and the place; they ship as
one `make update`, because a route without the Authelia rule is an open door and a route without the edge
middleware is a 401 that names neither the key nor the middleware. The order is step 6's checklist.

## 1. `setup/01-secrets.sh` — two secrets, generated once

```sh
# armarium: the edge credential the panel's Traefik injects and the app re-checks on every route
# (including the SSE stream), and the machine token that is the ONLY credential on the VM -> app
# listener. Both must exist before the route does: with ARMARIUM_EDGE_KEY unset the app binds loopback.
get_or_create_secret ARMARIUM_EDGE_KEY 48 base64url
get_or_create_secret ARMARIUM_SUBMIT_TOKEN 48 base64url
```

Use the panel's real helper names. `ARMARIUM_SUBMIT_TOKEN` also lives in the guest's
`/etc/armarium/guest.env` (written by `deploy/guest/build.sh`), so a rotation means restaging or
rebuilding the box — say that in the slice's comment, because the alternative is someone rotating the
token and reading the resulting silence as an app bug.

## 2. `setup/common.sh` — substitute, then refuse to ship leftovers

Add `__ARMARIUM_EDGE_KEY__` to the existing sed list that `stack_sync_configs` (setup/common.sh) runs over
the deployed dynamic config — `/opt/panel/traefik/dynamic/*.yml`, which is where `armarium.yml` and
`armarium-edge` land — **and** to the leftover grep that fails the run when a placeholder survives. Both guards matter: an unsubstituted
placeholder 401s everything, and an *empty* substitution sends an empty header which the app also refuses.
Those two look identical from a browser and are one `grep` apart.

## 3. `setup/common.sh` — `check_armarium_edge_key()`

```sh
# armarium: the key Traefik injects must equal the key the app expects. The app does no authentication
# of its own, so a missing or mismatched key is not a warning — the site is up and every route 401s.
check_armarium_edge_key() {
  local panel_key app_key
  panel_key="$(secret_value ARMARIUM_EDGE_KEY)"
  app_key="$(sed -n 's/^ARMARIUM_EDGE_KEY=//p' /opt/armarium-repo/.env 2>/dev/null | head -1)"
  [ -n "$panel_key" ] || { echo "armarium: ARMARIUM_EDGE_KEY is not generated"; return 1; }
  [ "$panel_key" = "$app_key" ] || { echo "armarium: panel and app edge keys differ"; return 1; }
}
```

`/opt/armarium-repo` is the checkout the panel-do actions below assume; if the app directory ends up
somewhere else, change it here and in `deploy/setup.sh` — one of the two is how that drift starts.

## 4. The panel's doctor — an `armarium` section, absent means skip

The panel already snapshots (`/opt/panel/.update-snapshot-*`) and rolls back on a red doctor, so this
section is load bearing during an update and not only decorative.

```sh
if [ -x /opt/armarium-repo/deploy/doctor.sh ]; then
  section armarium
  ( cd /opt/armarium-repo && ./deploy/doctor.sh --json ) | section_json armarium
fi
```

No checkout, no libvirt, no domain defined = the section is silent, not red. What it deliberately does
not re-assert is the guest's nft state and the allowlist digest: `app.doctor` certifies those from inside
the process that owns the contract, and a second derivation on the panel side is a second definition —
which is the exact shape of the allowlist bug this repo already paid for, where three layers away from the
cause everything still reported green.

## 5. `panel-do` actions — commands, not a Go file

Adapt from `ref/servitor/deploy/portcullis/panel-do/` **on the panel side**; a Go starter written here
against an action API I cannot see would be a file that looks merged and compiles nowhere. The four
actions and their exact commands:

| Action | Command | Refuses when |
|---|---|---|
| doctor | `deploy/doctor.sh` | — |
| sync | `deploy/sync.sh --dry-run`, push on confirm | the guest does not answer |
| update | `deploy/update.sh` | any agent run is in flight |
| quarantine | `python -m app.adapters_runtime quarantine --site <id>` | the site id is unknown |

None of them deletes an object, moves a translation pointer, or edits an adapter file: the store is
immutable and a drafted adapter is quarantined, never edited in place.

## 6. The update flag

The panel's existing "waiting for update" flag around step 7's restart. While it is set, the doctor
certifies the running state and reports the staged target as a warning, so a restart in progress is not
read as a broken server.

## Never, in any of this

- No route before fragments 1–3 exist and `check_armarium_edge_key()` passes. Loopback-only is the right
  first deploy and the app enforces it.
- No route for the submit port, ever: it carries the machine token in both directions and the guest
  reaches it over `virbr0`, never over the edge.
- No Dockerfile, no image build, no registry tag. This app is a host checkout, the way Servitor is.
