Armarium RUNBOOK.md

This runbook covers installing Armarium to your home server for the first time (by your hand) and then doing Day 2 operations after that.

None of this has been executed yet! All 332 tests in this repo pass on a laptop offline but no guest image has been built, no VM booted, no container run, Traefik rule added or model call made yet. Every command below which relies on some detail of your host must be verified before running it.

The step numbering is load-bearing (the Makefile points to it): `make guest` (step 1), `make sync` (step 5), `make update` (step 7), `make doctor` (step 8)

## Step 0: Topology and prerequisites

```
                 +--------------------------------------------------------------+
                 | Portcullis (docker compose stack)                            |
 browser --------> Traefik :443, Authelia forward-auth, panel-api LLM router    |
                 +--------------------------------------------------------------+
                 +--------------------------------------------------------------+
                 | Armarium                                                     |
                 | - app container (unprivileged, no internet egress)           |
                 | - scraper VM (only thing with internet egress)               |
                 +--------------------------------------------------------------+
```

The app container serves UI/API (+ SPA) on `ARMARIUM_PORT` (default `8790`), which is the only port Traefik is allowed to route to. It also runs a machine submit listener on `ARMARIUM_SUBMIT_PORT` (default `8791`), which never gets routed to.

The scraper VM is the only component with internet egress (and even that only through its own proxy, which enforces a domain allowlist). It listens for dispatch jobs on port `ARMARIUM_PORT` on the private edge bridge (`ARMARIUM_VM_IP`, say `192.168.122.91`, `ARMARIUM_EDGE_SUBNET=172.17.0.0/16`) and posts the scraped chapters to the app’s submit listener (with the shared machine token `ARMARIUM_SUBMIT_TOKEN`, verified in both directions). There’s no Traefik route for the VM.

The model router is OpenAI-compatible, base URL `https://llm.pietrasik.top/v1` (which is the default in the app settings), model `default` — measured against that router, it serves `default` and `Qwen3.8-Flash-Next`, and `radiance` is the router's own name rather than a model id. Within the VM the fleet `/etc/hosts` pins get mirrored by the sync, which is what makes that hostname resolve there.

Nothing in the translation path caps what the model may do: the output budget is the model's own context window minus the prompt, previous chapters go into the prompt whole, and `thinking` defaults to `auto` (reasoning on; re-asked without it, with a note on the chapter, only if the model burns the whole budget thinking instead of answering). `timeout_s` defaults to 1800 because a thinking model filling a window takes minutes; set it to
`0` for no client timeout at all, which is what this box runs, because the wrong number here
kills a chapter that was going to answer. Which model answers is per role
(`provider.roles`: translator/reviewer/fixer/synopsis, each may name `model`, `base_url`,
`thinking`, `max_output_tokens`) — nothing else can differ per role, so an override cannot give
one role a smaller window. Preflight checks every model any role will call and names the role
that asked for a model the router does not serve.

The SQLite DB (which is also the job queue) and the content-addressed blob store will be under `ARMARIUM_DB` and `ARMARIUM_STORE` on the `/models` filesystem (the doctor will FAIL if it’s on the root one). The app container will run as a non-root uid and `/models/armarium/store` gets created by root (fix its ownership before the first container start - Servitor/searxng precedent).

### What the target host reported (surveyed 2026-12-07 with `deploy/survey.sh`)

Facts, not assumptions, and each one changes a step below:

- **CachyOS, kernel 7.3.x, 48 cpus, 251 GB (55 GB available)**, KVM/AMD, `/dev/net/tun` present, qemu +
  libvirt + `dnsmasq` installed, `libvirtd` active **and enabled**. The server profile in `pins.json`
  (8192 MB / 4 vCPU) is comfortable. Every image built so far records the laptop profile in its manifest.
- **`/models` is its own ext4 volume, 1.8 TB with 512 GB free**; root is btrfs with 111 GB free. So the
  paths in `.env.example` (`/models/armarium/...`) are right for this box, and `deploy/setup.sh` now says
  out loud if the store or the adapter directory lands on the root volume instead.
