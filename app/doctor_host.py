"""The host half of the doctor: what the app cannot see from inside its own process."""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
from collections.abc import Callable, Sequence

from app.api.security import is_loopback
from app.doctor import FAIL, OK, SKIP, WARN, Check
from app.env import Config
from app.vm_client import CONNECT_S

Runner = Callable[[Sequence[str]], tuple[int, str]]

VIRSH_URI = "qemu:///system"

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

# The compose project name, pinned by compose.yaml's `name:`. Containers are looked up by label, not
# by name.
PROJECT = "armarium"
# One compose service per role. The service name is also the DNS name Traefik dials on the edge
# network, which is why these are not `ui`/`submit`/`worker`: too generic to be safe on a network
# other projects share.
SERVICES = {"ui": "armarium-ui", "submit": "armarium-submit", "worker": "armarium-worker"}
GUEST_DOMAIN = "armarium-guest"
GUEST_NETWORK = "default"
GUEST_IFACE = "virbr0"
BOOT_UNIT = "armarium-vm-boot"
# The one reading of libvirt's firewall table, next to the remedy that opens the flow with it.
LIBVIRT_ROUTE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "deploy", "libvirt_route.py")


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


def _docker_containers(run: Runner, service: str) -> list[str]:
    """The containers compose made for one service, found by label rather than by name.

    The running one first, newest first: a recreate window has the old (stopped) and the new
    (starting) container matching at once, and every caller wants the live one.
    """
    code, out = run(
        [
            "docker",
            "ps",
            "-a",
            "--filter",
            f"label=com.docker.compose.project={PROJECT}",
            "--filter",
            f"label=com.docker.compose.service={service}",
            "--format",
            "{{.Names}}\t{{.State}}\t{{.CreatedAt}}",
        ]
    )
    if code != 0:
        return []
    rows = []
    for line in out.splitlines():
        parts = line.split("\t")
        if parts and parts[0].strip():
            rows.append((parts[0].strip(), parts[1] if len(parts) > 1 else "", parts[2] if len(parts) > 2 else ""))
    rows.sort(key=lambda r: r[2], reverse=True)
    rows.sort(key=lambda r: r[1] != "running")  # stable: running first regardless of age
    return [name for name, _, _ in rows]


def check_containers(run: Runner) -> Check:
    """Every role's container running and healthy. A crashed role fails the check; one stopped
    cleanly (exit 0, e.g. `docker compose stop` draining a job) only warns — the old unit check
    read `failed` and `inactive` the same way, and a planned stop is not a broken deployment."""
    lines: list[str] = []
    worst = OK
    for role, service in SERVICES.items():
        names = _docker_containers(run, service)
        if not names:
            if run(["docker", "info", "--format", "{{.ServerVersion}}"])[0] != 0:
                return Check("containers", SKIP, "docker is not installed or not reachable here")
            return Check(
                "containers",
                FAIL,
                f"no {service} container: run `docker compose up -d` from the checkout",
            )
        name = names[0]
        code, out = run(
            [
                "docker",
                "inspect",
                "-f",
                "{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}|{{.HostConfig.RestartPolicy.Name}}|{{.State.ExitCode}}",
                name,
            ]
        )
        if code != 0:
            return Check("containers", SKIP, out)
        state, health, policy, exit_code = (out.split("|") + ["", "", "", ""])[:4]
        if state != "running":
            # A crash loop reads as `restarting` carrying the last crash's exit code, so a non-zero
            # code is a crash wherever it shows up; 0 is a stop that was asked for.
            if exit_code == "0":
                worst = WARN if worst != FAIL else FAIL
                lines.append(f"{role} is stopped cleanly — `docker compose up -d` to bring it back")
            else:
                worst = FAIL
                lines.append(f"{role} is {state or 'unknown'} (exit {exit_code or '?'}) — read `docker logs {name}`")
        elif health == "none":
            # Not a failure of this box, but nothing will notice if the container dies either.
            worst = WARN if worst != FAIL else FAIL
            lines.append(f"{role} is running with no healthcheck: nothing would report it dead")
        elif health != "healthy":
            if health == "unhealthy":
                worst = FAIL
            elif worst != FAIL:
                worst = WARN
            tail = (
                f" — the probe's own output says why: `docker inspect --format '{{{{json .State.Health.Log}}}}' {name}`"
                if health == "unhealthy"
                else ""
            )
            lines.append(f"{role} is running, health {health}{tail}")
        else:
            lines.append(f"{role} healthy" + (f" ({policy})" if policy and policy != "no" else ""))
    return Check("containers", worst, "; ".join(lines))


