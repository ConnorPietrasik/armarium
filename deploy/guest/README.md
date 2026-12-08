# The scraper VM (`deploy/guest/`)

The guest is a small Arch box whose jobs are: fetch novel pages, politely, through a proxy
that refuses everything not on a list the app owns; post the result back over one unrouted
port; and **run the translation agents** — headless `pi` runs, one per role per chapter, in
here rather than in the app container, because the text they read is hostile scraped input and
a tool-using agent eating it belongs in the box that already eats hostile web pages. It has no
database, no panel and no browser. It reaches exactly one model endpoint, because the app
pushed that exception and nothing else.

```
app container ── POST /dispatch/{probe,scrape} ──▶ guest agent :ARMARIUM_GUEST_PORT
      │                                                   ├─ adapter → HttpFetcher → 127.0.0.1 proxy → site
      │                                                   ├─ POST /guest/router → the agent's one egress exception
      │                                                   └─ pi (read/grep/find/ls/write, never bash) ──▶ model router
      └──── POST /machine/{scrape,events} ◀───────────────┘
            (ARMARIUM_SUBMIT_PORT, never routed by Traefik)
```

## What is here

| File | What it is |
| --- | --- |
| `build.sh` | Builds the image: pinned Arch bootstrap → `pacman -Syu` package set → the app's guest half → proxy, firewall, units → qcow2 + kernel + initrd + `manifest.json` → `domain.xml`. Run as root, from the repo, on the host that will run the VM. |
| `pins.json` | The base tarball (URL + sha256), the package set, the pinned `pi` version, and disk/RAM/vCPU. These are the **server** numbers (8 GB / 4 vCPU / 12 G); a laptop passes `ARMARIUM_GUEST_RAM_MB` &c. and `manifest.json` records which profile was built, so "what did I actually test" is written down. The pin is the *starting point*; `images/manifest.json` records what was actually installed after the full upgrade — including `pi --version` from inside the image, which the build refuses to ship if it does not match the pin. |
| `parse_env.py` | Literal `.env` reader for the shell scripts. Nothing here sources `.env`: `build.sh` runs as root and a sourced env file executes whatever is in it. |
| `guest/armarium-proxy.py` | The only way out of the guest. Allowlist from the JSON file the agent writes; refuses **before resolving**, so a domain that is not listed cannot even be looked up. Loopback-bound by construction. |
| `guest/armarium-nftables.sh` | Egress policy: drop by default, and it records what it installed to `/run/armarium/firewall-state.json` (written by python, group-readable by the agent) so `/guest/healthz` can tell the doctor what the kernel is actually doing. The agent's user cannot read the ruleset — that is a feature — so the root-run script writes the answer down once per boot, allow only the proxy's uid on `ARMARIUM_EGRESS_PORTS` (production `80 443`, numbers only or the install refuses), DNS to the gateway, and the app's submit port. Ingress: only the dispatch port from the edge/ops segments, plus ssh from the ops segment — a box nobody can get into when it misbehaves is not an operational system. Everything else is dropped and counted. |
| `guest/armarium-agent-smoke.sh` | "Does the agent runtime work in *this* box?" Not a daemon: it renders `models.json`, writes a two-line invented chapter with two library entries, runs one translator turn as the unprivileged agent user, and fails if `pi` is missing, if the agent reached the router but used none of its tools (it is supposed to *look names up*, not guess from the index line), or if it wrote no `draft.md`. On failure it keeps the work directory and dumps the last `turn_end`/`agent_end` events, because "37 events, no tools" is not a diagnosis — the events said `stopReason: error`, `errorMessage: Request timed out`, `input: 0`, which is a network answer. Its own event stream is written outside the work directory: an agent with `read` and `find` that finds its own JSONL will read it. Run by `local-loop.sh` when `ARMARIUM_PI_MODEL` is set, or by hand. |
| `guest/systemd/armarium-nft.path` | The handoff that keeps the agent unprivileged: the app pushes `/var/lib/armarium/router-exception.json`, the agent leaves a `router-exception.<digest>.req` request file, `PathExistsGlob=` fires `armarium-nft-reload.service` (root-run), and the process reading hostile text never gets the ability to open its own firewall. Not `PathChanged=`: that watches an *inode*, and the agent publishes by `os.replace`, so the watcher is left following a dead inode and every later push is invisible. Not the boot unit either: it is `RemainAfterExit=yes`, and a trigger against an active oneshot does nothing. |
| `../agent-config/` | Shipped to `/opt/armarium/agent-config`, read-only: the four role briefs, and `roles.json` — each role's tool allowlist and what it may write. `test/check_contract.py` fails if a role names `bash`, names a tool pi does not declare, or has no brief. |
| `guest/systemd/*.service` | `armarium-nft`, `armarium-proxy`, `armarium-agent`, `armarium-bootreport`, plus `armarium-nft.path`. Unprivileged users, `ProtectSystem=strict`, no capabilities, and one named write path for the agent (`ReadWritePaths=/var/lib/armarium`, which is tmpfs in `fstab`). `armarium-agent.service` carries `MemoryMax=3G`/`MemorySwapMax=0`: the cap that decides how many agent runs fit is a unit property, so changing concurrency is a config change, and a runaway node process dies in its own cgroup and hands the worker a failed job instead of finding the guest's OOM killer. |
| `guest/armarium-bootreport.sh` | One shot at boot, printed to the serial console: kernel, addresses, routes, failed units, the guest's own egress table, the allowlist state, a health probe of the agent, and whether the agent can write and the proxy can read the allowlist file. A VM that is firewalled shut from everything except its dispatch port is hard to debug from outside; this is the window. |
| `local-loop.sh` | The end-to-end check against a booted VM: fixture site on the lab segment, app, worker, one novel added through the guarded API, and a report of what the guest fetched and what the app stored. Needs no root, and does not touch the real database. |
| `guest/10-armarium.network.in`, `guest/51-armarium-resolved.conf.d.in` | Static address + resolver (there is no DHCP on an isolated bridge; a VM that "usually" has an address wastes every dispatch). |
| `domain.xml.in` | The libvirt domain: kernel/initrd named from outside the image (no bootloader in the guest), one NIC, disk + boot files owned by libvirt's group. |
| `guest_key[.pub]` | Local dev keypair for root ssh into the dev guest. Gitignored, generated with `ssh-keygen -t ed25519 -N '' -f deploy/guest/guest_key`. Without it the image has no way in but the agent's port. |

