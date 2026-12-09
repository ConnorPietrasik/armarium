Armarium RUNBOOK.md

This runbook covers installing Armarium to your home server for the first time (by your hand) and then doing Day 2 operations after that.

What has and has not been run, stated where the operator will read it: the guest image has been
built and booted under libvirt on the dev box. `0.2.6` is the image that carried the long proof — a
real site's adapter drafted by the pipeline, ten chapters translated, reviewed and marked `final`,
through `ARMARIUM_LIVE=1 make test-live` — and it is still the only image that carries ten chapters.
`0.2.13` is the image this checkout builds and the one booted here, proved three ways on 2026-12-09:
the box's own `armarium-agent-smoke.sh` (one translator turn — tools, proxy, a file left behind);
`deploy/guest/local-loop.sh` end to end (61 chapters fetched through the guest's proxy into the
database, allowlist and adapter pushed by the worker, the guest's egress still shut behind its
proxy); and `ARMARIUM_LIVE=1 make test-live` against the real router — `4 passed, 1 skipped`, the
skip being the real-site scrape, and the pass including one chapter driven from Chinese to a `final`
translation with the librarian filing what it learned. Six builds sit between them and four were
failures the offline suite structurally cannot see: `0.2.8` baked a `guest.env` corrupted by a
backtick in an unquoted heredoc (rule 6a); `0.2.9` could not translate a single chapter because `pi`
sends a thinking level this router refuses (rule 55); `0.2.10` shipped a per-provider level map that
is false for any fleet of two models (same rule); `0.2.13` fixed the image's own smoke script, which
had been rendering an unparseable `models.json` and blaming the model (rule 57). Running the loop
found a sixth, app-side: an adapter installed while the service runs never reached the guest until a
restart (rule 58). So after any rebuild: boot it the way rule 26 says, run the smoke script, then
`ARMARIUM_LIVE=1 make test-live`, before believing a translation.
All 668 offline tests pass without
network, VM, model or server (`make test` 340, `make integration` 328). What has **not** been run
anywhere: this whole runbook on the server. `deploy/setup.sh`, `doctor.sh`, `update.sh` and `sync.sh`
have never run against the server's `armarium.service`, the host checks have never seen the server's ufw
state, and nothing in `deploy/portcullis/` has been merged into the panel. Every command below that
relies on a detail of your host must be verified before running it.

The step numbering is load-bearing (the Makefile points to it): `make guest` (step 1), `make sync` (step 5), `make update` (step 7), `make doctor` (step 8)

## Step 0: Topology and prerequisites

```
                 +--------------------------------------------------------------+
                 | Portcullis (docker compose stack)                            |
 browser --------> Traefik :443, Authelia forward-auth, panel-api LLM router    |
                 +--------------------------------------------------------------+
                 +--------------------------------------------------------------+
                 | Armarium                                                     |
                 | - app: one unprivileged systemd unit, no internet egress     |
                 | - scraper VM (only thing with internet egress)               |
                 +--------------------------------------------------------------+
```

The app is **a host process, not a container**: `deploy/systemd/armarium.service`, `User=armarium`, running `python -m app.main --role all` — the UI/API on `ARMARIUM_PORT` (default `8790`, the only port Traefik is allowed to route to), the machine submit listener on `ARMARIUM_SUBMIT_PORT` (default `8791`, never routed), and the queue loop in a thread of the same process. There is no Dockerfile and no image tag; this is the shape Servitor deploys in.

**Re-measure this before you act on it.** Every bullet below is what `deploy/survey.sh` printed on the day
this was written, and a host moves: on the box this was written for the survey said "libvirt's `default`
network is defined but `inactive`… and `virbr0` does not exist" and "no rules on `virbr0` at all", and both
were true then and neither is true now. Re-run it (`sudo ./deploy/survey.sh > survey.txt`) and diff it
against what you are about to do — this is the document a deploy is planned from, which is the same reason
its own two lines were wrong: `virbr0 address/net` and `network of <domain>` printed *nothing* on a host
where both facts were true, because they matched `<ip address="` and `type="` against XML libvirt prints
with single quotes, and because a bare `virsh` run by a non-root user reads a session URI that contains no
networks and no domains. Both are fixed (the address now comes from `ip`, the URI is pinned, and
`test/check_contract.py` fails any shell that matches an XML attribute by double quote again). A blank line
in that survey is now a bug to report, not a fact about the host — which is the difference between a plan
and a guess.

The scraper VM is the only component with internet egress (and even that only through its own proxy, which enforces a domain allowlist). It listens for dispatch jobs on port `ARMARIUM_PORT` on the libvirt bridge (`ARMARIUM_VM_IP`, say `192.168.122.91`) and posts the scraped chapters to the app’s submit listener (with the shared machine token `ARMARIUM_SUBMIT_TOKEN`, verified in both directions). There’s no Traefik route for the VM.

Because the app is a host process and the guest sits on `virbr0`, the address the guest admits dispatches **from** is the bridge, not the docker edge segment: `ARMARIUM_OPS_SUBNET` (default `192.168.122.0/24`) is what actually admits the app and operator SSH, and `ARMARIUM_EDGE_SUBNET` only matters if something on the docker network is ever given a route to the guest. The guest firewall admits `ARMARIUM_GUEST_PORT` from both and nothing else.

The model router is OpenAI-compatible, base URL `https://llm.pietrasik.top/v1` (which is the default in the app settings), model `default` — measured against that router, it serves `default` and `Qwen3.8-Flash-Next`, and `radiance` is the router's own name rather than a model id. Inside the VM that name resolves because the **router exception the app pushes carries the address with it**: `armarium-nftables.sh` pins the router's hostname to the literal address it was given (`hosts_pin` in `/guest/healthz` reports what it pinned). Nothing in the guest resolves a name it was not told, and the firewall never asks a resolver what it may reach.

Nothing in the translation path caps what the model may do: the output budget is the model's own context window minus the prompt, previous chapters go into the prompt whole, and `thinking` defaults to `auto` (reasoning on; re-asked without it, with a note on the chapter, only if the model burns the whole budget thinking instead of answering). `timeout_s` defaults to 1800 because a thinking model filling a window takes minutes; set it to
`0` for no client timeout at all, which is what this box runs, because the wrong number here
kills a chapter that was going to answer. Which model answers is per role
(`provider.roles`: translator/reviewer/fixer/librarian/adapter_drafter/adapter_reviewer, each may name
`model`, `base_url`, `thinking`, `max_output_tokens`) — nothing else can differ per role, so an override
cannot give one role a smaller window. Preflight checks every model any role will call and names the role
that asked for a model the router does not serve.