def container_uid(run: Runner, service: str = "") -> int | None:
    """The uid the containers run as, from the running container rather than from a config file."""
    names = _docker_containers(run, service or SERVICES["worker"])
    if not names:
        return None
    code, out = run(["docker", "inspect", "-f", "{{.Config.User}}", names[0]])
    if code != 0:
        return None
    got = out.strip().split(":")[0]
    return int(got) if got.isdigit() else None


def _virsh(run: Runner, *args: str) -> tuple[int, str]:
    """`virsh` against the system instance, with "not root" turned into a skip instead of a failure."""
    code, out = run(["virsh", "-c", VIRSH_URI, *args])
    if code and code != -1 and any(k in out.lower() for k in _DENIED):
        return (-1, f"`virsh {args[0]}` needs root on {VIRSH_URI} (run the doctor with sudo)")
    return (code, out)


def _virsh_ip(run: Runner, network: str) -> tuple[str, str]:
    """(host address, netmask) of libvirt's network, as libvirt itself states them."""
    code, out = _virsh(run, "net-dumpxml", network)
    if code != 0:
        return "", ""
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
            f"`virsh dominfo {domain}` has no such domain: deploy/guest/register.sh defines it from deploy/guest/domain.xml",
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
    """Does the built image agree with the address the app is about to send jobs to?"""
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
    return Check("guest_image_address", OK, f"the image bakes {baked} ({manifest}), which is what the app dials")


def check_guest_network(run: Runner, network: str = GUEST_NETWORK) -> Check:
    code, out = _virsh(run, "net-info", network)
    if code == -1:
        return Check("guest_network", SKIP, out)
    if code != 0:
        return Check("guest_network", FAIL, f"libvirt network {network!r} is not defined")
    fields = {line.split(":", 1)[0].strip().lower(): line.split(":", 1)[1].strip() for line in out.splitlines() if ":" in line}
    active = fields.get("active", "").lower() == "yes"
    autostart = fields.get("autostart", "").lower() == "yes"
    addr, mask = _virsh_ip(run, network)
    detail = f"{network} active={active} autostart={autostart} host={addr or '?'}"
    if not active:
        return Check("guest_network", FAIL, f"{detail}: virbr0 has no address, so the guest has no route home")
    if not autostart:
        return Check("guest_network", WARN, f"{detail}: `virsh net-autostart {network}` or a reboot undoes this")
    return Check("guest_network", OK, detail)


_ALLOW_ACTION = re.compile(r"\ballow\b(?!\s+(?:fwd|out|forward)\b)")


def _to_column(line: str) -> str:
    """The `To` column of an ingress allow line, or "" when the line is not one."""
    text = line.split("#", 1)[0].lower()
    action = _ALLOW_ACTION.search(text)
    return "" if action is None else text[: action.start()].strip()


def _rule_sources(lines: list[str], port: int | str, iface: str = "", proto: str = "", dest: str = "") -> list[str]:
    """The `From` column of every ingress allow line for this port, as ufw printed it."""
    token = re.compile(rf"(?:^|[\s,]){re.escape(str(port))}(?:/(?:{re.escape(proto)}|any))?(?:$|[\s,])")
    iface_re = re.compile(rf"(?:^|[^a-z0-9]){re.escape(iface.lower())}(?:$|[^a-z0-9])") if iface else None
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
        rest = low[action.end() :].strip() if action else ""
        rest = re.sub(r"^in\s+", "", rest)
        found.append(re.sub(r"\s+on\s+\S+\s*$", "", rest).strip())
    return found


