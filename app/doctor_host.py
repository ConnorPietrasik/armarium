"""The host half of the doctor: what the app cannot see from inside its own process.

`app.doctor` certifies what a process holding the database can certify — the store is writable, the
adapters are materialised, the guest answers, the router answers. Five things sit outside that, and all
five have made a deployment look healthy while it did nothing:

  * the unit. `is-active armarium` is the only way to know the thing is *running*; `/healthz` proves a
    process exists, and a process with two listeners and a dead queue loop answers it forever.
  * what the unit grants. `ProtectSystem=strict` with a store path that never made it into
    `ReadWritePaths=` is a service that starts, serves the UI and fails its first write — and the
    drop-in is generated from `.env` at install time, so editing `.env` is enough to break it.
  * the guest domain. A rebuilt image and a stale registered definition boot into a root that no longer
    exists; `virsh dominfo` says `shut off` and the queue waits on a box that is not there.
  * the host firewall. With UFW at `INPUT DROP` the guest pings the host and every TCP connect to it
    times out, and guest DNS is a packet *to* the host's resolver: a missing `allow ... on virbr0` rule
    looks like a broken site, twice, with the same timeout. `route allow` looks even more right and
    matches nothing, because this traffic is delivered to the host and not forwarded through it. The same
    chain drops the *other* direction that matters — Traefik's container to the app's UI port — because a
    host process behind a container proxy is still an INPUT connection, and the panel ships exactly such a
    rule for its own API.
  * who owns the state. A store root-owned 0700 and a service user that cannot write its own database is
    a service that starts, binds both ports and fails its first job.

Every check here runs a host command, so every one takes a `Runner` and every one says `skip` with a
reason when the tool is missing, the box is not running the thing, or root is needed to read it. A check
that cannot run must not be able to fail a deployment; a check that can run and finds the rule missing
must not be able to pass one.
"""

from __future__ import annotations

import json
import os
import pwd
import re
import subprocess
from collections.abc import Callable, Sequence

from app.doctor import FAIL, OK, SKIP, WARN, Check
from app.env import Config

#: a host command, answered as (exit code, stdout+stderr). -1 means the command could not be run at all.
Runner = Callable[[Sequence[str]], tuple[int, str]]

#: libvirt's *system* instance. The boot unit starts the guest as root, so that is where the domain and
#: the network are defined; a bare `virsh` from an unprivileged shell reads `qemu:///session`, which has
#: no domains in it at all, and reports "no such domain" about a box that is running right now.
VIRSH_URI = "qemu:///system"

#: what "you are not root" looks like from libvirt, in its own words
_DENIED = (
    "permission denied",
    "authentication failed",
    "not authorized",
    "polkit",
    "failed to connect",
    "connection refused",
    "operation not permitted",
    "cannot access",
)

#: host conventions, overridable on the doctor's command line and nowhere in .env: these are names of
#: things on this machine, not addresses, so they are not configuration the app reads.
UNIT = "armarium"
GUEST_DOMAIN = "armarium-guest"
GUEST_NETWORK = "default"
GUEST_IFACE = "virbr0"
SERVICE_USER = "armarium"
#: the host unit that starts the guest after a reboot (libvirt's own autostart fires before virbr0 is up)
BOOT_UNIT = "armarium-vm-boot"


def shell_runner(argv: Sequence[str]) -> tuple[int, str]:
    """The real runner. A missing binary is an answer, not an exception: the doctor runs on laptops."""
    try:
        proc = subprocess.run(list(argv), capture_output=True, text=True, timeout=20, check=False)
    except FileNotFoundError:
        return (-1, f"{argv[0]} is not installed here")
    except subprocess.TimeoutExpired:
        return (-1, f"{' '.join(argv)} did not answer in 20s")
    except OSError as e:
        return (-1, f"{' '.join(argv)}: {e}")
    return (proc.returncode, (proc.stdout + proc.stderr).strip())


def check_systemd_unit(run: Runner, unit: str = UNIT) -> Check:
    """Is the service installed and up? `--role all` means one unit runs all three listeners *and* the
    queue loop, so "the unit is active" is the shortest sentence that means the system is working."""
    code, out = run(["systemctl", "list-unit-files", f"{unit}.service", "--no-legend", "--no-pager"])
    if code == -1:
        return Check("systemd_unit", SKIP, out)
    if not out.strip():
        return Check("systemd_unit", FAIL, f"{unit}.service is not installed: run deploy/setup.sh")
    code, state = run(["systemctl", "is-active", unit])
    word = state.splitlines()[0].strip() if state else ""
    if word == "active":
        code, since = run(["systemctl", "show", unit, "--property=ExecMainStartTimestamp,User", "--value"])
        return Check(
            "systemd_unit",
            OK,
            f"{unit}.service active ({since.replace(chr(10), ' ')})"
            if code == 0
            else f"{unit}.service active",
        )
    if word in ("inactive", "failed"):
        hint = f" — it exited; read `journalctl -u {unit} -n 50`" if word == "failed" else ""
        return Check("systemd_unit", FAIL if word == "failed" else WARN, f"{unit}.service is {word}{hint}")
    return Check("systemd_unit", WARN, f"{unit}.service reports {word!r}")