The SQLite DB (which is also the job queue) and the content-addressed blob store will be under `ARMARIUM_DB` and `ARMARIUM_STORE` on the `/models` filesystem (the doctor will FAIL if it’s on the root one). The unit runs as `armarium` and `deploy/setup.sh` creates and owns every state directory `.env` names to that user. **Nothing else creates the database or the store directories**: the service does, as its own user, on its first run. A doctor, sync or update run as root (the doctor needs root for `ufw status`) that *created* them would leave a root-owned queue in a directory the service owns — which is why `deploy/doctor.sh`, `deploy/sync.sh` and `deploy/update.sh` refuse a database that does not exist yet rather than opening one into being.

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
  So the app's `REPLACE_ME_HOST` (step 6) is a docker host-gateway address, and `ARMARIUM_BIND` has to name an
  address on that network or the route 502s with nothing in the app's log because the connection never
  arrives; the survey prints every network's gateway for that substitution. `aliasHeadersStrategy: delete`
  is also why a browser cannot forge the edge header under an alias spelling — a guarantee the app assumes,
  which lives in the panel's static config and not in this repo.
- **Ports 8790 and 8791 are free.** `/etc/hosts` has 18 entries and `systemd-resolved` consults it, so any
  name in the host's `/etc/hosts` is answered for the guest too — convenient for the panel's own sites, and
  exactly how a stale entry once sent a guest to the wrong box.

## Step 1: Build the guest image

The guest image gets built by `deploy/guest/build.sh` (fork of Servitor’s build.sh: root, qemu-img, Arch bootstrap, loop mounts, runs in a private mount namespace). It takes **no arguments**: the env file is `$ARMARIUM_ENV_FILE` or `$REPO/.env`, and the image, its kernel, its initrd and `manifest.json` are written to `deploy/guest/images/` in the checkout — that is also where `app.doctor`'s `guest_image_address` check looks, so do not move the directory by hand and expect the doctor to keep comparing the baked address with `.env`:

On a box that has never built a guest, generate the deploy keypair **first** —
`ssh-keygen -t ed25519 -N '' -f deploy/guest/guest_key` — because `build.sh` bakes `guest_key.pub` into
the image and stops with that exact command when it is missing. Both halves are gitignored on purpose:
the private half must never be in git, and committing only the public half would bake a root door into
every image whose private key nobody holds. A fresh clone therefore cannot build until someone makes a
key *on the box that builds*, which is the point.

```
sudo unshare -m deploy/guest/build.sh                    # the server profile: 8 GB / 4 vCPU / 12 G
ARMARIUM_GUEST_RAM_MB=4096 ARMARIUM_GUEST_VCPUS=2 sudo -E unshare -m deploy/guest/build.sh   # a laptop
ARMARIUM_ENV_FILE=/elsewhere/.env sudo unshare -m deploy/guest/build.sh                      # another env
```

**Rebuild before the first real run, whatever else you have rebuilt.** Every image built up to and
including 0.2.6 loses a router push that arrives about a fifth of a second after another one: the guest's
installer ended by deleting *every* pending reload request, including the one the second push had just
written, so the ruleset kept the previous model router while the intent file held the new one — and from
the app's side that is a model timeout on every chapter, with a firewall hole open to an address nobody
uses any more. `AGENTS.md` rule 53 has the measurement (two of four push sequences lost on a live guest,
nought of eight after the fix) and `test/live/test_guest_router_push_live.py` is the regression. The
installer lives in the image, so `make update` cannot deliver the fix: build, then the
undefine/define/start above, then `make sync`.

The profile that was actually built goes into `images/manifest.json`, and `build.sh` keeps the newest two images plus anything a domain still names, because every published image is a plaintext copy of both baked secrets.

**A rebuilt image is not the running guest** (AGENTS rule 26): `build.sh` writes a new `root=UUID=` into `domain.xml` while libvirt keeps the *registered* definition, so a stale definition boots into a root that no longer exists. After every build: `sudo virsh undefine armarium-guest && sudo virsh define deploy/guest/domain.xml && sudo virsh start armarium-guest`.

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

To check for a rule without adding one — the same judgement `deploy/setup.sh` uses before it offers to add
one, and the same one `app.doctor` reports as `ufw_guest_dns` / `ufw_submit_port`:

```sh
sudo ufw status | deploy/ufw_rule.sh --port 53 --proto udp --iface virbr0 --dest 192.168.122.1; echo $?
# and the UI rule, which has no interface to name and a source range instead: exit 0 present, 1 absent
sudo ufw status | deploy/ufw_rule.sh --port 8790 --proto tcp --dest 172.17.0.1 --from 172.18.0.0/16; echo $?
```

Exit 0 present, 1 absent. AGENTS rule 59 is why that script exists rather than a grep: `ufw status` renders
an ingress rule as a bare `ALLOW` and only `ufw status verbose` renders `ALLOW IN`, so a matcher written
against one of the two reads a healthy box as unguarded — which is exactly what the doctor did here, about
rules that were installed and working, while every fixture in the suite was written from the other printing.

**What this failure looks like when you get it wrong.** The agent's own egress is covered by
`hosts_pin` and by the router exception, so translation keeps working and every health check stays
green, while *scraping* is the only thing that depends on the proxy resolving a name. The proxy accepts
the CONNECT, then hangs resolving, and the fetcher reports `ReadTimeout` at exactly its own timeout -
so the app says "the site did not answer", the novel is marked blocked, the job parks, and the two
sites you try both time out at the same 25 seconds. Two sites failing identically is not a site;
check the resolver before you believe the site is slow.

A `hosts_pin` line in `armarium-nftables.sh` pins the router's name to the address the app
pushed, so an agent can reach *the model* with DNS completely broken. That is why the test is
`github.com`: the thing you are checking is the part the pin cannot cover for. The host side of this is now a doctor check — **`vm_egress_rule`** (step 8) answers "can this guest get out at all", accepting either a forwarded rule scoped to the guest's `/32` or a `ufw default allow routed` policy; it was documented here and in `DESIGN.md` for a month before anything implemented it, which is how you get a table nobody can trust. `vm_firewall_egress` is a separate check that confirms the guest's *own* firewall confines its egress to the proxy.

For VM to the app's submit listener:

The connection from the VM to the host's submit listener is a connection to the host computer itself and thus gets caught by the host firewall's INPUT rule (UFW defaults to INPUT DROP) before the app ever sees it.

On 2026-12-06 with a guest running at 192.168.122.91 and the host on 192.168.122.1 on Arch Linux using the libvirt default network, pings from the guest to the host were answered but all TCP connections to the host simply timed out (they were not refused). This can be easily mistaken for the app itself being down.