def _rule_present(lines: list[str], port: int | str, iface: str = "", proto: str = "", dest: str = "", src: str = "") -> bool:
    """A line that allows *something to this port* — on this interface, from this network, when named."""
    sources = _rule_sources(lines, port, iface, proto, dest)
    if not src:
        return bool(sources)
    want = re.compile(rf"(?:^|[\s,]){re.escape(src.lower())}(?:$|[\s,])")
    return any(want.search(s) for s in sources)


def _fwd_rule_present(lines: list[str], ip: str) -> bool:
    """Is there a FORWARD (`route allow`) rule whose source is this address?"""
    if not ip:
        return False
    # The mask is optional: ufw drops a /32 of its own accord, so only a hand-written rule keeps one.
    want = re.compile(rf"(^|[\s,]){re.escape(ip)}(?:/(?:32|128))?([\s,]|$)")
    return any("allow fwd" in line.split("#", 1)[0].lower() and want.search(line.split("#", 1)[0]) for line in lines)


def check_vm_egress_rule(run: Runner, *, vm_ip: str = "", iface: str = GUEST_IFACE) -> Check:
    """Can the guest reach the internet at all?"""
    code, out = run(["ufw", "status"])
    if code == -1 or "status: active" not in out.lower():
        return Check(
            "vm_egress_rule",
            SKIP,
            "cannot read `ufw status` here (it needs root, and a skipped check is not a pass)" if code != -1 else out,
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
        return Check("vm_egress_rule", OK, f"route rule present for {vm_ip}")
    return Check(
        "vm_egress_rule",
        FAIL,
        f"nothing lets {vm_ip} out: the host forwards nothing and no `ALLOW FWD` rule names it, so every "
        f"site the guest asks times out. deploy/setup.sh writes this rule; by hand, "
        f"sudo ufw route allow from {vm_ip} comment 'armarium VM egress'. "
        f"And if the rule is there and nothing changes, the policy is what wins it: "
        f"sudo ufw default allow routed. Prove it from inside the guest with curl, not here.",
    )


# What the probe prints, so a line of output can be told apart from a container that never ran it.
# Not an ARMARIUM_ name: test/check_contract.py reads every one of those as an env var the app takes.
_PROBE_MARKER = "dispatch probe:"

# Every path answers, the snippet's own mistakes included: one that raises reads as "never ran it",
# which blames the container for a bug in here.
_DISPATCH_PROBE = """
import socket, sys
try:
    with socket.create_connection((sys.argv[1], int(sys.argv[2])), float(sys.argv[3])):
        pass
except Exception as e:
    print("dispatch probe: " + type(e).__name__ + ": " + str(e))
    raise SystemExit(0)
print("dispatch probe: connected")
"""


def _tcp_open(host: str, port: int, wait: float) -> str:
    """Empty when it connects, else why not. Same contract as the probe: nothing escapes to the caller."""
    try:
        with socket.create_connection((host, port), wait):
            pass
    except Exception as e:
        return f"{type(e).__name__}: {e}"
    return ""


def _probe_container(run: Runner, container: str, cfg: Config, wait: float) -> tuple[str | None, str]:
    """The probe's answer from inside the container, or None when the container never ran it.

    The output rides along because a None is only useful beside what the container said instead.
    """
    _, out = run(
        [
            "docker",
            "exec",
            container,
            "python",
            "-c",
            _DISPATCH_PROBE,
            cfg.vm_ip,
            str(cfg.vm_port),
            str(wait),
        ]
    )
    for line in out.splitlines():
        if line.startswith(_PROBE_MARKER):
            answer = line[len(_PROBE_MARKER) :].strip()
            return ("" if answer == "connected" else answer), out
    return None, out


def _guest_bridge(run: Runner, vm_ip: str, fallback: str) -> str:
    """The bridge the host routes the guest through, or *fallback* when that cannot be told.

    Only a direct (on-link) route names the bridge: a route through a gateway means the bridge is
    down, and the device it names belongs to the default route, not to libvirt's table.
    """
    code, out = run(["ip", "-o", "-4", "route", "get", vm_ip])
    if code != 0 or " via " in out:
        return fallback
    if (dev := re.search(r"\bdev\s+(\S+)", out)) and dev.group(1) != "lo":
        return dev.group(1)
    return fallback


def _libvirt_route(run: Runner, iface: str, vm_ip: str, port: int) -> tuple[str, str]:
    """(state, chain) from deploy/libvirt_route.py — the one reading of libvirt's table.

    Shelled out to rather than re-parsed here: deploy/dispatch-route.sh opens the flow from the same
    answer, and a second parser is how the doctor and the remedy come to disagree about the box.
    """
    code, out = run([sys.executable, LIBVIRT_ROUTE, iface, vm_ip, str(port)])
    if code != 0:
        return "unreadable", ""
    state, _, chain = out.strip().partition("\t")
    return (state.strip() or "unreadable"), chain.strip()


def _how(why: str) -> str:
    """Refused, dropped or unrouted: they send an operator to different files.

    Only a refusal can be libvirt's, because its `reject` answers with a reset and can only ever look
    like that; a timeout is the absence of an answer.
    """
    low = why.lower()
    if "timed out" in low or "timeout" in low:
        return "dropped"
    if "refus" in low or "reset" in low:
        return "refused"
    if "unreachable" in low or "no route" in low:
        return "unrouted"
    return "failed"


def check_vm_dispatch(run: Runner, cfg: Config, *, wait: float = CONNECT_S, probe=_tcp_open, iface: str = GUEST_IFACE) -> Check:
    """Can a container reach the guest's dispatch endpoint?

    app/doctor.py's `vm` check asks a version of this from wherever the doctor runs, and
    deploy/doctor.sh runs the doctor on the host. Those are not one route: a container's packets cross
    the host's FORWARD path, and libvirt's firewall for the NAT network answers a new connection to the
    guest's segment from there, so the host can be green while no job can leave. Every role builds a VM
    client (app/main.py build()), so all three containers are asked. A connect that succeeds is all
    this proves — not the token, the path, or an answer.

    `wait` is the app's own CONNECT_S, so the probe fails where a dispatch would fail. `probe` is this
    host's half of the comparison and takes `_tcp_open`'s arguments; it is a parameter so the suite can
    answer it without a network.
    """
    if not cfg.vm_ip:
        return Check("vm_dispatch", SKIP, "ARMARIUM_VM_IP not configured")
    if run(["docker", "info", "--format", "{{.ServerVersion}}"])[0] != 0:
        return Check("vm_dispatch", SKIP, "docker is not installed or not reachable here")
    bridge = _guest_bridge(run, cfg.vm_ip, iface)
    asked: list[tuple[str, str]] = []
    mute: list[str] = []
    for service in SERVICES.values():
        names = _docker_containers(run, service)
        if not names:
            continue
        there, said = _probe_container(run, names[0], cfg, wait)
        if there is None:
            mute.append(f"{names[0]}: {said.strip()[:160] or 'no output'}")
        else:
            asked.append((names[0], there))
    if not asked:
        return Check(
            "vm_dispatch",
            SKIP,
            "no running container to ask from"
            + (f" ({'; '.join(mute)})" if mute else "")
            + ": a stopped container is check_containers' finding, and a `docker exec` that outlives the "
            "runner's own 20s reads the same from here",
        )
    here = probe(cfg.vm_ip, cfg.vm_port, wait)
    where = f"{cfg.vm_ip}:{cfg.vm_port}"
    blocked = [(name, why) for name, why in asked if why]
    if not blocked:
        tail = f"; this host cannot ({here}), so it is the doctor's host-side `vm` checks that are down" if here else ""
        who = ", ".join(name for name, _ in asked)
        return Check(
            "vm_dispatch",
            OK,
            f"{where} answers from inside {who}, which is the route the app dispatches over{tail}"
            + (f"; {len(mute)} more container(s) could not be asked ({'; '.join(mute)})" if mute else ""),
        )
    single = len(blocked) == 1
    said = "; ".join(why if single else f"{name}: {why}" for name, why in blocked)
    who = blocked[0][0] if single else ", ".join(name for name, _ in blocked)
    mute_note = f"; {len(mute)} more container(s) could not be asked ({'; '.join(mute)})" if mute else ""
    if here:
        return Check(
            "vm_dispatch",
            FAIL,
            f"neither {who} nor this host ({here}) can reach {where}: the guest is down, {bridge} has no "
            "address, or the guest's own nftables drops the source — `guest_domain` and `guest_network` "
            f"say which{mute_note}",
        )
    state, chain = _libvirt_route(run, bridge, cfg.vm_ip, cfg.vm_port)
    # Two facts, kept apart: what the table says, and what the failures looked like. One run has been
    # seen answering some containers with a reset and leaving others waiting, so neither alone is the
    # whole story — and the chain is named only where the check is actually blaming it.
    table = {
        "missing": "libvirt's table refuses a new connection to this segment",
        "open": "libvirt already accepts this flow",
        "none": "libvirt's table refuses nothing on this bridge",
        "absent": "libvirt has no firewall table here (backend off or not managing one)",
        "unreadable": "libvirt's table needs root to read",
    }.get(state, "libvirt's table says nothing about this bridge")
    kinds = {_how(why) for _, why in blocked}
    if kinds == {"refused"} and state == "missing":
        cause = f"libvirt's `{chain}` chain is what refuses it: a connect that did not leave by OUTPUT"
    else:
        bits = []
        if "refused" in kinds:
            bits.append("some failures were refused, which is an answer")
        if "dropped" in kinds:
            bits.append("some timed out, which no refusal is")
        if "unrouted" in kinds:
            bits.append("some were unreachable")
        if "failed" in kinds:
            bits.append("some failed in another way")
        cause = f"{table}, and {' and '.join(bits)}"
        if "refused" not in kinds:
            cause += (
                " — so look at the guest's own nftables input chain, or at ARMARIUM_EDGE_SUBNET/ARMARIUM_OPS_SUBNET "
                "not covering the address docker masquerades the container's source to"
            )
        elif state == "missing":
            cause += " — refusals point at libvirt's chain, but not every failure was one, so the guest's input chain is suspect too"
    fix = (
        "Open the host's half with `sudo deploy/dispatch-route.sh` (armarium-dispatch-route.service, and its "
        "timer, re-apply it after libvirt rewrites its table)"
        if state in ("missing", "unreadable")
        else "deploy/portcullis/RUNBOOK.md has the long version"
    )
    return Check(
        "vm_dispatch",
        FAIL,
        f"{who} cannot reach {where} while this host can ({said}), so the broken route is the containers' "
        f"and not the guest's. {cause}. {fix}.{mute_note}",
    )


def check_ufw(
    run: Runner,
    *,
    iface: str = GUEST_IFACE,
    network: str = GUEST_NETWORK,
) -> list[Check]:
    """The rules the guest needs *from the host*: its resolver, and nothing else.

    The submit port is deliberately not one of them. The listener is a container with its port
    published to a single address, and docker programs that DNAT in nat/PREROUTING — ahead of ufw's
    INPUT chain — so a rule here decides nothing. Asserting it would be a check that passes for the
    wrong reason; check_published_bindings asserts the binding that actually decides.
    """
    code, out = run(["ufw", "status"])
    if code == -1:
        return [Check("ufw_guest_dns", SKIP, out)]
    if "status: inactive" in out.lower():
        return [
            Check(
                "ufw_guest_dns",
                WARN,
                "ufw is inactive: nothing is filtering, and the rules deploy/setup.sh adds assume it is",
            )
        ]
    if code != 0 or "status: active" not in out.lower():
        return [Check("ufw_guest_dns", SKIP, f"cannot read `ufw status` without root: {out.splitlines()[:1]}")]
    lines = out.splitlines()
    addr, mask = _virsh_ip(run, network)
    where = f"on {iface}" + (f" to {addr}" if addr else "")
    return [
        Check(
            "ufw_guest_dns",
            OK if _rule_present(lines, 53, iface, proto) else FAIL,
            f"{'rule present' if _rule_present(lines, 53, iface, proto) else 'no rule'}: {proto} {where}",
        )
        for proto in ("tcp", "udp")
    ]


EDGE_NETWORK = "edge"


def _edge_subnet(run: Runner, cfg: Config, *, network: str = EDGE_NETWORK) -> tuple[str, str]:
    """Where the edge's packets come from, and which record said so."""
    code, out = run(["docker", "network", "inspect", network, "-f", "{{(index .IPAM.Config 0).Subnet}}"])
    got = (out or "").strip().splitlines()[0].strip() if (out or "").strip() else ""
    if code == 0 and re.fullmatch(r"(?:\d{1,3}\.){3}\d{1,3}/\d{1,2}", got):
        return got, f"the live '{network}' network"
    return (cfg.edge_subnet or "").strip(), "ARMARIUM_EDGE_SUBNET"


def check_edge_reach(run: Runner, cfg: Config, *, network: str = EDGE_NETWORK) -> Check:
    """Can Traefik's container reach the app?

    Not a firewall question any more. Both are containers on the same external network, so the route
    is container-to-container on one bridge and never touches this host's INPUT chain: verified with
    ufw active and no rule of any kind for the port. What decides it is that the container is attached
    to that network at all. The other half — that the panel's route names this service — is
    app/doctor.py's traefik_routes, which reads the deployed route.
    """
    names = _docker_containers(run, SERVICES["ui"])
    if not names:
        return Check("edge_reach", SKIP, "no armarium-ui container to ask about")
    code, out = run(["docker", "inspect", "-f", "{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}", names[0]])
    if code != 0:
        return Check("edge_reach", SKIP, out)
    attached = out.split()
    if network not in attached:
        return Check(
            "edge_reach",
            FAIL,
            f"{names[0]} is on {', '.join(attached) or 'no network'} and not on '{network}': Traefik is on "
            f"'{network}' and dials the app by service name there, so the route answers 502 with nothing in "
            f"the app's log. compose.yaml joins it — re-run `docker compose up -d` from the checkout",
        )
    subnet, whence = _edge_subnet(run, cfg, network=network)
    tail = f" ({subnet}, read from {whence})" if subnet else ""
    return Check("edge_reach", OK, f"{names[0]} is on '{network}'{tail}: Traefik reaches it by service name")


def _published(run: Runner, service: str) -> list[tuple[str, str]]:
    """[(container port, "host_address:host_port")] exactly as docker reports them."""
    names = _docker_containers(run, service)
    if not names:
        return []
    code, out = run(["docker", "port", names[0]])
    if code != 0:
        return []
    pairs = []
    for line in out.splitlines():
        if "->" in line:
            left, right = (part.strip() for part in line.split("->", 1))
            pairs.append((left, right))
    return pairs


def check_published_bindings(run: Runner, cfg: Config) -> Check:
    """Who can reach the two ports — decided by docker's DNAT, not by ufw.

    This is the check the old `ufw allow in on virbr0 ... port 8791` rule used to stand for, and it
    has to be this one: a published port is DNAT'd in nat/PREROUTING, before ufw's INPUT chain sees
    the packet, so the rule was decoration while reading like a gate. Two things are failures here:
    the submit port published somewhere other than the address the guest is told to post back to
    (a bare host port means every interface, the public one included), and the UI published on the
    host at all, which Traefik has no reason to reach.
    """
    if not (_docker_containers(run, SERVICES["submit"]) or _docker_containers(run, SERVICES["ui"])):
        # A stopped stack is check_containers' failure to report; blaming the bindings here would
        # send the operator to compose.yaml for a problem that is not there.
        return Check("published_bindings", SKIP, "no containers to inspect: check_containers says whether that is a failure")
    lines: list[str] = []
    problems: list[str] = []
    verified: list[str] = []
    submit_url, submit_why = cfg.submit_url()
    submit_host = submit_url.split("://", 1)[-1].rsplit(":", 1)[0] if submit_url else ""
    pairs = _published(run, SERVICES["submit"])
    if not pairs:
        if cfg.vm_ip:
            problems.append("the submit port is published nowhere, so the guest has nothing to post back to")
        else:
            lines.append("submit: not published (no ARMARIUM_VM_IP, so nothing needs to post home)")
    for container_port, host in pairs:
        addr = host.rsplit(":", 1)[0]
        if addr in ("", "0.0.0.0", "*", "::"):
            problems.append(
                f"{container_port} is published on every interface ({host}): that is the machine door the "
                f"scraper VM posts through, open to the internet and gated only by the machine token"
            )
        elif is_loopback(addr):
            # Loopback is only a failure when a guest is expected to post home to it; a dev box with
            # no VM_IP publishing loopback is in the state .env.example documents.
            if cfg.vm_ip:
                problems.append(f"{container_port} is published to {addr}, which inside the guest is the guest itself")
            else:
                lines.append(
                    f"submit: {container_port} -> {host} (loopback only, and no ARMARIUM_VM_IP: "
                    "nothing needs to post home, but nothing can)"
                )
        elif not submit_host:
            # The comparison this check exists for cannot be made at all: say so rather than
            # passing the binding for the wrong reason.
            problems.append(
                f"{container_port} is published to {addr}, but the app cannot build a submit URL "
                f"({submit_why}): the published address and the address the guest is told to post to "
                "are the same value by design, so this cannot be confirmed"
            )
        elif addr != submit_host:
            problems.append(
                f"{container_port} is published to {addr} but the guest is told to post to {submit_host}"
                f" (ARMARIUM_SUBMIT_HOST): the two are the same value by design, so one of them is wrong"
            )
        else:
            lines.append(f"submit: {container_port} -> {host}, and nothing else")
            verified.append(container_port)
    for container_port, host in _published(run, SERVICES["ui"]):
        addr = host.rsplit(":", 1)[0]
        if is_loopback(addr):
            lines.append(f"ui: {container_port} -> {host} (host-local probe only)")
            verified.append(container_port)
        else:
            problems.append(
                f"the UI is published to {addr}: Traefik reaches it over '{EDGE_NETWORK}' by service name, "
                f"so a host publish widens it for no reason (compose.yaml publishes loopback)"
            )
    if problems:
        return Check("published_bindings", FAIL, "; ".join(problems))
    # OK only when a binding was actually seen and is the right one: "nothing published, and nothing
    # needs to be" is a skip, not an assertion.
    return Check(
        "published_bindings",
        OK if verified else SKIP,
        "; ".join(lines) or "nothing is published",
    )


def _covers(path: str, dest: str) -> bool:
    return path == dest or path.startswith(dest.rstrip("/") + "/")


def check_container_mounts(run: Runner, cfg: Config) -> Check:
    """Does the running container see the paths `.env` names?

    The container analogue of the unit's ReadWritePaths, and it fails the same way when it is wrong:
    the image is read-only, so a state path that is not under a bind mount is a write that fails at
    the first chapter rather than at start-up.
    """
    if not cfg.db_path or not cfg.store_root:
        return Check("container_mounts", SKIP, "ARMARIUM_DB / ARMARIUM_STORE not configured")
    names = _docker_containers(run, SERVICES["worker"])
    if not names:
        return Check("container_mounts", SKIP, "no worker container to inspect")
    code, out = run(["docker", "inspect", "-f", "{{range .Mounts}}{{.Type}}|{{.Source}}|{{.Destination}}\n{{end}}", names[0]])
    if code != 0:
        return Check("container_mounts", SKIP, out[:120])
    binds = []
    for line in out.splitlines():
        parts = line.split("|")
        if len(parts) == 3 and parts[0] == "bind":
            binds.append((parts[1], parts[2]))
    want = {
        "database directory": os.path.dirname(cfg.db_path),
        "object store": cfg.store_root,
        # Unset means the app's default, var/adapters under the (read-only) checkout: not a
        # path any mount can cover, and a write that fails at the first adapter install.
        "adapter registry": cfg.adapter_dir or "var/adapters",
        "cast library": cfg.library_root or "",
    }
    missing = [f"{label} {path}" for label, path in want.items() if path and not any(_covers(path, dest) for _, dest in binds)]
    if missing:
        return Check(
            "container_mounts",
            FAIL,
            f"{names[0]} has no mount covering {'; '.join(missing)}, and the image is read-only: those "
            f"writes fail the first time something is scraped, not at start-up. Mounted: "
            f"{', '.join(f'{src} -> {dest}' for src, dest in binds) or '(nothing)'}",
        )
    return Check("container_mounts", OK, f"{len(want)} state path(s) inside a bind mount")


def check_vm_boot_unit(run: Runner, unit: str = BOOT_UNIT) -> Check:
    """Does the scraper VM come back by itself after the host reboots?"""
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
            f"{unit}.service is masked, so it cannot start at boot: `systemctl unmask {unit}` — and find out who masked it",
        )
    return Check(
        "vm_boot_unit",
        FAIL,
        f"{unit}.service is {word or 'unknown'}: the guest will not start itself after a reboot — `systemctl enable {unit}`",
    )


