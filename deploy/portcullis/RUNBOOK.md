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

It bakes in: the guest-side dispatch agent listening on `ARMARIUM_PORT`, nftables (ingress only from the edge subnet plus the app exception; egress proxy-only, deny RFC1918/link-local except the app, one documented router exception), the egress proxy with a DB-pushed domain allowlist, the agent model config convention `agent-config/models.json`, and a `/guest/healthz` endpoint that reports firewall state (active, egress.proxy_only, egress.deny_private, egress.deny_direct_80_443, router_exception, app_exception) because the doctor reads it.

**Two secrets are baked into the image and the build refuses to bake them empty**: `ARMARIUM_SUBMIT_TOKEN`
(the machine token the agent authenticates with, and the only credential that can push anything into the
box — so a guest built without one cannot be repaired, only rebuilt) and `ARMARIUM_LLM_API_KEY` (the
model key, step 4). Both are blank in a fresh `.env`, which is why the refusal comes first in the script
and before the root check: an empty line in a config file should not cost a rebuild of the disk.

`build.sh` also writes `/etc/systemd/system/armarium-agent.service.d/30-memory.conf`, sizing the agent
session cgroup from the guest's RAM (`ARMARIUM_GUEST_RAM_MB`, 8192 on the server profile) rather than
shipping one constant for every box. It is a drop-in and not an edit of the unit because the image
manifest hashes the installed unit against the checkout to answer "is this VM behind?", and rewriting the
unit during the build would report permanent drift. See step 4 for what that means for `agent_concurrency`.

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
`ghcr.io/pietrasik/armarium` tag, because nothing builds one.

**What supervises the app: a systemd unit, not compose.** `deploy/systemd/armarium.service` is the unit,
and `sudo deploy/setup.sh` installs it — rewriting the `/opt/armarium-repo` prefix if the checkout lives
elsewhere, and writing `/etc/systemd/system/armarium.service.d/state.conf` with a `ReadWritePaths=` list
generated from `.env`, because `ProtectSystem=strict` makes the rest of the filesystem read-only and
systemd cannot interpolate an `EnvironmentFile` value into a path. The unit is `Type=exec`,
`User=armarium`/`Group=armarium`, `Restart=always`, `TimeoutStopSec=180` (a chapter is a model call, and
killing it at 90 s would abort work the guest is billing for), and it runs
`.venv/bin/python -m app.main --role all`. `setup.sh` also creates that user, owns the state directories
named in `.env` (the DB's directory, the store, the adapter directory, the library) to it, and puts
`.env` at `root:armarium` `0640` — the app needs to read it, nothing needs to write it as itself.
Enable it, do not start it: the doctor in step 8 is the gate.

The compose block below is kept as the shape the panel would use if the app were ever containerised. It
is **not** the deployment path and nothing in this repo builds the image it names.

Add the following to `docker-compose.yml` *(not the deployment path — see above)*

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
| ARMARIUM_SUBMIT_TOKEN | the app's env and the VM's env (both halves verify it) | credential for the machine API in both directions || ARMARIUM_DB, ARMARIUM_STORE | .env | paths to SQLite DB and on-disk file store |
| OMNISSIAH_API_KEY (== LLM_API_KEY value) | the app's env and the VM's env | credential for the fleet’s LLM router for both planes - the VM’s Pi sessions and the app’s translation calls |
| ARMARIUM_LLM_API_KEY | the app's env | name of the env var holding the model key, resolved at call time |
| ARMARIUM_STORE_PREFIX, ARMARIUM_PANEL_ENV, ARMARIUM_REPO_ENV, ARMARIUM_TRAEFIK_DYNAMIC | /opt/armarium-repo/.env | host paths the doctor reads (they exist so none of them are hardcoded in the app) |

`setup.sh` writes the secrets themselves, and the split between them is the thing to understand before
routing anything:

- `ARMARIUM_EDGE_KEY` and `ARMARIUM_SUBMIT_TOKEN` are **generated** here (48 random bytes each) when the
  line is missing or empty, and an existing value is never overwritten — so a re-run is safe and a key
  rotation is a deliberate edit. The edge key then has to be copied into the panel's `secrets.d` by hand,
  because issuing a Traefik secret is Portcullis' job and Armarium has no business writing into another
  service's secrets.
- `ARMARIUM_LLM_API_KEY` is **not** generated. It is the fleet's model key, and Portcullis is its source:
  `setup.sh` reads `LLM_API_KEY` out of the panel's env (`ARMARIUM_PANEL_ENV`, which names that file and
  is unset by default so nothing goes looking for it on a box with no panel) and copies it across. The
  legacy name `OMNISSIAH_API_KEY` is tried second for older panel checkouts. If neither is there the
  script warns and leaves the line alone, because minting a key the router will refuse is worse: every
  agent run comes back with a 401 and the operations page just says `failed`.