- **libvirt's `default` network is defined but `inactive`, autostart `no`, and `virbr0` does not exist.**
  This is the single biggest thing standing between this host and a working guest: no `virbr0` means no
  lease, and `systemd-resolved` listens on `127.0.0.53/54` only, which a VM cannot reach — the guest's
  resolver is dnsmasq on `virbr0`, and it exists only while that network is up. Step 2 and `setup.sh`
  define/start/autostart it.
- **Servitor's guest is attached to a docker bridge** (`type='bridge'`, `source='br-aea1686ae771'; its
  egress rule is `ALLOW FWD … from 172.18.0.15`), which is how a running VM and an inactive libvirt network
  coexist here. **Armarium deliberately does not follow it onto a docker network.** The scraper VM reads
  hostile HTML from third-party sites on behalf of a model, and a docker bridge is a shared segment with
  Traefik, Authelia and whatever else the panel schedules — including the network whose entire security
  argument is a header only the proxy can add. On `virbr0` the guest has one way out (the proxy, then the
  single nft exception for the router) and one way in (the app's submit port), which is the topology
  `app.doctor` certifies. The cost is stated plainly: nothing on this host uses `default` today, so it has
  to be started and autostarted, and `deploy/setup.sh` does exactly that.
- **`ufw` active, `DEFAULT_FORWARD_POLICY="DROP"`, exactly one `ALLOW FWD` rule, and no rules on `virbr0`
  at all.** The one FORWARD rule is egress-side (traffic *leaving* a VM), where `route allow` is the right
  tool. Armarium needs the other direction — traffic *delivered to the host* — which is plain `allow ... in
  on virbr0` (step 3). Both of its rules are currently absent.
- **Portcullis is here**: `/opt/panel` present, docker with an `edge` network, `/opt/servitor-repo` present,
  `servitor-vm-boot.service` enabled (which is the pattern `armarium-vm-boot.service` copies). The guessed
  paths are `/opt/panel/traefik/dynamic/` and `/opt/panel/authelia/configuration.yml`. The `compose/` prefix
  this runbook used to carry does not exist on the host, so a merge done from the old wording would have
  edited nothing at all; step 6 now names the real directories. The panel's update snapshots `/opt/panel/.update-snapshot-*` and rolls back on a red doctor, so the
  doctor section is what protects a merge rather than a courtesy.- **Traefik runs in docker** (static config: file provider at `/etc/traefik/dynamic` — the mounted view of
  `/opt/panel/traefik/dynamic` — `aliasHeadersStrategy: delete`, ACME dns-challenge for the wildcard cert).
  So the app's `__ARMARIUM_HOST__` is a docker host-gateway address, and `ARMARIUM_BIND` has to name an
  address on that network or the route 502s with nothing in the app's log because the connection never
  arrives; the survey prints every network's gateway for that substitution. `aliasHeadersStrategy: delete`
  is also why a browser cannot forge the edge header under an alias spelling — a guarantee the app assumes,
  which lives in the panel's static config and not in this repo.
- **Ports 8790 and 8791 are free.** `/etc/hosts` has 18 entries and `systemd-resolved` consults it, so any
  name in the host's `/etc/hosts` is answered for the guest too — convenient for the panel's own sites, and
  exactly how a stale entry once sent a guest to the wrong box.

## Step 1: Build the guest image

The guest image gets built by `deploy/guest/build.sh` (fork of Servitor’s build.sh: root, qemu-img, Arch bootstrap, loop mounts, runs in a private mount namespace):

```
sudo unshare -m deploy/guest/build.sh --env $PWD/.env --out /models/armarium/images
```

It must bake in: the guest-side dispatch agent listening on `ARMARIUM_PORT`, nftables (ingress only from the edge subnet plus the app exception; egress proxy-only, deny RFC1918/link-local except the app, one documented router exception), the egress proxy with a DB-pushed domain allowlist, the agent model config convention `agent-config/models.json`, and a `/guest/healthz` endpoint that reports firewall state (active, egress.proxy_only, egress.deny_private, egress.deny_direct_80_443, router_exception, app_exception) because the doctor reads it. THE SCRIPT IS NOT WRITTEN YET: say so in step 1, list exactly what it has to produce, and tell the operator to port Servitor’s and diff it. Same for the domain XML: it is Servitor’s pattern with two NICs (libvirt default network for ops, the edge bridge for app traffic).

## Step 2: Define and start the scraper VM

Run `sudo ./deploy/guest/build.sh`: it downloads the pinned Arch bootstrap tarball, installs `pins.json`, installs the guest half of the app, and writes `deploy/guest/domain.xml` (from `domain.xml.in`) plus the qcow2, kernel and initrd under `deploy/guest/images/`. It prints the `virsh define` / `virsh start` commands when it finishes.

Libvirt (running as its own user) must be able to read every directory in the path to `deploy/guest/images/` and the files in it; `build.sh` sets the group on the image to whatever libvirt uses, but a home directory with no `o+x` will still produce `Cannot access storage file (as uid:952, gid:952)`.

Attach the console before or during the first boot (`virsh console armarium-guest`): `armarium-bootreport.service` prints once to ttyS0 - kernel, date, addresses and routes, active and failed units, the guest's own egress table, the allowlist state, a local health probe of the agent, and the two users' rights on the allowlist file (the agent must be able to write it, the proxy must be able to read it; both were once true-but-not, and each failure looked like something else).

## Step 3: Host firewall egress rule

The VM needs access to both the internet and the scraper submit listener inside the app server. Those are separate paths through the host firewall and need separate rules.

For VM to internet add the following rule to your host firewall (this uses UFW as an example):

```sh
sudo ufw route allow from 192.168.122.91/32 comment 'armarium VM egress'
sudo ufw status numbered | grep 'armarium VM egress'
```

`ufw route allow` is not the whole of it on Arch: `DEFAULT_FORWARD_POLICY` differs between hosts (the dev box reads `"ACCEPT"`, an earlier server read `"DROP"`) and UFW
applies that as the **policy** of its own FORWARD chain, at the same hook priority as libvirt's
accept-and-masquerade chains. Two chains at one priority, one of them `policy drop`, and nft
orders them by load order — so `ufw status` showed the route rule and the guest still could not
reach anything beyond the host. `sudo ufw default allow routed` turns the policy itself into the
allow (`routed` affects forwarded traffic only; INPUT stays DROP), and then **test from inside
the guest**, because a rule that exists is not a rule that works:

```sh
ssh -i deploy/guest/guest_key root@192.168.122.91 \
  'curl -sS -o /dev/null -m 10 -w "%{http_code} %{time_connect}s\n" https://1.1.1.1/'
```

A `000` with a connect time of the full timeout means the SYN died on the host. UFW's
FORWARD policy is `DROP`, and libvirt's own accept/masquerade rules are at the *same hook
priority* as UFW's, so which one runs first is decided by load order, not by the rule
language. On this lab box the guest's forwarded packets were dropped even with a correct
route and `ip_forward=1`, and the symptom was a translation agent reporting
`Request timed out` with zero tokens used while the guest's own nftables showed the router
exception installed and correct. If that is what you are looking at, widen the rule to the
bridge (`sudo ufw route allow in on virbr0`) and re-test — and remember that whatever the host
allows, the *guest* still refuses everything that its own table has not opened.

The second command is useful to verify that the rule exists.

**DNS is a third path, and it fails quietly.** The guest's resolver is configured to ask the
gateway (`192.168.122.1:53`, libvirt's dnsmasq) and the guest firewall allows that. The host
still has to *answer* it: `ufw default allow routed` opens forwarding, but a packet to the host's
own port is *delivered*, not forwarded, so it needs an INPUT rule too. The symptom was a
translation agent whose requests died at 10-second connect timeouts in bursts: every name in
`/etc/hosts` resolved (that path never touches the network) and nothing else resolved at all.

```sh
# `allow`, never `route allow`: this traffic is delivered to the host, not forwarded by it, and
# `ufw route allow` writes a FORWARD rule that matches nothing here. The command below replaced a
# `route allow` line that had been in this document - it appeared in `ufw status numbered` as
# `ALLOW FWD`, looked correct, and did nothing.
sudo ufw allow in on virbr0 to 192.168.122.1 port 53 proto udp comment 'armarium: guest DNS through the host resolver'
sudo ufw allow in on virbr0 to 192.168.122.1 port 53 proto tcp comment 'armarium: guest DNS through the host resolver'
# from inside the guest, and it must answer for a name that is NOT in /etc/hosts:
getent ahostsv4 github.com
```

**What this failure looks like when you get it wrong.** The agent's own egress is covered by
`hosts_pin` and by the router exception, so translation keeps working and every health check stays
green, while *scraping* is the only thing that depends on the proxy resolving a name. The proxy accepts
the CONNECT, then hangs resolving, and the fetcher reports `ReadTimeout` at exactly its own timeout -
so the app says "the site did not answer", the novel is marked blocked, the job parks, and the two
sites you try both time out at the same 25 seconds. Two sites failing identically is not a site;
check the resolver before you believe the site is slow.

A `hosts_pin` line in `armarium-nftables.sh` pins the router's name to the address the app
pushed, so an agent can reach *the model* with DNS completely broken. That is why the test is
`github.com`: the thing you are checking is the part the pin cannot cover for. Right now the host side "VM egress rule present" check isn't part of the doctor but is documented in DESIGN.md (step 8 lists it as `vm_egress_rule`). `vm_firewall_egress` is a separate check that confirms the guest's own firewall confines the guest's egress connections to its proxy.

For VM to the app's submit listener:

The connection from the VM to the host's submit listener is a connection to the host computer itself and thus gets caught by the host firewall's INPUT rule (UFW defaults to INPUT DROP) before the app ever sees it.

On 2026-12-06 with a guest running at 192.168.122.91 and the host on 192.168.122.1 on Arch Linux using the libvirt default network, pings from the guest to the host were answered but all TCP connections to the host simply timed out (they were not refused). This can be easily mistaken for the app itself being down.

The following rule will allow the guest to connect to the app's scraper submit listener on port 8791 (or your `$ARMARIUM_SUBMIT_PORT`) from the whole 192.168.122.0/24 subnet:

```sh
sudo ufw allow in on virbr0 to 192.168.122.1 port 8791 proto tcp from 192.168.122.0/24 comment 'armarium: scraper VM submits chapters'
```

Note that when the submit listener is a Docker published port, the connection will be DNAT'ed and therefore not pass through the host's INPUT chain but through FORWARD/DOCKER instead. Exactly which rule you need to add will depend on where you've published the port to. Verify connections from the guest and add the rule to the firewall chain they're being dropped in.

To verify, from inside the guest, with the machine token the guest was built with (`.env` on the host, `/etc/armarium/guest.env` in the guest):

```sh
curl -m 5 -H "Authorization: Bearer $ARMARIUM_SUBMIT_TOKEN" http://192.168.122.1:8791/machine/healthz
```

It should respond with HTTP 200. If it times out, the host firewall is dropping the connection.

`./deploy/guest/local-loop.sh` runs the whole flow - API adds the novel, worker pushes the allowlist, guest probes and fetches through its own proxy, chapters land in the app's database with the raw bytes beside them, and the guest's firewall counters are printed afterwards. Against a booted guest on this laptop it took about four minutes, most of that the politeness interval the guest waits before the bulk download; that wait is the feature, not the fault.

## Step 4: App install and env

Decided 2026-12-07: the app is installed the way servitor is, not as a published container image.
`ref/servitor` (a local reference clone) has no Dockerfile and no CI, and its deploy scripts push a host
checkout into place - `/opt/servitor-repo` cloned on the host, `deploy/sync.sh` copying config/lib/app
into `/var/lib/servitor/*` and `/opt/servitor/app` against an **image-owned venv the sync preserves and
restores if the pushed tree does not import**, `doctor.sh` verifying, `update.sh` rolling back. The
Armarium equivalents are the three scripts that deliberately do not exist yet (`make sync|update|doctor`
stop here instead of pretending), and they should be written against those proven files with the paths
mapped - `/opt/armarium-repo` is already what the panel-do merge below expects; pick the app directory
when the scripts are written and use it everywhere.

So: do not add a Dockerfile or a workflow to this repo, and do not wait on a
`ghcr.io/pietrasik/armarium` tag, because nothing builds one. The compose block below stays as the
shape the panel would use if the app were ever containerised, and it is unverified either way.

Add the following to `docker-compose.yml`

```
    armarium:
      container_name: armarium
      hostname: armarium
      image: ghcr.io/pietrasik/armarium:0.5.0
      environment:
        ARMARIUM_BIND: 0.0.0.0
        ARMARIUM_PORT: 8790
        ARMARIUM_SUBMIT_PORT: 8791
        ARMARIUM_DB: /models/armarium/store/armarium.sqlite3
        ARMARIUM_STORE: /models/armarium/store
        ARMARIUM_EDGE_KEY: ${ARMARIUM_EDGE_KEY}
        ARMARIUM_VM_IP: ${ARMARIUM_VM_IP}
        ARMARIUM_SUBMIT_TOKEN: ${ARMARIUM_SUBMIT_TOKEN}
        OMNISSIAH_API_KEY: ${LLM_API_KEY}
        ARMARIUM_LLM_API_KEY: OMNISSIAH_API_KEY
      healthcheck:
        test: ["CMD", "curl", "-f", "http://127.0.0.1:8790/healthz"]
        interval: 30s
        timeout: 5s
        retries: 2
      volumes:
        - type: bind
          source: /models/armarium/store
          target: /models/armarium/store
      restart: unless-stopped
      labels:
        panel.manage: "Armarium"
        panel.category: "Reading"
```

Note that you need to adjust uid/gid like the searxng block, because the app runs as nonroot user inside the container.

Also `cp .env.example .env`, chmod 600 and fill it in (the .env gets parsed literally by both the app and `make`, it must never be `source`d by anything else; systemd and docker compose should get the same bytes as the app)

The env variables and secrets needed:

| var | where | what it does |
|-----|-------|--------------|
| ARMARIUM_EDGE_KEY | .env and /opt/armarium-repo/.env | credential for the app (Traefik armarium-edge middleware) |
| ARMARIUM_VM_IP, ARMARIUM_PORT | /opt/armarium-repo/.env | address/port for the VM’s ingress/dispatch API (the app’s outbound target) |
| ARMARIUM_SUBMIT_PORT | portcullis .env | the app’s internal submit listener port (the port the Traefik service URL must never point at) |
| ARMARIUM_BIND, ARMARIUM_EDGE_SUBNET, ARMARIUM_OPS_SUBNET | /opt/armarium-repo/.env | guest firewall configuration |
| ARMARIUM_SUBMIT_TOKEN | app container and VM env (both halves verify it) | credential for the machine API in both directions |
| ARMARIUM_DB, ARMARIUM_STORE | .env | paths to SQLite DB and on-disk file store |
| OMNISSIAH_API_KEY (== LLM_API_KEY value) | app container env and VM env | credential for the fleet’s LLM router for both planes - the VM’s Pi sessions and the app’s translation calls |
| ARMARIUM_LLM_API_KEY | app container env | name of the env var holding the model key, resolved at call time |
| ARMARIUM_STORE_PREFIX, ARMARIUM_PANEL_ENV, ARMARIUM_REPO_ENV, ARMARIUM_TRAEFIK_DYNAMIC | /opt/armarium-repo/.env | host paths the doctor reads (they exist so none of them are hardcoded in the app) |

`python -m app.main` (role all) starts UI/API server + SPA + submit listener + the workers (can start `ui`, `submit` and `worker` roles separately if needed). The app has no internet route because it doesn’t need it.

Without setting ARMARIUM_EDGE_KEY it will refuse to listen on anything but loopback (so if a container comes up and “works” without that key, it’s a misconfiguration not a success). It runs both listeners in the same event loop so a listener that fails to bind will not limp on.

## Step 5: Config sync (app -> guest)

What has to travel is:

- the domain allowlist - UI edits it into SQLite, the app pushes it to the VM guest, the guest then journald logs the change and reports a hash back to be compared in doctor’s `allowlist_sync` check
- model config
- mirrored /etc/hosts pins (so fleet hostnames like llm.pietrasik.top resolve in the guest)

The manual equivalent will be panel -> armarium-sync. `deploy/sync.sh` is not implemented yet.

## Step 6: Traefik et al

Checklist (do VM definition and start before the rest - portcullis doctor reads route file->domain and make update gates and rolls back automatically):

- [x] Define scraper VM and start it
- [x] Add service to compose/docker-compose.yml
- [ ] `/opt/panel/traefik/dynamic/armarium.yml` — the file is written (`deploy/portcullis/traefik-dynamic/armarium.yml`); substitute `__ARMARIUM_HOST__` / `__ARMARIUM_PORT__` and merge into the panel:

```yaml
http:
  routers:
    armarium:
      rule: "Host(`armarium.pietrasik.top`)"
      entrypoints:
        - websecure
      service: armarium
      middlewares:
        - auth-chain@file
        - armarium-edge@file
  services:
    armarium:
      loadBalancer:
        servers:
          - url: http://armarium:8790
        responseForwarding:
          flushInterval: 100ms
        passHostHeader: true
        # SSE streams must not get a proxy response timeout.
        # (Don’t add any unknown loadBalancer key: they get silently ignored in Traefik v3.)
```
No Traefik route for the scraper VM as it only communicates with the app container
- [ ] `/opt/panel/traefik/dynamic/middlewares.yml` — the middleware block is written (`deploy/portcullis/traefik-dynamic/armarium-edge-middleware.yml`), and its placeholder is guarded by the two checks in `deploy/portcullis/fragments.md` §2 (armarium-edge middleware), injects `X-Armarium-Edge-Key: __ARMARIUM_EDGE_KEY__` (and into .env.example)
- [ ] setup/01-secrets.sh — see `deploy/portcullis/fragments.md` §1 for the slice to add. generate the new secret. setup/common.sh: sed for `__ARMARIUM_EDGE_KEY__` (and the grep for leftovers)
- [ ] setup/common.sh: `check_armarium_edge_key()` — function body in `deploy/portcullis/fragments.md` §3, written against Servitor's contract
- [ ] Authelia rules (two, above the *.pietrasik.top wildcard rule):

```yaml
- domain: armarium.pietrasik.top
  policy: two_factor
  subject: ['group:admins']
- domain: armarium.pietrasik.top
  policy: deny
```

- [x] `sudo ufw route allow from <ARMARIUM_VM_IP>/32 comment 'armarium VM egress'`
- [ ] panel-do: new actions armarium-status, armarium-vm-restart, armarium-sync, armarium-doctor. Add them as a block in ACTIONS section of panel-do/main.go (+ registry entries); mirror servitorRepoPath/servitorDeployKey consts (/opt/armarium-repo, /root/.arm/deploy_key), checkManagedScript() before every exec. Healthz probe = one documented exception.
- [ ] setup/07-doctor.sh: new section (tri-state) + cross-check ARMARIUM_EDGE_KEY in both .env files
- [ ] tools/panel-hosts.sh - automatic
- [ ] armarium-vm-boot.service (after docker)
- [ ] setup/08-update.sh - add ARMARIUM_UPDATE=0 at the bottom like SERVITOR_UPDATE

## Step 7: Updating Armarium

The update script will update the guest image on disk (when userland inside it has outgrown its freshness floor), update the container tag, then restart the VM, then restart the container. `sudo make update` (in /opt/armarium-repo, requires sudo since the target runs as root) will check out a known-good tag from the repo, check the doctor on a scratch container, update the VM image, restart the VM, restart the container, doctor again after restarts, rollback on failure.

## Step 8: Running the doctor

`make doctor` tells you the right way to run it, it exits with 2 and prints the following:

On the server

```
.venv/bin/python -m app.doctor        # host + guest checks (can add --json for scripts)
```

On a laptop

```
make doctor-local
```

(host checks SKIP; `model_router` will legitimately FAIL there if there is no key configured, do not “fix” that by pointing the app at another endpoint!)

The doctor checks:

| check | what it asks | what to do if it’s not OK |
|-------|--------------|---------------------------|
| app_healthz | App responds to healthz | check the app container’s logs, check it’s up and has all the env vars |
| db_writable | SQLite DB is writable | fix permissions on the file (or the /models/armarium/store directory containing it) |
| blob_store | blob store disk mounted - and both it and the guest state disk resolve to the /models filesystem (not to the root fs) | move ARMARIUM_STORE, fix the path in .env, make update |
| model_router | model router present (and the configured model name is loaded and reachable) | configure a model seat in the panel, put that router in Armarium’s app settings (and then it needs updating) |
| edge_key | ARMARIUM_EDGE_KEY agrees in both .env files | check them and fix any disagreement |
| traefik_routes | Traefik service URL for armarium router only points at the UI port; no router rule claims the internal submit port/namespace | fix Traefik routes, don’t route :8791 or any of the unrouted hosts |
| vm | VM running | make update, panel -> armarium-vm-restart |
| vm_firewall | VM firewall running (guest nftables) | make update, panel -> armarium-vm-restart |
| vm_firewall_egress | VM firewall EGRESS denies RFC1918/edge subnet except the app, link-local (and has exactly the allowed router exception) | make update, panel -> armarium-vm-restart |
| vm_egress_rule | VM egress rule present | sudo ufw route allow ... (see step 3) |
| allowlist_sync | allowlist of novel site domains applied in the guest matches the DB row | panel -> armarium-sync |
| adapter_fixture | run one scraper session for an adapter fixture | make update, panel -> armarium-sync |
| model_call | call the model router end-to-end | make update, panel -> armarium-sync |

## Step 9: Day 2

| need | do |
|------|----|
| status | panel -> armarium-status |
| planned reboot of VM | panel -> armarium-vm-restart |
| config sync | panel -> armarium-sync |
| doctor | panel -> armarium-doctor |
| add a novel | paste URL into the UI |
| retry a failed chapter | button on chapter page |
| rename term everywhere | glossary edit, hit “rename term” button |
| rotate keys | edit both .env files, make update, then armarium-sync |
| update VM guest image | sudo make update in /opt/armarium-repo |

## Step 10: Backups and rollback

TODO

## Step 11: Troubleshooting

TODO

## Step 12: What’s not implemented yet

Written and dry-run proven on a dev box: `deploy/sync.sh` (asks the guest what it holds and pushes only a difference, through the worker's own two methods), `deploy/doctor.sh` (`app.doctor` plus the live `/healthz` probe the app cannot make of itself), `deploy/update.sh` (refuses while an agent run is in flight; never touches the store, the database, the adapter directory or the guest image), and `deploy/guest/armarium-vm-boot.service`.

Still genuinely unimplemented, and not scriptable from a laptop: the Portcullis merges (the `armarium-edge` middleware that injects the edge credential, the Authelia rule, `check_armarium_edge_key()`, the `panel-do` actions, the doctor section in the panel's own doctor), the server-profile guest image (8 GB / 4 vCPU — every image built so far records the laptop profile in its manifest), and the enable step for the boot unit. Until the edge middleware and the Authelia rule exist, nothing may be routed: with `ARMARIUM_EDGE_KEY` unset the app binds loopback by design, and that is the state to deploy into first.