def _virsh(run: Runner, *args: str) -> tuple[int, str]:
    """`virsh` against the system instance, with "not root" turned into a skip instead of a failure.

    The distinction matters: `virsh dominfo` answering "Domain not found" from a session URI is a
    perfectly believable report about a guest that is up, and a doctor that prints it as FAIL trains an
    operator to distrust the doctor.
    """
    code, out = run(["virsh", "-c", VIRSH_URI, *args])
    if code and code != -1 and any(k in out.lower() for k in _DENIED):
        return (-1, f"`virsh {args[0]}` needs root on {VIRSH_URI} (run the doctor with sudo)")
    return (code, out)


def _virsh_ip(run: Runner, network: str) -> tuple[str, str]:
    """(host address, netmask) of libvirt's network, as libvirt itself states them.

    Read from `net-dumpxml` rather than from any constant: the doctor must not carry an address, and the
    address is whatever this host's default network happens to be.
    """
    code, out = _virsh(run, "net-dumpxml", network)
    if code != 0:
        return "", ""
    # quote-agnostic: libvirt prints single quotes on some versions and double on others, and a regex
    # that silently fails to match turns "host=192.168.122.1" into "host=?" in a report people trust.
    m = re.search(r"""<ip address=["\']([0-9.]+)["\'] netmask=["\']([0-9.]+)["\']""", out)
    return (m.group(1), m.group(2)) if m else ("", "")


def check_guest_domain(run: Runner, domain: str = GUEST_DOMAIN) -> Check:
    code, out = _virsh(run, "dominfo", domain)
    if code == -1:
        return Check("guest_domain", SKIP, out)
    if code != 0:
        return Check(
            "guest_domain",
            FAIL,
            f"`virsh dominfo {domain}` has no such domain: virsh define deploy/guest/domain.xml "
            "(and rule 26: after a rebuild, undefine the stale definition first)",
        )
    state = ""
    for line in out.splitlines():
        if line.lower().startswith("state:"):
            state = line.split(":", 1)[1].strip()
    if state == "running":
        return Check("guest_domain", OK, f"{domain} is running")
    return Check(
        "guest_domain",
        WARN,
        f"{domain} is {state or 'unknown'}: scraping waits for it (`virsh start {domain}`)",
    )


def check_guest_image_address(cfg: Config, *, domain: str = GUEST_DOMAIN) -> Check:
    """Does the built image agree with the address the app is about to send jobs to?

    The guest's address is not learned, it is **baked**: `build.sh` renders `10-armarium.network.in`
    from `ARMARIUM_VM_IP` and writes it into the image, because a box on an isolated bridge has no DHCP
    server to ask. So an image built for one address and an `.env` that has since moved gives a guest
    that owns no address the app is dialling - and `guest_domain` above reports `running`, which is
    true, while every dispatch to it times out. This is the one place the two facts meet.

    The manifest sits in a **checkout** (`ARMARIUM_REPO`, which `deploy/doctor.sh` sets to the tree it is
    running in), and falls back to the directory beside `ARMARIUM_REPO_ENV` — which is the same place in
    the installed layout, where the deployment's env file is the checkout's own `.env`, and a different one
    as soon as `setup.sh --env /etc/armarium/armarium.env` keeps the secrets elsewhere. Guessing a third
    place is not allowed: a check that read whatever image was lying around the machine would answer
    different questions on different boxes, which is the failure rule 18 exists to prevent. What it read is
    in the message either way, so a green line names its source (rule 56's lesson).
    """
    env = (cfg.vm_ip or "").strip()
    if not env:
        return Check("guest_image_address", SKIP, "ARMARIUM_VM_IP is not configured")
    repo_dir = (cfg.repo_dir or "").strip() or os.path.dirname(cfg.repo_env or "")
    manifest = os.path.join(repo_dir, "deploy", "guest", "images", "manifest.json") if repo_dir else ""
    if not manifest or not os.path.isfile(manifest):
        return Check(
            "guest_image_address",
            SKIP,
            f"no image manifest at {manifest or '(no ARMARIUM_REPO)'}: build the guest (`make guest`) "
            "and point ARMARIUM_REPO at the checkout it was built from, or this stays unchecked",
        )
    try:
        with open(manifest, encoding="utf-8") as fh:
            built = json.load(fh)
    except (OSError, ValueError) as e:
        return Check("guest_image_address", WARN, f"{manifest} cannot be read: {e}")
    baked = str((built.get("guest") or {}).get("addr") or "").strip()
    if not baked:
        return Check(
            "guest_image_address",
            SKIP,
            f"the manifest for {built.get('image_version') or 'the active image'} records no address "
            "(built before this was recorded): rebuild to get the check",
        )
    if baked != env:
        return Check(
            "guest_image_address",
            FAIL,
            f"the image bakes {baked} ({manifest}), {cfg.repo_env} says {env}: {domain} answers to "
            "neither or the wrong one. Rebuild (ARMARIUM_VM_IP must be right at build time) or fix .env",
        )
    return Check(
        "guest_image_address", OK, f"the image bakes {baked} ({manifest}), which is what the app dials"
    )