## What runs in the guest, and what it may touch

* `app/guest/agent.py` (+ `app/scrape_contract.py`, `adapters/`, `app/text/`, `app/fetch.py`,
  `app/pacing.py`). `build.sh` deliberately strips `app/api`, `app/db.py`, `app/store.py`,
  `app/llm.py`, `app/worker.py` and `app/pipeline` out of the copy that ships: a guest that
  could reach the model router or the chapter database is a guest with more ways to be wrong.
* Node and `pi`, so a translation agent can run here. `/etc/armarium/guest.env` (0640,
  root:armarium) holds the machine token *and* the model key: handing over a key is only
  defensible because egress is confined to the router, the scrape allowlist and the app's
  submit listener, and that is what the units and the firewall exist to keep true.
* Five units. The agent holds the token; the proxy holds nothing but the allowlist; the nft
  handoff is the only thing in the box that can change the firewall.
* Two accounts: `armarium` (agent, and the uid the router exception is bound to) and
  `armarium-proxy` (proxy). The firewall's uid match is the reason both exist.

## Build it

```sh
sudo ./deploy/guest/build.sh          # ~10 min on a warm cache; npm adds ~170 MB to the image
# on a laptop, build the same image smaller than the server profile in pins.json:
ARMARIUM_GUEST_RAM_MB=4096 ARMARIUM_GUEST_VCPUS=2 sudo -E ./deploy/guest/build.sh
virsh define deploy/guest/domain.xml  # generated by the build, from domain.xml.in
virsh start armarium-guest
```

The build refuses to overwrite an image while a domain is running from it, refuses to
convert a filesystem that is still mounted or still opened, and prints which process held
it when it does. `images/` and `domain.xml` are generated and gitignored.

## What is proven where — read this before trusting any of it