- Armarium never writes to the panel's `.env`. Portcullis deliberately does not generate `LLM_API_KEY`
  either (`setup/01-secrets.sh` only warns when it is unset) — the fleet's model key is issued outside the
  panel, the operator pastes it once, and Armarium mirrors it instead of keeping a second one to rotate.
- The read goes through `deploy/guest/parse_env.py --only NAME FILE` rather than `grep` or `source`: the
  panel's env is parsed literally everywhere in this fleet (sourcing it as root runs whatever a stray
  `$(...)` inside a secret says), and dumping the file to read one line prints every other secret in it.
- Both secrets are baked into the guest image by step 1, which refuses to build without them. That is why
  the key must be in the panel's env *before* the image is built, and why rotating it means a rebuild: the
  running image holds the value its agents call with.

`python -m app.main` (default `--role all`) starts the UI/API listener, the SPA and the machine submit
listener in one event loop, and the queue loop in a thread of the same process (start `ui`, `submit` or
`worker` separately only when you are debugging one of them — a production unit runs `all`). Until
December 2026 `--role all` started the two listeners and nothing else, which is how a server can sit with
a full queue translating nothing while every page looks alive; the queue loop now reports itself every 15
seconds into a `worker_heartbeat` setting, `/healthz` answers with `worker_age_s`, the Operations page
prints it, `doctor.check_worker` warns when it is more than two minutes old, and a worker thread that
dies takes the process down with it rather than leaving a listener serving an unread queue. The app has
no internet route because it doesn't need it.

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

There is no container tag to update. `sudo make update` (in `/opt/armarium-repo`, needs sudo because the
unit is root-managed) does this, in this order: refuse to start while an agent run is in flight (a chapter
the guest is billing for is not something to interrupt), `git checkout --detach <ref>` in the host
checkout, restage the venv with `pip install -c constraints.txt -e .`, `systemctl restart armarium`, poll
`/healthz`, and then — separately, because `/healthz` answers from the listener and would happily answer
with a dead queue inside — wait for a *fresh* `worker_age_s` before calling the update done, and run
`deploy/doctor.sh` if the heartbeat is missing or stale.

`REF=<ref>` names what to check out (default `HEAD` of the current branch); `DRY=1` prints it all. It
touches code and the venv only: never the store, the database, the adapter directory or the guest image.

Rolling back is the same script with the previous ref (`sudo make update REF=<old>`), and it works because
the deployment is a git checkout — but the database does not go backwards with it. `migrate()` only adds
columns, so a rollback to code that does not know about a column is fine and a rollback to code that
*reads* a column a newer release stopped writing is not. If a release needed a real data change, take a
copy of the SQLite file and the store prefix before applying it (step 10).

The guest image is a separate act on purpose: `make guest` (or `deploy/guest/build.sh`), then the
undefine/define/start dance in AGENTS rule 26, because a rebuilt image and a stale registered domain boot
into a root filesystem that no longer exists.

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
| worker | did the queue loop report a heartbeat in the last two minutes | `journalctl -u armarium` — a unit can be up, answering `/healthz` and translating nothing (see step 4) |
| systemd_unit | `armarium.service` is installed, enabled and active | `deploy/setup.sh` installs it; `systemctl status armarium` for why not |
| guest_domain | the libvirt domain exists and is running, and is on the network `.env` names | `virsh -c qemu:///system list --all`, `virsh start armarium-guest`; a rebuilt image with a stale registered definition is AGENTS rule 26 |
| guest_network | the libvirt network is active and autostarted, and its address agrees with `ARMARIUM_VM_IP`'s network | `virsh net-start default && virsh net-autostart default` |
| ufw_guest_dns | DNS from the guest reaches the host on `virbr0` (a `route allow` rule matches nothing here) | the exact `ufw allow in on virbr0 … port 53` line is in step 3 — prove it with `getent ahostsv4 github.com` inside the guest, never with a name from `/etc/hosts` |
| ufw_submit_port | the app's submit port is reachable from the guest's network, on the bridge interface | the `ufw allow … on virbr0` line in step 3; with `INPUT DROP` a ping is answered and a TCP connect is not, which looks like a dead app |
| state_dirs | the DB/store/adapter/library directories exist and are writable by the service user, and nothing state-bearing is world-writable | chown to `armarium` (step 4), or re-run `deploy/setup.sh` |