def check_guest_network(run: Runner, network: str = GUEST_NETWORK) -> Check:
    """libvirt's default network, up and autostarted. Without it virbr0 has no address, the guest gets no
    lease and no resolver, and the queue stalls on a box that looks healthy."""
    code, out = _virsh(run, "net-info", network)
    if code == -1:
        return Check("guest_network", SKIP, out)
    if code != 0:
        return Check("guest_network", FAIL, f"libvirt network {network!r} is not defined")
    fields = {
        line.split(":", 1)[0].strip().lower(): line.split(":", 1)[1].strip()
        for line in out.splitlines()
        if ":" in line
    }
    active = fields.get("active", "").lower() == "yes"
    autostart = fields.get("autostart", "").lower() == "yes"
    addr, mask = _virsh_ip(run, network)
    detail = f"{network} active={active} autostart={autostart} host={addr or '?'}"
    if not active:
        return Check(
            "guest_network", FAIL, f"{detail}: virbr0 has no address, so the guest has no route home"
        )
    if not autostart:
        return Check(
            "guest_network", WARN, f"{detail}: `virsh net-autostart {network}` or a reboot undoes this"
        )
    return Check("guest_network", OK, detail)


#: The action column of a rule ufw *allows*, in whichever of its two printings this line came from.
#:
#: `ufw status` renders an ingress rule as a bare `ALLOW` and keeps the two-word form for the others, so
#: on a box with both armarium rules installed, plain `ufw status` prints
#:
#:     192.168.122.1 8791/tcp on virbr0 ALLOW       192.168.122.0/24   # armarium: VM submits home
#:     Anywhere                        ALLOW FWD   Anywhere on virbr0
#:
#: and `ufw status verbose` / `numbered` print `ALLOW IN` on the first line and `ALLOW FWD` on the second.
#: A matcher that required the words `allow in` therefore failed *every* ingress rule in the plain output it
#: is handed, while passing the fixtures it was written against — which had been copied out of `numbered`.
#: Measured on the dev box 2026-12-09: both rules present, the guest submitting fine, `ufw_guest_dns` and
#: `ufw_submit_port` both FAIL. `ALLOW FWD`/`ALLOW OUT` stay excluded: a routed or outgoing allowance is
#: not the ingress rule the guest needs, and matching one is how a `route allow` line — the wrong rule this
#: fleet keeps paying for — reads as the right one.
_ALLOW_ACTION = re.compile(r"\ballow\b(?!\s+(?:fwd|out|forward)\b)")


def _to_column(line: str) -> str:
    """The `To` column of an ingress allow line, or "" when the line is not one.

    The comment is cut first: ufw prints a rule's `comment` on the same line, and a comment naming an
    address or a number is prose somebody typed, not a fact about what the rule matches.
    """
    text = line.split("#", 1)[0].lower()
    action = _ALLOW_ACTION.search(text)
    return "" if action is None else text[: action.start()].strip()