| Claim | Proven by | How |
| --- | --- | --- |
| The agent's contract (dispatch, probe, submit, allowlist push, 401/404/409/422, pacing across a restart) | `test/integration/test_guest_agent.py` | 15 tests, offline: the real `app/guest/agent.py` as a real HTTP server against the mock site and a real uvicorn submit listener. No VM. |
| Politeness actually sleeps | same file | a 3-chapter dispatch records 2 waits, each ≥ the tier's floor; a first request waits nothing; a bulk download waits nothing |
| The proxy refuses names that are not listed, and refuses before resolving | run by hand on the build host (see below), and structurally by nftables | `deny evil-example.com` when only `example.com` is listed — the subdomain test, not just the obvious one |
| The image boots with no bootloader, kernel/initrd named from outside | this machine, 2026-12-06 | `virsh start armarium-guest` → `running`, serial console reaches `armarium-guest login` |
| The image's own files are in place (units enabled, env 0640, empty seeded allowlist) | the build, and `manifest.json` | `pacman -Qq` of the finished image is recorded, so "what is in the VM" has a written answer |
| The guest reports its own firewall state, and the doctor reads it | this machine, 2026-12-06 | `make doctor-local` against the booted VM: `vm_firewall` and `vm_firewall_egress` report `output policy drop, proxy uid 968 on 80,443,8931, …` and `app 192.168.122.1:8791`. Before this the real guest reported nothing and both checks were a permanent warning that every offline test believed was fine |
| Guest egress is confined *in the running guest* | this machine, 2026-12-06, VM up | `table inet armarium` shows `policy drop` in both hooks; as the agent's user, `curl https://example.com` with no proxy gets nothing (`000`), and through the proxy a domain that is not listed gets `403 armarium-proxy: ... is not on the site allowlist`. The counters (`ingress_drop`, `egress_drop`) are named so a check can read them instead of the guest being asked nicely |
| The app drives the real VM end to end | this machine, 2026-12-06, `./local-loop.sh` | add a novel through the guarded API → the worker pushes the allowlist (the script only *waits* for the guest to report it) → the guest probes the fixture site (title, 62 entries, 2 download links) → after the politeness interval it fetches the whole-novel TXT → 61 numbered chapters stored with the raw 471 811 bytes beside 4 317 characters of text, 61 translation jobs queued and untouched |
| A real `pi` agent runs in the box and reaches the router | this machine, 2026-12-07, `ARMARIUM_PI_MODEL=… ./local-loop.sh` | `smoke: ok` — `pi 1.8.0`/`node v26.14.0` as the unprivileged `armarium` user: 250 events, 6 tool calls (`read`, `ls`, then `write`), a 27-word `draft.md` that used the library's `Qingyun Sect` and `Ming Ye` rather than guessing, and the agent's own closing summary naming both entries it had opened. Two earlier runs used 12 and 13 calls; the shape is stable, the count is not, and the check is "did it look things up and write the file", not a number. It took four separate failures to get here, each of which is now a line elsewhere in this file: a router exception that could not be reloaded, a name the guest could not resolve, a host that would not forward, and a tool list that could not write its own output |
| The router exception reloads when the provider moves | this machine, 2026-12-07 | `local-loop.sh` pushes, then *waits*: `in effect after 2s: 443 to 10.0.0.187 (tp2.pietrasik.top)` and `this box resolves the name to: tp2.pietrasik.top -> 10.0.0.187`. It refuses to move on while the ruleset says otherwise, which is what `in_effect` in the push response always said — that field is read before the reload unit has run, so it means "before", and printing it as a verdict meant it was true and wrong at the same time |
| The guest can look a name up | this machine, 2026-12-07 | `getent` inside the guest answered every name in `/etc/hosts` and nothing else, because the host answers port 53 on `virbr0` only if its INPUT chain is told to: `ufw route allow in on virbr0 to 192.168.122.1 port 53`. `hosts_pin` pins the router's name, so the agent reached the model with DNS fully broken, which is how a run turned into 10-second connect timeouts in bursts instead of an obvious error. The check is a name that is *not* pinned — see `deploy/portcullis/RUNBOOK.md` step 3, which now carries the rule and the reason |
| The host firewall is part of this | this machine, 2026-12-06, and again 2026-12-07 | with UFW at `INPUT DROP` the guest pinged the host and every TCP connect to it timed out; `deploy/portcullis/RUNBOOK.md` step 3 has the rule. A timeout on the submit port is the host, not the app. **Forwarding is a second, separate rule**: with INPUT open the guest still could not reach the model router — `ufw-before-forward` had no rule for `virbr0` and the FORWARD policy is `DROP`, so the guest's SYNs died in the host's chain while `nft list table inet armarium` in the guest showed the router exception installed and correct. `sudo ufw route allow in on virbr0` on this lab box plus `sudo ufw default allow routed` (Arch's `DEFAULT_FORWARD_POLICY="DROP"` becomes the *policy* of UFW's FORWARD chain, at the same priority as libvirt's, so a listed rule can exist while the chain still drops); on the server, the equivalent for the edge bridge |

The image that produced those rows was built clean by `build.sh` from this checkout on
2026-12-07, and `local-loop.sh` compares every verbatim-shipped file in `images/manifest.json`
against the checkout and says out loud how far behind the running guest is — the run whose
output is quoted above reported a match. Until that check says "matches", a clean
`sudo ./deploy/guest/build.sh` plus a second `./local-loop.sh` is owed before the image is
trusted; an earlier image had files copied into it by hand while the failures above were being
found, and "it works on the VM" was not then a statement about reproducible artifacts.

Still not proven here, and not claimed: the real novel site (the loop used the fixture site on
the lab segment, so the adapter's HTML was real but the network was not), TLS through the proxy
against a real host, the production bridge and Traefik/Authelia wiring, one *chapter translated
end to end by an agent* — the pipeline still runs on chat completions, and the guest has so far
been proven to be able to run a real `pi` role, not to be wired into the loop — and any of
`deploy/sync.sh`/`update.sh`/`doctor.sh`, which do not exist yet.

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
third must succeed *only while `example.com` is on the allowlist the app pushed* — an
allowlist the guest chose for itself is not a confinement boundary.

Then the two facts that were hardest to see, because every layer reported a benign number
while they were false:

```sh
ssh -i guest_key root@192.168.122.91 'cat /var/lib/armarium/proxy-allowlist.json'
# the domains in this file are what the proxy enforces. /guest/healthz reports the digest
# of this file, read back after the write, on purpose.
nft list chain inet armarium output | grep skuid
# { 80, 443 } in production; ARMARIUM_EGRESS_PORTS only changes when something must
```