The following rule will allow the guest to connect to the app's scraper submit listener on port 8791 (or your `$ARMARIUM_SUBMIT_PORT`) from the whole 192.168.122.0/24 subnet:

```sh
sudo ufw allow in on virbr0 to 192.168.122.1 port 8791 proto tcp from 192.168.122.0/24 comment 'armarium: scraper VM submits chapters'
```

**Check the destination against what the app actually binds before pasting it.** The app tells the guest to
post its answers back to *the address the app bound* (`ARMARIUM_BIND`, or `ARMARIUM_SUBMIT_HOST` when you
name one — `Config.submit_url()` owns the rule), because that is the only address with a listener on it.
On a laptop that is the bridge gateway, and the rule above is right. On the server you may well bind the
docker host-gateway address so Traefik's container can reach the UI (the panel-api precedent, and what
`armarium.yml` is generated against); the guest's packets are then addressed to **that** address even
though they arrive on `virbr0`, and a rule scoped to `192.168.122.1` sits in `ufw status numbered` looking
perfect while dropping everything. `app.doctor`'s `ufw_submit_port` compares the rule with the address the
app derives, and `submit_address` prints that address; `deploy/setup.sh` builds the rule from it.

There is no Docker published port here at all — the app is a host process — so this connection goes
through INPUT and nothing else. If you have moved the app into a container against the design, work out
which chain your DNAT puts it in before writing a rule for the wrong one.

To verify, from inside the guest, with the machine token the guest was built with (`.env` on the host, `/etc/armarium/guest.env` in the guest) — and note this is the one test that settles the question, because it comes from the guest and goes to the address the guest was told about:

```sh
curl -m 5 -H "Authorization: Bearer $ARMARIUM_SUBMIT_TOKEN" http://192.168.122.1:8791/machine/healthz
```

It should respond with HTTP 200. If it times out, the host firewall is dropping the connection.

`./deploy/guest/local-loop.sh` runs the whole flow - API adds the novel, worker pushes the allowlist, guest probes and fetches through its own proxy, chapters land in the app's database with the raw bytes beside them, and the guest's firewall counters are printed afterwards. Against a booted guest on this laptop it took about four minutes, most of that the politeness interval the guest waits before the bulk download; that wait is the feature, not the fault.

### The fourth path: the edge to the app's UI (step 6 needs it, and nothing wrote it)

Everything above is the guest reaching the host. One rule points the other way, and it is the rule a
first deploy used to reach step 6 without:

```sh
# Traefik's container -> the app's UI. Derive the range, do not type it: `edge` is an auto-subnet on this
# fleet, so the range in `.env` (docker0's) is not necessarily the range the proxy is on.
sudo docker network inspect edge -f '{{(index .IPAM.Config 0).Subnet}}'   # 172.18.0.0/16 on this box
# the destination is the address ARMARIUM_BIND names — on this fleet 172.17.0.1, docker0's gateway, which
# is the address panel-api binds for exactly this reason (see the two-gateway note below)
sudo ufw allow in from 172.18.0.0/16 to 172.17.0.1 port 8790 proto tcp comment 'armarium UI from the edge network'
# and prove it the way the panel proves its own: from *inside* an edge container, not from the host.
# `/healthz` is the probe because it is the one route that needs no edge credential (AGENTS rule 1), so
# this tests the path and nothing else — a 401/403 here would be a middleware problem, not a firewall one.
sudo docker run --rm --network edge curlimages/curl:8.10.1 -fsS -o /dev/null -w '%{http_code}\n' \
  http://172.17.0.1:8790/healthz
```

Why it is needed: the app is a **host process** and Traefik is a **container**, so a request for
`armarium.pietrasik.top` is a connection from the docker segment to a host address — INPUT, which is DROP.
"The panel already admits the containers" is not true of this one: Portcullis ships an explicit rule for
its own host-resident service over the same segment (`allow from <edge subnet> to 172.17.0.1 port 8010
proto tcp`), its doctor fails when that rule is missing or scoped to a stale range, and its update tail
curls the service *from inside an edge container*. Armarium's route file has always assumed the segment is
admitted — that assumption is the whole reason the edge credential exists, since a neighbour container is
reachable and indistinguishable — and no script in either repo wrote the Armarium half of it.

**Two gateways, and only one of them has anything behind it.** `edge` is its own bridge with its own
gateway (on this box `172.18.0.1`), and docker's default bridge has another (`172.17.0.1`). Portcullis's
own docs say the panel API binds **`172.17.0.1`** and warn that `host.docker.internal` — the *edge*
gateway — is "the gateway IP of the edge network, where nothing is listening". So bind the address the
fleet already uses (`172.17.0.1`), point `REPLACE_ME_HOST` at the same one, and write this rule's `to`
against it; a container reaches it because it is a host address and the container's default route runs
through the bridge. `survey.sh` prints every network's gateway, and `deploy/setup.sh` builds this rule
from `ARMARIUM_BIND` rather than from an address of its own.

What it looks like when it is missing, which is the reason to read this paragraph before step 6 rather than
after: the route answers **502 with nothing in the app's log**, `curl` from the host to the same port
answers 200, and `/healthz` is green. That is *word for word* the sentence this document uses for a
loopback bind, so the natural diagnosis is the wrong file. Check with the third command above (from inside
the network, not from the host): a timeout is the firewall, a 200 is not.

`deploy/setup.sh` writes this rule when `ARMARIUM_BIND` names a non-loopback address and refuses to invent
it when the app still binds loopback — before step 6 that is the correct state, not a missing rule, and a
red firewall line about a box that is deliberately unrouted is one more way to teach an operator to ignore
the doctor. The doctor check is **`ui_edge_rule`** (step 8): it asks `docker network inspect edge` first and
`ARMARIUM_EDGE_SUBNET` only when docker has nothing to say, and it distinguishes *no rule* from *a rule
naming a range that is not the edge's* from *a rule open to `Anywhere`* — because the third is the shape an
operator reaches for when the scoped rule 502s, and it removes the only gate between the WAN and this app.

## Step 4: App install and env