def _rule_sources(
    lines: list[str], port: int | str, iface: str = "", proto: str = "", dest: str = ""
) -> list[str]:
    """The `From` column of every ingress allow line for this port, as ufw printed it.

    One parse for both questions the doctor asks of the firewall — "is there such a rule" and "what does
    it admit" — because a matcher that answers only yes/no cannot tell a missing rule from a rule scoped
    to the wrong segment, and those two have different fixes and look identical in `ufw status`.

    Deliberately tolerant of column order and of `53/tcp` versus a bare `53` (which is both protocols),
    because matching one exact printing is how a check starts passing on a box whose output changed shape.
    The protocol part is answered honestly: a line for `53/tcp` does not satisfy a query for `53/udp`,
    which is the mistake that leaves guest DNS dead while the rule for it looks present.

    `iface` is a requirement only when it is named: the two rules the guest needs arrive on `virbr0`, but
    the rule the edge needs arrives on whichever docker bridge Traefik lives on, and its name is not
    stable across hosts (and is a substring trap: `br0` inside `virbr0`).

    `dest` is answered the same way when it is given: the guest's packets are addressed to the address the
    app told it to come back to (`Config.submit_url()`), so a rule scoped to a *different* destination is
    not this rule, however correct it looks in `ufw status numbered`. A wildcard bind leaves it empty and
    any destination will do.

    The port is searched in the `To` column only (`_to_column`), because the `From` column is a network and
    networks are full of digits: `192.168.122.0/24` is not a rule for port 24.
    """
    token = re.compile(rf"(?:^|[\s,]){re.escape(str(port))}(?:/(?:{re.escape(proto)}|any))?(?:$|[\s,])")
    # The interface is matched as a whole word too: `br0` is a substring of `virbr0`, and a matcher that
    # ignores the boundary answers "present" about an interface this box does not have.
    iface_re = (
        re.compile(rf"(?:^|[^a-z0-9]){re.escape(iface.lower())}(?:$|[^a-z0-9])") if iface else None
    )
    found: list[str] = []
    for line in lines:
        low = line.split("#", 1)[0].lower()
        to = _to_column(line)
        if not to or (iface_re is not None and not iface_re.search(low)):
            continue
        if dest and dest.lower() not in low:
            continue
        if not token.search(to):
            continue
        action = _ALLOW_ACTION.search(low)
        # Everything after the action word is the From column: `ufw status verbose` inserts a bare `in`
        # there and the line may end `on <iface>`; a `/32` prints as the bare address.
        rest = low[action.end() :].strip() if action else ""
        rest = re.sub(r"^in\s+", "", rest)
        found.append(re.sub(r"\s+on\s+\S+\s*$", "", rest).strip())
    return found


def _rule_present(
    lines: list[str], port: int | str, iface: str = "", proto: str = "", dest: str = "", src: str = ""
) -> bool:
    """A line that allows *something to this port* — on this interface, from this network, when named.

    `src` is matched in the From column as a whole field, so a rule admitting `172.17.0.0/16` does not
    answer a question about `172.18.0.0/16` (the two are one digit apart and the panel's own doctor has a
    check for exactly that drift: a rule scoped to a stale subnet is a port that is closed while the
    firewall looks configured).
    """
    sources = _rule_sources(lines, port, iface, proto, dest)
    if not src:
        return bool(sources)
    want = re.compile(rf"(?:^|[\s,]){re.escape(src.lower())}(?:$|[\s,])")
    return any(want.search(s) for s in sources)


def _fwd_rule_present(lines: list[str], ip: str) -> bool:
    """Is there a FORWARD (`route allow`) rule whose source is this address?

    Only the `ALLOW FWD` lines are searched: the edge subnet appears in ingress rules too, so a
    whole-output grep says "egress rule present" about a rule that has nothing to do with the guest. ufw
    renders a `/32` source as the bare address, so the match is anchored on field boundaries.
    """
    if not ip:
        return False
    want = re.compile(rf"(^|[\s,]){re.escape(ip)}([\s,]|$)")
    return any("allow fwd" in line.split("#", 1)[0].lower() and want.search(line.split("#", 1)[0]) for line in lines)


def check_vm_egress_rule(run: Runner, *, vm_ip: str = "", iface: str = GUEST_IFACE) -> Check:
    """Can the guest reach the internet at all? The one rule with no check was the expensive gap.

    The guest is not a container, so docker's FORWARD rules never see its traffic and the host's
    `DEFAULT_FORWARD_POLICY` does. On the box that policy is DROP, and UFW applies it as the *policy* of
    its own FORWARD chain at the same nft hook priority as libvirt's accept-and-masquerade chains, so a
    `route allow` rule can be present in `ufw status numbered` and still lose to the policy by load order
    — which is what a real guest paid for: the agent reported `Request timed out` with zero tokens while
    its own table showed the router exception installed and correct.

    Either half satisfies it: a rule for this address, or a FORWARD policy that already allows routed
    traffic (`ufw default allow routed`). Reporting only the first would fail a host that needs no rule.
    """
    code, out = run(["ufw", "status"])
    if code == -1 or "status: active" not in out.lower():
        return Check(
            "vm_egress_rule",
            SKIP,
            "cannot read `ufw status` here (it needs root, and a skipped check is not a pass)"
            if code != -1
            else out,
        )
    if not vm_ip:
        return Check("vm_egress_rule", SKIP, "ARMARIUM_VM_IP is not configured: no guest address to look for")
    _, verbose = run(["ufw", "status", "verbose"])
    if "allow (routed)" in verbose.lower():
        return Check(
            "vm_egress_rule",
            OK,
            f"the FORWARD policy already allows routed traffic, so {vm_ip} needs no rule of its own",
        )
    if _fwd_rule_present(out.splitlines(), vm_ip):
        return Check("vm_egress_rule", OK, f"route rule present for {vm_ip}/32")
    return Check(
        "vm_egress_rule",
        FAIL,
        f"nothing lets {vm_ip} out: the host forwards nothing and no `ALLOW FWD` rule names it, so every "
        f"site the guest asks times out. sudo ufw route allow from {vm_ip}/32 comment 'armarium VM egress' "
        f"— and if that rule is already there and nothing changes, the policy is what wins it: "
        f"sudo ufw default allow routed (RUNBOOK step 3; prove it from inside the guest with curl, not here)",
    )