`deploy/doctor.sh` (which is what `make doctor` runs) exits 0 ok, 1 warn, 2 fail, and it captures the
Python doctor's status rather than letting `set -e` end the script before the live edge probe runs — that
bug made the edge probe dead code. The host checks in `app/doctor_host.py` **skip** with a reason when a
tool or a privilege is missing (a laptop is not the server, and a laptop that fails for not being the
server teaches nobody anything), and they never guess an address: the host address and network come from
`virsh net-dumpxml`, and they talk to `qemu:///system` because the boot unit starts the guest as root and
a bare `virsh` from a normal user's shell reads a session URI that has no domains in it. `fail` is
reserved for what is actually wrong on the box that claims to be the server.

## Step 9: Day 2

| need | do |
|------|----|
| status | panel -> armarium-status |
| planned reboot of VM | panel -> armarium-vm-restart |
| config sync (allowlist + adapters by digest) | `make sync` until the panel action exists, then panel -> armarium-sync |
| library cache disagrees with the cast files | `python -m app.library.reconcile --all` (the files are the truth; `library_index` is the cache) |
| doctor | panel -> armarium-doctor |
| add a novel | paste URL into the UI |
| retry a failed chapter | button on chapter page |
| rename a name everywhere | “Rename…” on the cast card (`POST /api/novels/{id}/library/rename`): re-renders the final chapters into new stored objects, re-queues the rest, and reports the spellings it rewrote and the annotations that could not follow |
| rotate keys | edit both .env files, make update, then armarium-sync |
| update VM guest image | sudo make update in /opt/armarium-repo |

## Step 10: Backups and rollback

Decided December 2026: **there is no backup tooling and none is planned.** `specs.md` does not ask for
any, and a half-trusted first deploy is not the place to invent one. What this section is therefore for is
the two facts that remain true with or without a tool: what would have to be taken together, and what
rebuilds itself. `DESIGN.md` says the same thing, and one of them used to promise a tool the other said
did not exist.

The other half of the same worry is the opposite direction - a store that only ever grows - and that has an
answer: a finished book is archived, and an archived novel can be purged (`DELETE /api/novels/{id}`,
or the button on the archived shelf), which reports the bytes first via `GET /api/novels/{id}/space` and
reclaims the raw pages, the extracted text, every translation candidate, the model answers that failed to
parse, the job directories and the novel's library directory. A purge will not touch a novel that is still
on the shelf or one with work in flight, and it never deletes the site's adapter or the site's politeness
ledger, neither of which belongs to one book. The object store is immutable for the life of a novel; this is
the act that ends the life.

What a backup has to contain, if the operator ever decides to take one — small, and it has to be taken
together, because the database holds *pointers* into the store:

| what | where | why it is on the list |
|------|-------|------------------------|
| SQLite database | `ARMARIUM_DB` | every pointer: which revision and which translation is current, the queue, the pace ledger, the allowlist, the adapter rows |
| object store | `ARMARIUM_STORE` | the bytes those pointers name: raw HTML, extracted text, every translation ever accepted, model answers that failed to parse, stored adapter sources |
| cast files | `ARMARIUM_LIBRARY` | the human's decisions — `locked:`, the names, `style.md`, the open questions. Nowhere else in the system holds them |

Take them consistently: `systemctl stop armarium && cp -a <db> <store> <library> <backup> && systemctl start
armarium`, or `sqlite3 <db> '.backup <path>'` while it runs and copy the rest — a store copied against a
database copied ten minutes later is a book whose chapters point at objects that did not exist yet.

What deliberately does **not** need a backup, because the system rebuilds it: `ARMARIUM_ADAPTER_DIR`
(materialised from store + table on every start), `library_index` (a cache rebuilt from the cast files by
`python -m app.library/reconcile`), the guest's `/var/lib/armarium` (tmpfs: the allowlist, the router
exception, the adapters and the pacing all get re-pushed, and pacing re-learns in one chapter), the guest
image (rebuildable from `pins.json` + `build.sh`, which is why `build.sh` prunes old images instead of
hoarding them — each one is a plaintext copy of the machine token and the model key), and the venv
(`constraints.txt` pins it).

Rollback is `sudo make update REF=<previous>` plus, if the release changed data, the copies taken above.
`migrate()` only ever adds columns, so old code against a newer database is the safe direction.