Decided 2026-12-07 and built since: the app is installed the way servitor is, not as a published
container image. `ref/servitor` (a local reference clone) has no Dockerfile and no CI, and its deploy
scripts push a host checkout into place. Armarium copies the *shape* and not the mechanism: the checkout
at `/opt/armarium-repo` **is** the deployment — `deploy/systemd/armarium.service` runs
`.venv/bin/python -m app.main --role all` out of that directory, so there is nothing to copy into
`/opt/armarium/app` and no image-owned venv to preserve. What was taken from Servitor is the discipline
around it: `deploy/setup.sh` (one-time prep), `deploy/doctor.sh` (the gate), `deploy/update.sh`
(refuses while a run is in flight, installs against `constraints.txt`, refuses to call the update done
until the worker heartbeat is fresh, rolls back to `REF=<previous>` the same way), `deploy/sync.sh`
(asks the guest what it holds and pushes only a difference, through the worker's own two methods). All
four exist and have been run on the dev box against a booted guest; none has been run against the
server's unit, which is what step 8 is for. `/opt/armarium-repo` is the path the panel-do merge below
expects; `deploy/setup.sh` rewrites the unit's prefix if the checkout lives elsewhere, but the panel's
`check_armarium_edge_key()` reads `/opt/armarium-repo/.env` literally, so moving it means changing it in
both places.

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

The env file doesn't have to be the checkout's `.env`: `sudo deploy/setup.sh --env /etc/armarium/armarium.env` writes that path to the unit's `EnvironmentFile=` and to the drop-in's header. The same variable, `ARMARIUM_ENV_FILE`, tells `deploy/doctor.sh`, `deploy/sync.sh`, `deploy/update.sh` and `make doctor` which file to read: run them without it on a box that keeps secrets outside the checkout and they read `$REPO/.env`, and if that file also exists (it usually does, from an earlier `cp .env.example .env`) they certify a different deployment than the one running. A directory full of secrets has no business in a git checkout (see the why in AGENTS rule 11): that's why this is the shape of the server.

The env file is `root:armarium 0640`, so all of those scripts need sudo on the server; they now print which file they read and, when they can't read it, they say so in one line rather than running on with built-in defaults. The unit ships `ProtectHome=true`. A checkout under `/home` (any dev box, every first attempt before someone moves it to `/opt/armarium-repo`) then has no python visible to the service: the unit dies at EXEC with "Unable to locate executable .../.venv/bin/python: No such file or directory", and `sudo runuser -u armarium -- <same path>` runs it fine because a hand-run shell has no sandbox. `setup.sh` detects a checkout under a protected home and writes `ProtectHome=read-only` into the same drop-in, with a line saying it did: the service can execute its own code, still cannot read anybody's files, and everything it writes is in `ReadWritePaths=`. A `.env` left in the checkout by a human (mode 0600, from `cp .env.example .env`) is unreadable to the service user and used to restart-loop the unit on `PermissionError: [Errno 13] Permission denied: '.env'` while its real configuration sat complete in `EnvironmentFile=`. It now logs a warning naming the file and starts anyway. Move it out of the checkout rather than chmod it.

Two flags for rehearsing this on a dev box without wrecking it:
* `--no-packages`: the package step installs qemu/libvirt/dnsmasq/ufw and a pacman box does that with a full system upgrade, `pacman -Syu`, which is not what a rehearsal should do
* `--no-image`: skip building and defining the guest, but still install `armarium-vm-boot.service`, the unit that starts the domain after a host reboot (conflating the two used to skip the boot unit exactly when the image was already built, which is when it matters)

There is deliberately no `docker-compose.yml` block here. An earlier draft carried one, and it was wrong
in three ways at once — an image tag nothing builds, `ARMARIUM_BIND: 0.0.0.0` (which this app now refuses
to start with while a guest is configured, because the guest would be told to post its answers to itself),
and a uid/gid note about a container that does not exist. A second definition of the deployment is a
second thing to get wrong, and the panel's `panel.manage=Armarium` label machinery only ever lists what
compose knows about, so an unpasted block is also a service the panel will never show.

Copy `.env.example` to `.env`, `chmod 600` it, and fill it in: it is parsed literally by the app, by `make`
and by every script in `deploy/` (rule 42 — nothing may `source` it, and systemd's `EnvironmentFile=` reads
the same bytes).

**Set `ARMARIUM_BIND` before the first start, and set it to the right address.** `.env.example` ships
loopback, which is right for a laptop and wrong here: the app is a host process and Traefik runs in a
container, so the upstream in `traefik-dynamic/armarium.yml` is the docker host-gateway address of the
network Traefik is on (see step 0 — this host's is what `survey.sh` reported), and `ARMARIUM_BIND` has
to name an address on that same network. Bind loopback behind a merged route and every request 502s
with *nothing in the app's log*, because the connection never arrives — which reads as a broken route
and is not one, which is why `traefik_routes` compares the route's upstream with `ARMARIUM_BIND` and says so
in those words (a route dialling loopback is Traefik dialling its own container, and an unsubstituted
placeholder is a name that cannot resolve). **And the address you choose has a firewall consequence**: the
edge container can only reach it if step 3's fourth rule admits that destination, so set `ARMARIUM_BIND`
first and then let `deploy/setup.sh` write the rule from it (or run step 3's fourth command by hand). A
route to an address the firewall drops is indistinguishable from a route to an address nothing listens on —
both are a 502 with an empty app log, and only one of them shows up in `journalctl -u armarium`. Until the panel side of step 6 exists, the opposite is true: leave it on loopback, leave
`ARMARIUM_EDGE_KEY` empty, and reach the app over SSH (`ssh -L 8790:127.0.0.1:8790 server`), because that
is the only state in which an unrouted app is also an unreachable one.

**The same variable decides where the guest posts its answers**, because the app hands the guest
`http://<the address it bound>:8791` — the only address with a listener on it (rule 51). So binding the
docker host-gateway address for Traefik also aims the guest at that address, and step 3's `8791` rule has
to be written for it, not for `192.168.122.1`. If the two audiences genuinely need two addresses, name
the guest's in `ARMARIUM_SUBMIT_HOST`; if you bind `0.0.0.0` the app refuses to start with a guest
configured, and that refusal is the whole point — `python -m app.doctor --json` prints the URL under
`submit_address`, and step 3's verification `curl` from inside the guest is what settles it.

The env variables and secrets needed:

| var | where | what it does |
|-----|-------|--------------|
| ARMARIUM_EDGE_KEY | the panel's `.env` **and** `/opt/armarium-repo/.env` | the credential Traefik injects and the app re-checks on every route. Both sides must hold the *same string*, and Armarium is the one that generates it (fragments §1) |
| ARMARIUM_VM_IP, ARMARIUM_PORT | /opt/armarium-repo/.env | address/port for the VM’s ingress/dispatch API (the app’s outbound target) |
| ARMARIUM_SUBMIT_PORT | /opt/armarium-repo/.env | the app’s internal submit listener port. Not a panel secret and never routed: the guest reaches it over `virbr0` and nothing else does |
| ARMARIUM_BIND, ARMARIUM_EDGE_SUBNET, ARMARIUM_OPS_SUBNET | /opt/armarium-repo/.env | the address the app listens on (which also decides where the guest posts its answers — step 4 below) and the guest firewall configuration |
| ARMARIUM_SUBMIT_TOKEN | the app's env and the VM's env (both halves verify it) | credential for the machine API in both directions; baked into the image, so rotating it means a rebuild |
| ARMARIUM_DB, ARMARIUM_STORE, ARMARIUM_ADAPTER_DIR, ARMARIUM_LIBRARY | /opt/armarium-repo/.env | the four state paths the service writes. `setup.sh` creates them, owns them to `armarium`, and generates the unit's `ReadWritePaths=` drop-in from them — so moving one means re-running `setup.sh`, and the doctor's `unit_state_paths` fails if you did not |
| ARMARIUM_LLM_API_KEY | the app's env **and** the guest image | the model key **itself** — Portcullis' `LLM_API_KEY`, mirrored by `setup.sh`. The name reads as if it held the *name* of another variable and it does not: it holds the value. `provider.api_key_env` in the settings is the variable that names which env var the app reads, and its default is `ARMARIUM_LLM_API_KEY` |
| OMNISSIAH_API_KEY | the app's env, if you use it at all | the same value under the fleet router's old name. The app does not read this line unless `provider.api_key_env` is changed to name it, and the guest image never carries it — `build.sh` bakes `ARMARIUM_LLM_API_KEY` only. `setup.sh` will still take the key from that name when reading the panel's env, for older checkouts |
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
- the site adapters, by digest (they are never in the image: a rebuilt box has no site knowledge at all until the app pushes it)
- the router exception (literal addresses, resolved app-side), and the per-run jobs themselves

The manual equivalent is panel -> armarium-sync. `deploy/sync.sh` is the operator's door: it *asks the
guest what it holds* rather than copying a second definition of the contract, and `--dry-run` reports the
difference and pushes nothing. The worker also syncs both on every pass and `Worker.guest_is_ready_for`
checks before a scrape spends a site's politeness bound, so a sync you did not run is a delay and not a
failure.

## Step 6: Traefik et al

Checklist. `[x]` means the artifact exists in this repo; `[ ]` means it is a change to the **panel** repo
or to this server that nobody has made yet. Do the VM definition and start (steps 1-3) before the rest:
the panel's doctor reads the route file's upstream and compares it with the domain, and `make update`
gates on it and rolls back automatically.

**Nothing here may be merged until `ARMARIUM_EDGE_KEY` is the same string on both sides.** Until the
route *and* the middleware *and* the Authelia pair exist, the app binds loopback (it refuses any other
bind with no edge key) and that is the intended first state, not a broken install.

- [x] Scraper VM defined and started (steps 1-2), and `deploy/guest/armarium-vm-boot.service` boots it after libvirt — `deploy/setup.sh` installs and enables it
- [x] `compose/traefik/dynamic/armarium.yml` — the file to merge is `deploy/portcullis/traefik-dynamic/armarium.yml`; substitute `REPLACE_ME_HOST` / `REPLACE_ME_PORT`. **Do not retype it from memory or from an older copy of this document:** the upstream is the docker *host-gateway* address the app binds (a host process, not a container name), and `entryPoints` is capital-P. One route only — the submit port is never routed, ever.
- [x] The `armarium-edge` middleware — `deploy/portcullis/traefik-dynamic/armarium-edge-middleware.yml` is the block to paste into the panel's `middlewares.yml` at the indentation it shows (a sibling of `auth-chain` and `servitor-edge`), injecting `X-Armarium-Edge-Key: __ARMARIUM_EDGE_KEY__`
- [x] Authelia pair — `deploy/portcullis/authelia-rule.yml`: `two_factor` for `subject: ['group:admins']` and its `deny`, inserted as a pair **above** the `'*.pietrasik.top'` rule
- [ ] `compose/traefik/dynamic/armarium.yml` added + `compose/traefik/dynamic/middlewares.yml` edited + the Authelia pair added, **in the panel checkout**, then `make update` in the panel (it snapshots `/opt/panel` and rolls back on a red doctor)
- [ ] panel `setup/01-secrets.sh` — `deploy/portcullis/fragments.md` §1. It **fills** `__ARMARIUM_EDGE_KEY__` with the value Armarium generated; it does not generate one (two generators guarantee a disagreement). On an installed server this line never runs (`01-secrets.sh` refuses to touch an existing `.env`), so add the `ARMARIUM_EDGE_KEY=` line to `/opt/panel/.env` by hand
- [ ] panel `setup/common.sh` — add `__ARMARIUM_EDGE_KEY__` to `stack_sync_configs`' sed list **with the guard and the empty-value `die` fragments §2 writes out** (`common.sh` is `set -euo pipefail`: a bare `$ARMARIUM_EDGE_KEY` dies half-way through the sync, and an unset one sedds to an empty header that passes the leftover-placeholder grep), and add `check_armarium_edge_key()` (fragments §3), which is called from both places that can act on it — that sync, and the doctor section below
- [ ] panel `setup/07-doctor.sh` — the `armarium` section (fragments §4); no route here = `skip`, routed-but-not-installed = `warn`, and **never `bad` for anything Armarium's own doctor reports**: `make update` rolls the whole fleet back on a red doctor, and the app's doctor FAILs for ordinary states like a guest that is switched off or a forwarded rule nobody has added yet (rule 60). `bad` is for the panel's own two facts: the edge key and the installed `panel-do` registry.
- [ ] `panel-do`: the five actions in `deploy/portcullis/panel-do/armarium_actions.go`, appended to the `registry` map of `panel-do/main.go` with `armariumRepoPath = "/opt/armarium-repo"` and `armariumVMName = "armarium-guest"`, `checkManagedScript()` before every exec, timeout 600 s (panel-api clamps to `timeout + 10` capped at 660). The file compiles — `go build` + `go vet` clean against `panel-do/main.go`, re-proved 2026-12-09 with go 1.27.4 (fragments §5 has the recipe); it has never been *run*. Add the arity smoke lines to `setup/04-panel-do.sh` beside the servitor ones, then `make panel-do`.
- [ ] `setup/08-update.sh` — the Armarium tail, non-gating like the servitor one and gated `${ARMARIUM_UPDATE:-1}`, which is the default `SERVITOR_UPDATE` actually has (`if [[ "${SERVITOR_UPDATE:-1}" == "1" ]]`, not `0`). That is right as long as the tail is only `deploy/update.sh` — a venv restage and a restart, ~2 min, and it refuses while a run is in flight. If the tail ever grows the guest rebuild, flip the default to `0`: a 40-minute rebuild started by an unattended tick is a different decision, and the servitor tail's own "VM is shut off → skip" guard is the pattern to copy if so. Same `managed_script_check` treatment the servitor scripts get.
- [ ] `tools/panel-hosts.sh` — nothing to do: it reads the Host() names out of the routes on `make update`
- [x] `sudo ufw route allow from <ARMARIUM_VM_IP>/32 comment 'armarium VM egress'` is documented in step 3, and `deploy/setup.sh` prints it rather than running it (on a host with `DEFAULT_FORWARD_POLICY="DROP"` the policy can outrank the rule, and switching the policy is an operator's call). `app.doctor` answers whether the guest can get out at all as **`vm_egress_rule`**.
- [ ] `sudo ufw allow in from <edge subnet> to <ARMARIUM_BIND> port <ARMARIUM_PORT> proto tcp comment 'armarium UI from the edge network'` — step 3's fourth rule, and the one this install had no way to ask for until now. `deploy/setup.sh` writes it when `ARMARIUM_BIND` names a non-loopback address (it derives the range from `docker network inspect edge`, falling back to `ARMARIUM_EDGE_SUBNET`), and `app.doctor` answers as **`ui_edge_rule`**. Without it the merged route 502s with an empty app log, which is the identical symptom a loopback bind produces: prove the path from inside an edge container, and check the firewall before you re-read the route file.

### Where the merge goes: the panel checkout, never `/opt/panel`

`stack_sync_configs` (`setup/common.sh`) copies `compose/` into `/opt/panel` with `tar` and then **deletes
every file under the deployed `traefik/` that the repo tree does not contain** ("Removing stale managed
config") — `gpu-configs/` is pruned the same way. Editing the live `/opt/panel/traefik/dynamic/` is
therefore a route that works until the next `make update`, which removes it and 404s the site with
nothing in any log naming the reason. Same reason the middleware and the Authelia pair go in the repo:
`middlewares.yml` and `authelia/configuration.yml` are overwritten wholesale from `compose/`.

The second trap is the token spelling, and it is the panel's own gate rather than ours.
`setup/07-doctor.sh` asserts that the set of `__X__` tokens under `compose/traefik/` equals the set the
sync's sed lines own, **and** that every file carrying one is a file that sed rewrites — which is exactly
`traefik/traefik.yml`, `traefik/dynamic/middlewares.yml` and `searxng/settings.yml`. A route file is not
one of those three, so a `__ARMARIUM_HOST__` left in it turns the panel's doctor red and rolls back a
stack update that had nothing else wrong with it — Armarium taking the panel down over a substitution
nobody made. That is why `armarium.yml` carries `REPLACE_ME_HOST` / `REPLACE_ME_PORT` instead: the panel
only ever greps `__[A-Z_]+__`. `make check` (`test/check_contract.py`) holds the line so this repo cannot
ship a stray token back into that trap, and `app.doctor`'s `traefik_routes` fails on a `REPLACE_ME` or a
`__` upstream so the substitution cannot silently survive into Traefik.

The one token Armarium does add to the panel's tree is `__ARMARIUM_EDGE_KEY__`, and it is legal precisely
because it sits in `middlewares.yml`, which the sed rewrites and which the doctor knows is a target.

No Traefik route for the scraper VM: it talks to the app over `virbr0`, and the only door it may ever
reach is the unrouted submit listener.

## Step 7: Updating Armarium

There is no container tag to update. `sudo make update` (in `/opt/armarium-repo`, needs sudo because the
unit is root-managed) does this, in this order: refuse to start while an agent run is in flight (a chapter
the guest is billing for is not something to interrupt), `git checkout --detach <ref>` in the host
checkout, restage the venv with `pip install -c constraints.txt -e .`, `systemctl restart armarium`, poll
`/healthz`, and then — separately, because `/healthz` answers from the listener and would happily answer
with a dead queue inside — wait for a *fresh* `worker_age_s` before calling the update done, and run
`deploy/doctor.sh` if the heartbeat is missing or stale.

`REF=<ref>` names what to check out; `DRY=1` prints it all. **Without `REF` there is no git operation at
all, and the script never fetches** — the deploy is a checkout that an operator moves on purpose (the same
rule Portcullis's own update follows), so an update with no `REF` restages the code that is already there.
That is why it prints `checkout: <sha> (<branch>) from <remote>` and says outright when it did not move:
"doing: systemctl restart" followed by a fresh heartbeat is exactly how an update that installed nothing
would otherwise be reported as finished. To move the code, pull or fetch first and pass `REF`. It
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

The doctor talks to everything the offline gates cannot reach: the firewall, the Traefik routes, the guest VM. `make check`, `make test`, `make integration` and `make lint` never start the unit, never read the firewall, never ask the guest anything. Run the doctor from this host with the same env file the install used:

```
sudo ARMARIUM_ENV_FILE=/etc/armarium/armarium.env deploy/doctor.sh
```

Without `ARMARIUM_ENV_FILE` the script opens `$REPO/.env`, which on this machine is either a different deployment or nothing at all. Before step 6, the panel merge, you will see the following, which are the expected state and not failures:

| check | answer | why it says that |
|---|---|---|
| `edge_key` | `SKIP` | the panel's env file does not have an Armarium key yet (or does not exist) |
| `traefik_routes` | `SKIP` | the route file is not merged yet |
| `submit_address` | `WARN` | the app binds loopback until step 6 |
| `ufw_submit_port` | `FAIL` | same, and no firewall rule fixes it, because 127.0.0.1 in the guest is the guest's own door (AGENTS rule 51), which is why `deploy/setup.sh` refuses to write that rule and tells you so |
| `ui_edge_rule` | `SKIP` | the app binds loopback, so a rule admitting the edge segment would admit traffic that cannot exist; it becomes a real question at step 6 (step 3's fourth rule) |
| `allowlist_configured` | `WARN` | you have not added a domain yet (step 9) |
| `model_router` | `FAIL` | you have not copied the model key out of the panel's env yet (step 4b) |
| `disk_space` | `OK` on this host, `WARN` on a dev box | free space on the object store's filesystem against `ARMARIUM_MIN_FREE_GB` (20 GB). The store only grows (rule 4) and nothing truncates a chapter to fit (rule 12), so a full disk is a failed job whose model tokens were already spent; `--local` downgrades it because `fail` is reserved for a box that claims to be the server (rule 40). Nothing in this system reclaims space except an explicit purge (rule 47) |

`guest_image_address` requires `ARMARIUM_REPO` to name the checkout that built the image, because that is where `deploy/guest/images/manifest.json` is. `deploy/doctor.sh` exports it for you from its own tree. "no image manifest" means the address baked into the guest's disk has never been compared with `ARMARIUM_VM_IP` - the one check that catches a guest that owns no address the app dials while `guest_domain` says it is running.

`deploy/update.sh` runs the doctor last. So if the box is not routed yet, the update itself happens (restage, restart, new worker heartbeat) and then the script exits 2 citing the doctor's red lines. That exit code is the doctor working, not a failed update. The way to read it is `deploy/doctor.sh` on its own. Don't add a bypass flag to a gate whose whole job is to stop a box that looks green and serves nothing.

The doctor checks (these are the `name` strings in `python -m app.doctor --json`; the app's half runs
first, then `app/doctor_host.py`'s host half):

| check | what it asks | what to do if it’s not OK |
|-------|--------------|---------------------------|
| app_healthz | App responds to healthz | check the unit’s logs (`journalctl -u armarium`), check it’s up and has all the env vars |
| database_present | the database file exists | WARN on a fresh install, and it stays WARN until `systemctl start armarium` — the doctor will not create it, because a queue created by root is a queue the service cannot write |
| db_writable | SQLite DB is writable, through a real write transaction | fix permissions on the file and the directory containing it (step 4), or re-run `deploy/setup.sh` |
| blob_store | the object store is writable and resolves to the `/models` filesystem, not the root one | move `ARMARIUM_STORE`, fix the path in `.env`, restart. A store that does not exist yet is a WARN, not a pass — the service makes it |
| model_router | the router answers `/models` and serves **every** model every role will call, naming the role that asked for one it does not serve | fix `provider` / `provider.roles` in Settings. The app refuses to translate on any other endpoint, so the queue waits with this reason visible |
| edge_key | `ARMARIUM_EDGE_KEY` is set, and agrees with the panel's `.env` where this box can read it | both files must carry the same string; Armarium generated it, so copy Armarium's value into the panel (fragments §1) |
| submit_token | `ARMARIUM_SUBMIT_TOKEN` is set whenever `ARMARIUM_VM_IP` is | with the token empty the submit listener answers 403 to everything and the guest exits at startup, while the app starts, serves the UI and looks merely idle |
| submit_address | the address the guest is told to post answers back to, and whether it could ever be reached | it is derived from `ARMARIUM_BIND` (or `ARMARIUM_SUBMIT_HOST`), because that is the only address with a listener: loopback means the guest is pointed at its own door, a wildcard is refused at startup. Name the address the guest can reach and make step 3's rule match it |
| traefik_routes | the panel's Traefik file routes the app on the UI port only, no router anywhere claims the internal submit port or namespace, the placeholder was substituted, **and the upstream is an address `ARMARIUM_BIND` actually listens on** | fix the routes; never route `:8791`. `skip` when the panel is not on this box |
| allowlist_configured | the site allowlist is not empty | an empty list denies in **both** boxes, and it is *in sync* with a guest that will refuse every host — which is why this one says it out loud |
| allowlist_sync | the digest the guest's proxy file actually holds equals the digest of the DB rows | panel -> armarium-sync (`deploy/sync.sh`). The guest reports the list it read back off its own proxy config, not the list it was told |
| adapters, adapter_registry | every adapter the table calls active exists in the materialised directory, passes the load-time safety check, and is present in the guest by digest | `deploy/sync.sh`; a quarantined or missing one is named |
| vm | the guest answers `/guest/healthz` | `virsh -c qemu:///system start armarium-guest`, then step 3's firewall rules |
| vm_firewall | the guest's nftables are active and its defaults are the ones the design requires (`proxy_only`, `deny_private`, the app exception, exactly one router exception) | make update, panel -> armarium-vm-restart; see step 3 |
| vm_firewall_egress | the guest's own egress rules: private ranges and a direct 80/443 are refused, and the router and app exceptions are the ones the app pushed | step 3's guest half; `armarium-nftables.sh` is the only thing that installs it, and rule 53 is why a push and an installed ruleset are two facts |
| vm_agent_router | the **guest** can reach the configured model router | the exception is pushed by the app and installed on the guest by `armarium-nft.path`; the reason names which half. `model_router` green with this red is a guest with no route to the model — every future translate job is doomed while the app looks fine |
| vm_agent_model_key | the **guest's own copy of the model key** is accepted by the router (it asks: `GET /models`, no completion, no site contacted) | rule 43: the key lives in the app's env *and* baked into the image, so a panel rotation leaves a guest that cannot translate anything until it is rebuilt. `model_router` asks with the new key and stays green, `vm_agent_router` reads the firewall and stays green, `agents.key` says only "a string is present" — and every chapter comes back a 401. Red here means copy the value into `.env` and `make guest`; `make update` cannot deliver it |
| worker_loop | did the queue loop report a heartbeat in the last two minutes | `journalctl -u armarium` — a unit can be up, answering `/healthz` and translating nothing (see step 4) |
| vm_agent_version | the agent running in the guest is the version this checkout dispatches jobs to | rule 26 again, from the other side: `make guest` writes a new disk and libvirt keeps booting the old one, and `local-loop.sh` and `deploy/sync.sh` *printed* this pair for weeks without ever comparing it. The number is the handle on which `pi` invocation, which tool allowlist, which briefs and which rendered `models.json` answered the chapter — so a disk behind the code means the fix you just wrote is not the one running. Fix: `make guest`, then undefine/define/start |
| systemd_unit | `armarium.service` is installed, enabled and active | `deploy/setup.sh` installs it; `systemctl status armarium` for why not |
| guest_domain | the libvirt domain exists and is running; a `shut off` domain warns, a missing one fails | `virsh -c qemu:///system list --all`, `virsh start armarium-guest`; a rebuilt image with a stale registered definition is AGENTS rule 26 |
| guest_image_address | the address baked into the image at build time is the address `.env` tells the app to dial | the guest's address is rendered into its network config by `build.sh`, so fix `.env` or rebuild — a mismatch is a running domain that answers nothing. It reads the manifest from the checkout `ARMARIUM_REPO_ENV` names (default `/opt/armarium-repo`), so it SKIPs if your checkout is elsewhere and you did not say so |
| guest_network | the libvirt network is active and autostarted, and its address agrees with `ARMARIUM_VM_IP`'s network (this is the check that compares the two, not `guest_domain`) | `virsh net-start default && virsh net-autostart default` |
| ufw_guest_dns | DNS from the guest reaches the host on `virbr0` (a `route allow` rule matches nothing here) | the exact `ufw allow in on virbr0 … port 53` line is in step 3 — prove it with `getent ahostsv4 github.com` inside the guest, never with a name from `/etc/hosts` |
| ufw_submit_port | the app's submit port is reachable from the guest's network, on the bridge interface, **at the address the app binds** | the `ufw allow … on virbr0` line in step 3; with `INPUT DROP` a ping is answered and a TCP connect is not, which looks like a dead app. A rule scoped to the bridge gateway does not cover an app bound elsewhere |
| ui_edge_rule | can Traefik's container reach the UI port at all: a rule for this port from the **live** `edge` segment (asked of docker, falling back to `ARMARIUM_EDGE_SUBNET`), at the address the app binds | step 3's fourth rule. `SKIP` while the app binds loopback, which is the unrouted state and not a fault. Three answers because they have three fixes: no rule (add it), a rule naming a range that is not the edge's (the network moved — derive, delete the stale rule, re-add), a rule open to `Anywhere` (**narrow it**: the edge credential is the only thing between the WAN and this app). Prove the fix from inside an edge container, never from the host |
| vm_egress_rule | the guest can get **out**: either `ufw default allow routed` or a forwarded (`ALLOW FWD`) rule scoped to this guest's `/32` | step 3's third rule. Where `DEFAULT_FORWARD_POLICY="DROP"` the policy sits at the same nft priority as the rule and can outrank it by load order, and then the fix is the policy. Without either, every scrape dies as a timeout minutes after the guest said it was healthy |
| unit_state_paths | the installed unit can actually **write** the four state paths `.env` names: `ProtectSystem=strict` only lets through what `ReadWritePaths=` lists, and that list is a drop-in `deploy/setup.sh` generates from `.env` at install time | edit `.env`, then re-run `deploy/setup.sh` (never the drop-in). Move the store without it and the service starts, binds both ports, answers `/healthz`, shows a green Operations page and cannot write one row — `state_ownership` stays green because the directory is owned correctly, which is why this is a separate check |
| vm_boot_unit | `armarium-vm-boot.service` is enabled, so the guest comes back after a host reboot | `systemctl is-enabled armarium-vm-boot` (and `systemctl list-unit-files armarium-vm-boot.service` to see it installed). libvirt's own `autostart` fires before `virbr0` exists, which is the whole reason the unit exists; without it the domain sits `shut off` after every reboot, the queue looks busy and nothing answers it |
| state_ownership | the DB **file**, the store, the adapter and library directories exist and are owned and writable by the service user, and nothing state-bearing is world-writable | chown to `armarium` (step 4), or re-run `deploy/setup.sh` |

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
| add a novel | add its host to the site allowlist in Operations **first** (an empty allowlist denies in both boxes, and adding a novel does not extend it — rule 44), then paste the URL into the UI. The UI says so on the response when the host is missing, and the response names the step |
| retry a failed chapter | button on chapter page |
| rename a name everywhere | “Rename…” on the cast card (`POST /api/novels/{id}/library/rename`): re-renders the final chapters into new stored objects, re-queues the rest, and reports the spellings it rewrote and the annotations that could not follow |
| rotate keys | edit both .env files, make update, then armarium-sync |
| rebuild the guest image (any change under `app/guest/`, `adapters/`, `agent-config/` or `deploy/guest/`) | `sudo -E unshare -m deploy/guest/build.sh` (step 1), then the undefine/define/start of AGENTS rule 26, then `make sync`. `make update` does **not** rebuild the guest and does not restart it either — it touches the checkout, the venv and `armarium.service`, nothing else; the only thing that says the running box is behind the code is the doctor's `vm_agent_version`, and the fix for that is a rebuild. Then prove the box: `ARMARIUM_PI_RUN=1 deploy/guest/local-loop.sh` closes the loop through it *and* runs one translator turn inside it (rule 61 — without that variable the loop proves the scrape path only, and its verdict now says which), then `ARMARIUM_LIVE=1 make test-live` for a chapter to `final` |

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
`python -m app.library.reconcile`), the guest's `/var/lib/armarium` (tmpfs: the allowlist, the router
exception, the adapters and the pacing all get re-pushed, and pacing re-learns in one chapter), the guest
image (rebuildable from `pins.json` + `build.sh`, which is why `build.sh` prunes old images instead of
hoarding them — each one is a plaintext copy of the machine token and the model key), and the venv
(`constraints.txt` pins it).

One exception to that list, learned the hard way: **`/etc/hosts` inside the guest** is a file `build.sh`
renders (the fleet pins, so the router's hostname resolves there) and nothing re-pushes it. `make sync`
fixes the allowlist and the adapters; it cannot fix a guest built against a different fleet from the one
it now runs on, and a guest whose DNS is wrong for everything except the one name its `/etc/hosts`
happens to pin is the most confusing failure this system can produce.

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

Still genuinely unimplemented, and not scriptable from a laptop: the Portcullis merges (the `armarium-edge` middleware that injects the edge credential, the Authelia rule, `check_armarium_edge_key()`, the doctor section in the panel's own doctor) and the server-profile guest image (8 GB / 4 vCPU — every image built so far records the laptop profile in its manifest). Until the edge middleware and the Authelia rule exist, nothing may be routed: with `ARMARIUM_EDGE_KEY` unset the app binds loopback by design, and that is the state to deploy into first. The fifth item on that old list — the `panel-do` actions — is written now: `deploy/portcullis/panel-do/armarium_actions.go`, compiled and `go vet`-clean against the real `panel-do/main.go` (fragments §5 has the twenty-second recipe). It is merged-or-not like the rest of the panel side, and it has never been *run*, because no `armarium.service` existed on a box for it to act on.

Two things this document used to call unimplemented and are not: the boot unit's enable step (`setup.sh`
installs `armarium-vm-boot.service`, enables it, and restarts it if libvirt is already up; step 2's
`systemctl is-enabled` is how to check a box you did not set up yourself — and the doctor now answers it as
`vm_boot_unit`, which this table promised for a month before any code did) and the *real browser* tier in
`app/fetch.py`. That one is still open and is written here as open on purpose: the adapter contract can
ask for a browser (politeness tier `browser`) and `HttpFetcher` implements the protocol, but no
implementation ships, `pins.json` installs no browser, and a scraper that reaches a site the plain fetcher
cannot read fails with `NoBrowser` and the reason 'this box has no browser' — which is the correct answer,
not a bug. What `specs.md` actually asks for is one optional sentence — *"Maybe even loading it in a real
browser (with adblock) if required"* — so this is an unpriced option in the owner's brief, not a promise
the design owes; an earlier copy of this document put it in quotation marks that `specs.md` does not
contain, which is how an option turns into a requirement in the next reader's head. It needs a second uid
(the browser holds the egress; the agent that
writes code must not drive it), its own entry in `ARMARIUM_EGRESS_PORTS`, an adblocker whose updates need
egress at boot, and a memory ceiling of its own. Nobody has priced any of that.