def check_ufw(
    run: Runner,
    *,
    iface: str = GUEST_IFACE,
    submit_port: int = 0,
    network: str = GUEST_NETWORK,
    submit_dest: str = "",
) -> list[Check]:
    """The two rules the guest needs *from the host*, checked against what the firewall actually says.

    Guest DNS is a packet *to* the host resolver and the guest's results are a TCP connect *to* the submit
    port; both are delivered to the host, so both need `allow in on <iface>`, never `route allow` (which
    lands in FORWARD, matches nothing, and leaves every fetch to die on its own timeout — two different
    sites failing identically and looking slow is what that mistake looks like from the Operations page).

    The third rule the guest needs goes the other way — out — and is `check_vm_egress_rule`, kept apart
    from these two precisely because it is a FORWARD rule and these two must not be.
    """
    code, out = run(["ufw", "status"])
    if code == -1:
        return [Check("ufw_guest_dns", SKIP, out), Check("ufw_submit_port", SKIP, out)]
    if "status: inactive" in out.lower():
        return [
            Check(
                "ufw_guest_dns",
                WARN,
                "ufw is inactive: nothing is filtering, and RUNBOOK step 3 assumes it is",
            ),
            Check("ufw_submit_port", WARN, "ufw is inactive"),
        ]
    if code != 0 or "status: active" not in out.lower():
        return [
            Check("ufw_guest_dns", SKIP, f"cannot read `ufw status` without root: {out.splitlines()[:1]}"),
            Check("ufw_submit_port", SKIP, "cannot read `ufw status` without root"),
        ]
    lines = out.splitlines()
    addr, mask = _virsh_ip(run, network)
    where = f"on {iface}" + (f" to {addr}" if addr else "")
    dns = [
        Check(
            "ufw_guest_dns",
            OK if _rule_present(lines, 53, iface, proto) else FAIL,
            f"{'rule present' if _rule_present(lines, 53, iface, proto) else 'no rule'}: {proto} {where}",
        )
        for proto in ("tcp", "udp")
    ]
    # Where the packets are going, in the operator's words. For DNS it is the bridge gateway (the host's
    # own resolver); for the submit port it is whatever `Config.submit_url()` derived, which is the same
    # address on a laptop and the docker host-gateway address on the server. Naming both when they are one
    # address is how a message comes to read as two missing rules.
    submit_target = submit_dest or addr
    submit_where = f"on {iface}" + (f" to {submit_target}" if submit_target else "")
    submit_ok = bool(submit_port) and _rule_present(lines, submit_port, iface, "tcp", submit_dest)
    submit = Check(
        "ufw_submit_port",
        OK if submit_ok else FAIL,
        (
            f"rule present: tcp {submit_where} port {submit_port}"
            if submit_ok
            else f"no rule for the submit port ({submit_port or 'unknown'}) {submit_where}: the guest can "
            "reach nothing back. The destination is the address the app binds (or ARMARIUM_SUBMIT_HOST), "
            "because that is the address it tells the guest to come back to"
        ),
    )
    return [*dns, submit]


#: The docker network Traefik runs on. A name, not an address — its *subnet* is what the edge's packets
#: are sourced from, and this fleet's `edge` network is an auto-subnet, so its range is not knowable here
#: (`docs/RUNBOOK.md` in the panel: "auto-subnet (external: true), so derive the IP range when needed").
EDGE_NETWORK = "edge"


def _edge_subnet(run: Runner, cfg: Config, *, network: str = EDGE_NETWORK) -> tuple[str, str]:
    """Where the edge's packets come from, and which record said so.

    Docker first, because that is the fact: this fleet's Traefik sits on the `edge` network, whose subnet
    docker chose, while `ARMARIUM_EDGE_SUBNET` is the knob the *guest* firewall uses and ships as docker0's
    range (`172.17.0.0/16`). On the server those are two different ranges, and a rule written from the
    wrong one admits nobody. The config value is the fallback for a box with no docker in it — and the
    check says which one it used, because "the edge segment" meaning two numbers on one host is how a
    green line and a 502 end up in the same report.
    """
    code, out = run(
        ["docker", "network", "inspect", network, "-f", "{{(index .IPAM.Config 0).Subnet}}"]
    )
    got = (out or "").strip().splitlines()[0].strip() if (out or "").strip() else ""
    if code == 0 and re.fullmatch(r"(?:\d{1,3}\.){3}\d{1,3}/\d{1,2}", got):
        return got, f"the live '{network}' network"
    return (cfg.edge_subnet or "").strip(), "ARMARIUM_EDGE_SUBNET"


