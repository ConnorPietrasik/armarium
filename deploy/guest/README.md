# The scraper VM (`deploy/guest/`)

The guest is a small Arch box whose jobs are: fetch novel pages, politely, through a proxy
that refuses the hosts on its own list and journals every request; post the result back over one
unrouted port; and **run the translation agents** — headless `pi` runs, one per role per chapter, in
here rather than in the app container, because the text they read is hostile scraped input and
a tool-using agent eating it belongs in the box that already eats hostile web pages. It has no
database and no panel. It reaches exactly one model endpoint, because the app
pushed that exception and nothing else.

```
app container ── POST /dispatch/{probe,scrape} ──▶ guest agent :ARMARIUM_GUEST_PORT
      │                                                   ├─ adapter → HttpFetcher → 127.0.0.1 proxy → site
      │                                                   │            └─ needs_browser → chromium (CDP over Xvfb) → same proxy
      │                                                   ├─ POST /guest/router → the agent's one egress exception
      │                                                   └─ pi (read/grep/find/ls/write, never bash) ──▶ model router
      └──── POST /machine/{scrape,translate} ◀────────────┘
            (ARMARIUM_SUBMIT_PORT, never routed by Traefik)
```

## What is here

| File | What it is |
| --- | --- |
| `build.sh` | Builds the image: pinned Arch bootstrap → `pacman -Syu` package set → the app's guest half → proxy, firewall, units → qcow2 + kernel + initrd + `manifest.json` → `domain.xml`. Run as root, from the repo, on the host that will run the VM. |
| `register.sh` | Points libvirt at the image `build.sh` just wrote: a domain that does not exist, or is shut off, is defined and started onto it; one that is up is destroyed onto it only on the operator's word — `--replace` (`sudo make guest REPLACE=1`, which attempts the move whatever state the domain reports), or a yes at a terminal's prompt — else the destroy/undefine/define/start recipe is printed and nothing is touched. |
| `pins.json` | The base tarball (URL + sha256), the package set, the pinned `pi` version, and disk/RAM/vCPU (16 GB / 8 vCPU / 32 G; `build.sh --dev` sizes to this host instead). `images/manifest.json` records which profile was built and what was actually installed after the full upgrade (`pi --version` included; the build refuses to ship if it does not match the pin). |
| `parse_env.py` | Literal `.env` reader for the shell scripts. Nothing here sources `.env`: `build.sh` runs as root and a sourced env file executes whatever is in it. |
| `guest/armarium-proxy.py` | The only way out of the guest. One piece of policy — `blocklist.json`, the hosts this box refuses before a byte leaves — and everything else about what may be reached is the firewall's business. Loopback-bound by construction, and every request is one journald line, refusals included. |
| `blocklist.py`, `guest/blocklist.json` | The refused hosts, and the tool that grows the list from the proxy's own journal (`make blocklist` reads the running box's; `--apply` merges the proposals in). The list lands in the image on the next `build.sh`. |
| `guest/armarium-nftables.sh` | Egress policy: drop by default, drop the guest's own addresses (RFC1918, loopback, link-local, 0/8) before the proxy's egress accept, allow only the proxy's uid on `ARMARIUM_EGRESS_PORTS` (production `80 443`, numbers only or the install refuses), DNS to the gateway, and the app's submit port; `ARMARIUM_EGRESS_PRIVATE` is the one exception; ingress: only the dispatch port from the edge/ops segments plus ssh from ops; everything else dropped and counted. It records what it installed to `/run/armarium/firewall-state.json` (python-written, group-readable) so `/guest/healthz` can tell the doctor what the kernel is actually doing. |
| `guest/armarium-agent-smoke.sh` | "Does the agent runtime work in *this* box?" Not a daemon: renders `models.json`, writes a two-line invented chapter with two library entries, runs one translator turn as the unprivileged agent user, fails if `pi` is missing, if the agent reached the router but used none of its tools (it's supposed to *look names up*, not guess from the index line), or if it wrote no `draft.md`. Run by `local-loop.sh` when `ARMARIUM_PI_MODEL` is set, or by hand. |
| `guest/systemd/armarium-nft.path` | The handoff that keeps the agent unprivileged: app pushes `/var/lib/armarium/router-exception.json`, agent leaves a `router-exception.<digest>.req` request file, `PathExistsGlob=` fires `armarium-nft-reload.service` (root-run); the process reading hostile text never gets the ability to open its own firewall. Triggered by `PathExistsGlob=`, not `PathChanged=`, because the agent publishes by `os.replace`. |
| `../agent-config/` | Shipped to `/opt/armarium/agent-config`, read-only: the six role briefs and `roles.json` — each role's tool list. `test/check_contract.py` fails if a role names a tool no role may run, or has no brief. |
| `guest/systemd/*.service` | `armarium-nft`, `armarium-proxy`, `armarium-agent`, `armarium-bootreport`, plus `armarium-nft.path`. Unprivileged users, `ProtectSystem=strict`, no capabilities, and one named write path for the agent (`ReadWritePaths=/var/lib/armarium`, which is tmpfs in `fstab`). `armarium-agent.service` has `MemoryMax=3G`/`MemorySwapMax=0`: the cap that decides how many agent runs fit is a unit property, so changing concurrency is a config change, and a runaway node process dies in its own cgroup and hands the worker a failed job. |
| `guest/armarium-bootreport.sh` | One shot at boot, printed to the serial console: kernel, addresses, routes, failed units, the guest's own egress table, and a health probe of the agent. A firewalled-shut VM is hard to debug from outside; this is the window. |
| `local-loop.sh` | The end-to-end check against a booted VM: fixture site on the lab segment, app, worker, one novel added through the guarded API, and a report of what the guest fetched and what the app stored. Needs no root, and does not touch the real database. |
| `guest/10-armarium.network.in`, `guest/51-armarium-resolved.conf.d.in` | Static address + resolver (no DHCP on an isolated bridge; a VM that "usually" has an address wastes every dispatch). |
| `domain.xml.in` | The libvirt domain: kernel/initrd named from outside the image (no bootloader in the guest), one NIC, disk + boot files owned by libvirt's group. |
| `guest_key[.pub]` | Local dev keypair for root ssh into the dev guest. Gitignored, generated with `ssh-keygen -t ed25519 -N '' -f deploy/guest/guest_key`. Without it the image has no way in but the agent's port. |

## What runs in the guest, and what it may touch

* `app/guest/agent.py` (+ `app/scrape_contract.py`, `adapters/`, `app/text/`, `app/completion.py`,
  `app/fetch.py`, `app/pacing.py`). `build.sh` strips `app/api`, `app/db.py`, `app/store.py`,
  `app/llm.py`, `app/worker.py` and `app/pipeline` out of the shipped copy: a guest that could reach
  the model router or the chapter database is a guest with more ways to be wrong.
* Node and `pi`, so a translation agent can run here. `/etc/armarium/guest.env` (0640,
  root:armarium) holds the machine token *and* the model key: egress is confined to the router
  and the app's submit listener, plus whatever the web reaches through the proxy, and that is
  what the units and the firewall exist to keep true.
* Five units. The agent holds the token; the proxy holds the refusal list and nothing else; the nft
  handoff is the only thing in the box that can change the firewall.
* Two accounts: `armarium` (agent, and the uid the router exception is bound to) and
  `armarium-proxy` (proxy).

## Build it

```sh
sudo make guest          # build, then define and start: ~10 min on a warm cache, npm adds ~170 MB
```

That is `deploy/guest/build.sh` and then `deploy/guest/register.sh`, the half that looks at the
domain before touching it: one that does not exist, or is shut off, is defined and started onto the
image just built unasked. One that is up (running, paused, blocked, and so on) is destroyed onto
the new image only on the operator's word — `--replace` (`sudo make guest REPLACE=1`), or a yes at
the prompt on a terminal; otherwise the destroy/undefine/define/start recipe is printed and
nothing is touched.

The build refuses to overwrite an image while a domain is running from it — unless
`--replace` (`sudo make guest REPLACE=1`), which destroys the guest only once the
replacement image is proven, just before swapping it in — refuses to convert a
filesystem that is still mounted or still opened, and prints which process held it when
it does. `images/` and `domain.xml` are generated and gitignored.

## Checks to run against a booted guest

`./local-loop.sh` does these and the whole loop, and prints what each step saw. The manual
form, for when it fails and you need to see one thing at a time:

```sh
ssh -i deploy/guest/guest_key root@192.168.122.91 'nft list table inet armarium'
# inside the guest: as the agent's user, a site that is not listed must not be reachable
ssh -i deploy/guest/guest_key root@192.168.122.91 \
  'runuser -u armarium -- curl -m 8 -sS https://archive.archlinux.org/ || echo "dropped as expected"'
ssh -i deploy/guest/guest_key root@192.168.122.91 \
  'runuser -u armarium -- curl -m 8 -x http://127.0.0.1:8888 -sS https://example.com/ | head -3'
nft list ruleset | grep -c armarium-egress-drop     # the counter, from the host's side
```

The first must show a table with `policy drop` in both hooks; the second must fail; the
third must succeed — the guest reaches the web, and `private_drop` is what stops it reaching
your network instead.

Then the two facts that were hardest to see, because every layer reported a benign number
while they were false:

```sh
nft list chain inet armarium output | grep -E 'skuid|private_drop'
# { 80, 443 } in production; ARMARIUM_EGRESS_PORTS only changes when something must
```