def check_state_dirs(cfg: Config, *, uid: int | None = None) -> Check:
    if not cfg.db_path or not cfg.store_root:
        return Check("state_ownership", SKIP, "ARMARIUM_DB / ARMARIUM_STORE not configured")
    if uid is None:
        return Check("state_ownership", SKIP, "no container uid to read: the stack is not running, or does not run as a numeric user")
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
            wrong.append(f"{d} is uid {st.st_uid}, not the {uid} the containers run as")
        if st.st_mode & 0o002:
            wrong.append(f"{d} is world-writable")
    if wrong:
        return Check("state_ownership", FAIL if len(wrong) == len(dirs) else WARN, "; ".join(wrong))
    return Check("state_ownership", OK, f"{len(checked)} state path(s) owned by the container's uid {uid}")


def host_checks(
    cfg: Config,
    *,
    run: Runner = shell_runner,
    domain: str = GUEST_DOMAIN,
    network: str = GUEST_NETWORK,
    iface: str = GUEST_IFACE,
) -> list[Check]:
    return [
        check_containers(run),
        check_guest_domain(run, domain),
        check_guest_image_address(cfg, domain=domain),
        check_guest_network(run, network),
        *check_ufw(run, iface=iface, network=network),
        check_vm_egress_rule(run, vm_ip=cfg.vm_ip, iface=iface),
        check_vm_dispatch(run, cfg, iface=iface),
        check_edge_reach(run, cfg),
        check_published_bindings(run, cfg),
        check_container_mounts(run, cfg),
        check_vm_boot_unit(run),
        check_state_dirs(cfg, uid=container_uid(run)),
    ]