def check_ui_edge_rule(
    run: Runner, cfg: Config, *, network: str = EDGE_NETWORK, proto: str = "tcp"
) -> Check:
    """Can Traefik's container actually reach the app? The rule the panel needed for its own API.

    The app is a host process and Traefik is a container, so a request for `armarium.pietrasik.top` is a
    connection from the docker segment to a *host* address — which is INPUT, and INPUT is DROP. This is
    not a theory taken from this app's design: Portcullis ships exactly such a rule for `panel-api` ("allow
    from <edge subnet> to 172.17.0.1 port 8010 proto tcp"), its doctor fails when the rule is missing or
    scoped to the wrong range, and it proves the path by running curl *from inside an edge container*.
    Armarium's own route file already assumes the segment is admitted (that assumption is why the edge
    credential exists at all: a neighbour container is reachable and indistinguishable), and nothing in
    this repo wrote or checked the rule, which left one way to install this app where every request 502s
    with *nothing in the app's log* — the same sentence this RUNBOOK uses for a loopback bind, caused by a
    firewall rule nobody was told to add.

    A loopback bind is not a failure here, it is the unrouted state step 4 tells a pre-merge box to sit in,
    and `traefik_routes` is already the check that shouts about a merged route pointing at loopback.
    """
    bind = (cfg.bind or "").strip()
    port = cfg.port
    if not bind or bind.startswith("127.") or bind in ("localhost", "::1"):
        return Check(
            "ui_edge_rule",
            SKIP,
            f"the app binds {bind or '(unset)'}, so nothing off this host can reach the UI at all — that is "
            "the unrouted state before RUNBOOK step 6, and the reason a merged route 502s here is the bind, "
            "not the firewall (`traefik_routes` and `submit_address` are the checks that say so)",
        )
    code, out = run(["ufw", "status"])
    if code == -1:
        return Check("ui_edge_rule", SKIP, out)
    low = out.lower()
    if "status: inactive" in low:
        return Check(
            "ui_edge_rule", WARN, "ufw is inactive: nothing is filtering, and RUNBOOK step 3 assumes it is"
        )
    if code != 0 or "status: active" not in low:
        first = out.splitlines()[0] if out.strip() else "it printed nothing"
        return Check("ui_edge_rule", SKIP, f"cannot read `ufw status` (run the doctor with root): {first}")
    subnet, whence = _edge_subnet(run, cfg, network=network)
    dest = "" if bind in ("0.0.0.0", "::", "*") else bind
    where = f"to {dest} " if dest else ""
    if not subnet:
        return Check(
            "ui_edge_rule",
            SKIP,
            f"no edge range to look for: `docker network inspect {network}` did not answer here and "
            "ARMARIUM_EDGE_SUBNET is empty, so there is no source address to require",
        )
    lines = out.splitlines()
    scoped = ""
    found = _rule_present(lines, port, proto=proto, dest=dest, src=subnet)
    if not found and dest:
        # A rule written `from <subnet> to any port 8790` admits the edge just as well: the source is the
        # half that carries the security, and refusing to believe this shape would only teach an operator
        # to delete a working rule and retype it with the destination in it.
        found = _rule_present(lines, port, proto=proto, src=subnet)
        scoped = " (it names no destination, so it admits this port on every address this host has)"
    if found:
        return Check(
            "ui_edge_rule",
            OK,
            f"the edge may reach the UI: {proto} {where}port {port} from {subnet} ({whence}){scoped}",
        )
    # Same port, wrong source. Three sentences and one fix, but they are different sentences: a rule scoped
    # to a stale range and no rule at all look the same from a browser. Looked for without a destination, so
    # a rule addressed to an address this host no longer has still shows up as the stale thing it is.
    others = [s for s in _rule_sources(lines, port, proto=proto) if s]
    command = f"sudo ufw allow in from {subnet} {where}port {port} proto {proto} comment 'armarium UI from the edge network'"
    if any(s in ("anywhere", "0.0.0.0/0") for s in others):
        return Check(
            "ui_edge_rule",
            FAIL,
            f"port {port} is open to Anywhere, not to {subnet} ({whence}): the only thing between the WAN "
            f"and this app is the edge credential. Scope it — delete the wide rule and add: {command}",
        )
    if others:
        return Check(
            "ui_edge_rule",
            FAIL,
            f"a rule admits {proto} {where}port {port} but from {'; '.join(sorted(set(others)))}, which is "
            f"not the edge segment ({subnet}, read from {whence}) — so Traefik is dropped and the site 502s "
            f"with nothing in the app's log. Derive the live range (sudo docker network inspect {network} "
            f"-f '{{{{(index .IPAM.Config 0).Subnet}}}}'), delete the stale rule "
            f"(sudo ufw status numbered), and add: {command}",
        )
    return Check(
        "ui_edge_rule",
        FAIL,
        f"nothing admits the edge segment ({subnet}, read from {whence}) to the UI on "
        f"{where}port {port}: Traefik's container connects to a *host* address, which is INPUT, and INPUT "
        f"is DROP — so the route answers 502 and the app's log stays empty, exactly as it does with a "
        f"loopback bind. This is the rule Portcullis ships for its own API over the same segment: {command} "
        "(RUNBOOK step 3; prove it from inside an edge container, not from the host)",
    )