## Step 11: Troubleshooting

In the order that has actually found things:

1. `systemctl status armarium` and `journalctl -u armarium -n 100`. The unit is `Type=exec`, so the
   reason a listener refused to bind is in the journal, not in a mystery restart.
2. `curl -s http://127.0.0.1:$ARMARIUM_PORT/healthz` and read `worker_age_s`. `null` or large means the
   HTTP face is alive and **nobody is working the queue** — that is a different failure from a down app,
   and the Operations page shows the same number next to the queue for exactly that reason.
3. `python -m app.doctor --host` (as root, or `deploy/doctor.sh`). Anything that SKIPs is a check that
   could not run here, not a pass.
4. Queue stuck on `ready` with a `not_before` on it? That is the pace ledger, not a hang: the Operations
   page shows the host and when it may be asked next. `site_request_gap_s` defaults to 240 s plus jitter,
   per host, and two novels on one host are one site being asked twice.
5. A scrape that fails *after* the site was contacted, with `422 no adapter matches` or a `403` from the
   guest's own proxy: the guest is a rebuilt or rebooted box and has no site knowledge at all (adapters
   and allowlist live in tmpfs). The worker pushes both before it spends a site's bound; if you are
   seeing this, the push is what broke, not the adapter.
6. Guest up but nothing answers the app: check the host firewall first (`ufw status numbered`, step 3)
   with the rule on `virbr0` — with `INPUT DROP` the guest pings the host fine and every TCP connect to it
   times out, and guest DNS is a packet *to* the host, not a forwarded one.
7. A chapter that will not converge: read the chapter's log, then its findings. Rounds count as *reviews
   of the chapter*, not as rows on one candidate — a fix stores a new candidate, and a per-candidate
   counter would restart at one and make the bound unreachable — so `stalled` names how many blocking
   findings survived how many fix rounds, and the findings are kept verbatim against the candidate they
   describe. Read the current candidate's list rather than reconstructing history.

## Step 12: What’s not implemented yet

Written and dry-run proven on a dev box: `deploy/sync.sh` (asks the guest what it holds and pushes only a difference, through the worker's own two methods), `deploy/doctor.sh` (`app.doctor` — including the host checks in `app/doctor_host.py` — plus the live `/healthz` probe the app cannot make of itself), `deploy/update.sh` (refuses while an agent run is in flight, installs against `constraints.txt`, and refuses to call an update done until the worker heartbeat is fresh), `deploy/setup.sh` (packages, the `armarium` service user, the state directories, the systemd unit and its `ReadWritePaths` drop-in, the libvirt network and the firewall rules), `deploy/systemd/armarium.service`, and `deploy/guest/armarium-vm-boot.service`.

Not proven from a dev box, and that is the honest list: `setup.sh`, `doctor.sh` and `update.sh` have never
run against a real `armarium.service` on the server, the host checks have never seen the server's ufw
state, and the guest images built here record the laptop profile in their manifest.

Still genuinely unimplemented, and not scriptable from a laptop: the Portcullis merges (the `armarium-edge` middleware that injects the edge credential, the Authelia rule, `check_armarium_edge_key()`, the `panel-do` actions, the doctor section in the panel's own doctor) and the server-profile guest image (8 GB / 4 vCPU — every image built so far records the laptop profile in its manifest). Until the edge middleware and the Authelia rule exist, nothing may be routed: with `ARMARIUM_EDGE_KEY` unset the app binds loopback by design, and that is the state to deploy into first.

Two things this document used to call unimplemented and are not: the boot unit's enable step (`setup.sh`
installs `armarium-vm-boot.service`, enables it, and restarts it if libvirt is already up; step 2's
`systemctl is-enabled` is how to check a box you did not set up yourself) and the *real browser* tier in
`app/fetch.py`. That one is still open and is written here as open on purpose: the adapter contract can
ask for a browser (politeness tier `browser`) and `HttpFetcher` implements the protocol, but no
implementation ships, `pins.json` installs no browser, and a scraper that reaches a site the plain fetcher
cannot read fails with `NoBrowser` and the reason 'this box has no browser' — which is the correct answer,
not a bug. The brief for it is `specs.md`: *"if website requires real browser with adblock to not block
the scraping then it should be used"*. It needs a second uid (the browser holds the egress; the agent that
writes code must not drive it), its own entry in `ARMARIUM_EGRESS_PORTS`, an adblocker whose updates need
egress at boot, and a memory ceiling of its own. Nobody has priced any of that.