def check_unit_state_paths(run: Runner, cfg: Config, *, unit: str = UNIT) -> Check:
    """Does the installed unit actually grant write access to the paths `.env` names?

    The unit ships `ProtectSystem=strict`, which makes the whole filesystem read-only except what
    `ReadWritePaths=` lists, and systemd cannot interpolate an `EnvironmentFile` value into a path — so
    `deploy/setup.sh` generates `armarium.service.d/state.conf` from `.env` at install time. Edit `.env`
    to move the store and restart the service without re-running setup, and the app starts, binds both
    ports, answers `/healthz`, shows a green Operations page and cannot write one byte: rule 37's failure
    one layer down, and `check_state_dirs` cannot see it because the directory is owned correctly.

    The comparison is prefix-based because `ReadWritePaths` covers everything under the path it names, and
    the database needs its own *directory* (WAL writes `-wal` and `-shm` beside it).
    """
    code, state = run(["systemctl", "is-active", unit])
    if code == -1:
        return Check("unit_state_paths", SKIP, state)
    if state.splitlines()[:1] != ["active"]:
        return Check("unit_state_paths", SKIP, f"{unit}.service is {state or 'unknown'}: nothing to read")
    code, out = run(["systemctl", "show", unit, "--property=ReadWritePaths", "--property=ProtectSystem"])
    if code != 0:
        return Check("unit_state_paths", SKIP, f"systemctl could not read {unit}.service: {out[:120]}")
    # Parsed as `Key=value` rather than with `--value`: asking for two properties and trusting systemd to
    # print them in the order they were asked for is a bet on an undocumented detail, and getting it wrong
    # reads the sandbox setting as a path list.
    props: dict[str, str] = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            props[k.strip()] = v.strip()
    granted, protect = props.get("ReadWritePaths", ""), props.get("ProtectSystem", "")
    if protect != "strict":
        return Check(
            "unit_state_paths",
            OK,
            f"ProtectSystem={protect}: the filesystem is not fenced off, so the drop-in is not load bearing",
        )
    if not cfg.db_path or not cfg.store_root:
        return Check("unit_state_paths", SKIP, "ARMARIUM_DB / ARMARIUM_STORE not configured")
    # Space-separated is what `systemctl show` prints; a state path with a space in it is not something
    # this deployment supports anywhere else either (the drop-in is one `ReadWritePaths=` line).
    roots = [p for p in granted.split() if p]
    want = {
        "database directory": os.path.dirname(cfg.db_path),
        "object store": cfg.store_root,
        "adapter registry": cfg.adapter_dir or "",
        "cast library": cfg.library_root or "",
    }
    missing = [
        f"{label} {path}"
        for label, path in want.items()
        if path and not any(path == root or path.startswith(root.rstrip("/") + "/") for root in roots)
    ]
    if missing:
        return Check(
            "unit_state_paths",
            FAIL,
            f"{unit}.service cannot write {'; '.join(missing)} — the drop-in says {granted or '(nothing)'}: "
            f"re-run deploy/setup.sh, which regenerates {unit}.service.d/state.conf from .env",
        )
    return Check("unit_state_paths", OK, f"{len(want)} state path(s) granted by {unit}.service.d")


def check_vm_boot_unit(run: Runner, unit: str = BOOT_UNIT) -> Check:
    """Does the scraper VM come back by itself after the host reboots?

    libvirt's `autostart` fires while libvirtd is still initialising, before the virtual network exists,
    and the domain then sits `shut off` for the rest of the boot. The queue fills, the Operations page
    shows a busy system, and the only thing that says why is a `virsh domstate` nobody thought to run —
    the same green-while-dead shape as a worker loop that died inside a live process.

    `deploy/setup.sh` installs and enables this unit, so "disabled" here means the box was set up by hand
    or the unit was never installed: a decision that only shows up the first time the server reboots.
    """
    code, out = run(["systemctl", "is-enabled", unit])
    if code == -1:
        return Check("vm_boot_unit", SKIP, out)
    said = out.lower()
    if any(k in said for k in ("not-found", "no such file", "could not be found", "does not exist")):
        return Check(
            "vm_boot_unit",
            FAIL,
            f"{unit}.service is not installed: after a host reboot the guest stays `shut off` and nothing "
            "in the app says so. `deploy/setup.sh` installs and enables it",
        )
    word = out.splitlines()[0].strip() if out else ""
    if word in ("enabled", "enabled-runtime", "static", "alias", "linked", "indirect"):
        return Check("vm_boot_unit", OK, f"{unit}.service is {word}")
    if word == "masked":
        return Check(
            "vm_boot_unit",
            FAIL,
            f"{unit}.service is masked, so it cannot start at boot: `systemctl unmask {unit}` — and find "
            "out who masked it",
        )
    return Check(
        "vm_boot_unit",
        FAIL,
        f"{unit}.service is {word or 'unknown'}: the guest will not start itself after a reboot — "
        f"`systemctl enable {unit}`",
    )


def check_state_dirs(cfg: Config, *, user: str = SERVICE_USER) -> Check:
    """Can the service user write what it owns? Root-owned state and an unprivileged unit is the pair that
    produces a running service whose every job fails on the first write.

    Every path `.env` names, plus the database file itself when it exists: the directories can all be
    right and the file inside one still belong to root.
    """
    if not cfg.db_path or not cfg.store_root:
        return Check("state_ownership", SKIP, "ARMARIUM_DB / ARMARIUM_STORE not configured")
    try:
        uid = pwd.getpwnam(user).pw_uid
    except KeyError:
        return Check(
            "state_ownership", WARN, f"no such user {user!r}: the unit names a user that does not exist here"
        )
    # The database *file* is on this list and not only its directory. `deploy/doctor.sh` says run it as
    # root (ufw needs it) while the unit runs as `armarium`, so anything that opens a missing database
    # read-write creates it root-owned in a directory the service owns — and the service then starts,
    # binds both ports, and fails its first write. The directories being right is not the fact; the file
    # the service opens is.
    dirs = [
        cfg.db_path if os.path.exists(cfg.db_path) else "",
        os.path.dirname(cfg.db_path),
        cfg.store_root,
        cfg.adapter_dir or "",
        cfg.library_root or "",
    ]
    wrong: list[str] = []
    checked: list[str] = []
    for d in dirs:
        if not d:
            continue
        try:
            st = os.stat(d)
        except OSError as e:
            wrong.append(f"{d} missing ({e.strerror})")
            continue
        checked.append(d)
        if st.st_uid != uid:
            wrong.append(f"{d} is uid {st.st_uid}, not {user}")
        if st.st_mode & 0o002:
            wrong.append(f"{d} is world-writable")
    if wrong:
        return Check("state_ownership", FAIL if len(wrong) == len(dirs) else WARN, "; ".join(wrong))
    return Check("state_ownership", OK, f"{len(checked)} state path(s) owned by {user}")


def host_checks(
    cfg: Config,
    *,
    run: Runner = shell_runner,
    unit: str = UNIT,
    domain: str = GUEST_DOMAIN,
    network: str = GUEST_NETWORK,
    iface: str = GUEST_IFACE,
    service_user: str = SERVICE_USER,
) -> list[Check]:
    """Everything in this module, in the order an operator reads it: is it up, is the box up, can the box
    reach us, can we write our own files."""
    return [
        check_systemd_unit(run, unit),
        check_guest_domain(run, domain),
        check_guest_image_address(cfg, domain=domain),
        check_guest_network(run, network),
        # `submit_dest` is the address the app tells the guest to come back to: a rule scoped to the
        # bridge gateway does not cover an app bound to the docker host-gateway address, and the guest's
        # packets are addressed to the former while its *source* is the bridge. Both halves must line up.
        *check_ufw(
            run,
            iface=iface,
            submit_port=cfg.submit_port,
            network=network,
            submit_dest=cfg.submit_url()[0].split("://", 1)[-1].rsplit(":", 1)[0],
        ),
        check_vm_egress_rule(run, vm_ip=cfg.vm_ip, iface=iface),
        # The third ingress rule, and the one in the other direction: the edge reaching the UI. It reads
        # the same `ufw status` output for the same reason — a route that 502s with an empty app log is
        # indistinguishable from a dead app, and only the firewall knows which one it is.
        check_ui_edge_rule(run, cfg),
        check_unit_state_paths(run, cfg, unit=unit),
        check_vm_boot_unit(run),
        check_state_dirs(cfg, user=service_user),
    ]
