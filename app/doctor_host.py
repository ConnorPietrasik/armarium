"""The host half of the doctor: what the app cannot see from inside its own process."""

from __future__ import annotations

import json
import os
import pwd
import re
import subprocess
from collections.abc import Callable, Sequence

from app.doctor import FAIL, OK, SKIP, WARN, Check
from app.env import Config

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

UNIT = "armarium"
# One unit template, one instance per process: the panel, the machine listener and the loops.
ROLES = ("ui", "submit", "worker")
GUEST_DOMAIN = "armarium-guest"
GUEST_NETWORK = "default"
GUEST_IFACE = "virbr0"
SERVICE_USER = "armarium"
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
    """Every instance of the unit installed and running. One dead role is a failed check."""
    lines: list[str] = []
    worst = OK
    for role in ROLES:
        name = f"{unit}@{role}"
        code, out = run(["systemctl", "list-unit-files", f"{name}.service", "--no-legend", "--no-pager"])
        if code == -1:
            return Check("systemd_unit", SKIP, out)
        if not out.strip():
            return Check("systemd_unit", FAIL, f"{name}.service is not installed: run deploy/setup.sh")
        code, state = run(["systemctl", "is-active", name])
        word = state.splitlines()[0].strip() if state else ""
        if word == "active":
            code, since = run(["systemctl", "show", name, "--property=ExecMainStartTimestamp", "--value"])
            lines.append(f"{role} active" + (f" ({since.strip()})" if code == 0 and since.strip() else ""))
            continue
        if word == "failed":
            worst = FAIL
            lines.append(f"{role} failed — read `journalctl -u {name} -n 50`")
        else:
            worst = WARN if worst != FAIL else FAIL
            lines.append(f"{role} is {word or 'unknown'}")
    return Check("systemd_unit", worst, "; ".join(lines))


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
            f"`virsh dominfo {domain}` has no such domain: virsh define deploy/guest/domain.xml "
            "(after a rebuild, undefine the stale definition first)",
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
    want = re.compile(rf"(^|[\s,]){re.escape(ip)}([\s,]|$)")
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
        return Check("vm_egress_rule", OK, f"route rule present for {vm_ip}/32")
    return Check(
        "vm_egress_rule",
        FAIL,
        f"nothing lets {vm_ip} out: the host forwards nothing and no `ALLOW FWD` rule names it, so every "
        f"site the guest asks times out. sudo ufw route allow from {vm_ip}/32 comment 'armarium VM egress' "
        f"— and if that rule is already there and nothing changes, the policy is what wins it: "
        f"sudo ufw default allow routed (deploy/setup.sh adds the rule; prove it from inside the guest with curl, not here)",
    )


def check_ufw(
    run: Runner,
    *,
    iface: str = GUEST_IFACE,
    submit_port: int = 0,
    network: str = GUEST_NETWORK,
    submit_dest: str = "",
) -> list[Check]:
    """The two rules the guest needs *from the host*, checked against what the firewall actually says."""
    code, out = run(["ufw", "status"])
    if code == -1:
        return [Check("ufw_guest_dns", SKIP, out), Check("ufw_submit_port", SKIP, out)]
    if "status: inactive" in out.lower():
        return [
            Check(
                "ufw_guest_dns",
                WARN,
                "ufw is inactive: nothing is filtering, and the rules deploy/setup.sh adds assume it is",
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


EDGE_NETWORK = "edge"


def _edge_subnet(run: Runner, cfg: Config, *, network: str = EDGE_NETWORK) -> tuple[str, str]:
    """Where the edge's packets come from, and which record said so."""
    code, out = run(["docker", "network", "inspect", network, "-f", "{{(index .IPAM.Config 0).Subnet}}"])
    got = (out or "").strip().splitlines()[0].strip() if (out or "").strip() else ""
    if code == 0 and re.fullmatch(r"(?:\d{1,3}\.){3}\d{1,3}/\d{1,2}", got):
        return got, f"the live '{network}' network"
    return (cfg.edge_subnet or "").strip(), "ARMARIUM_EDGE_SUBNET"


def check_ui_edge_rule(run: Runner, cfg: Config, *, network: str = EDGE_NETWORK, proto: str = "tcp") -> Check:
    """Can Traefik's container actually reach the app? The rule the panel needed for its own API."""
    bind = (cfg.bind or "").strip()
    port = cfg.port
    if not bind or bind.startswith("127.") or bind in ("localhost", "::1"):
        return Check(
            "ui_edge_rule",
            SKIP,
            f"the app binds {bind or '(unset)'}, so nothing off this host can reach the UI at all — that is "
            "the unrouted state before the panel's Traefik route is merged, and the reason a merged route 502s here is the bind, "
            "not the firewall (`traefik_routes` and `submit_address` are the checks that say so)",
        )
    code, out = run(["ufw", "status"])
    if code == -1:
        return Check("ui_edge_rule", SKIP, out)
    low = out.lower()
    if "status: inactive" in low:
        return Check("ui_edge_rule", WARN, "ufw is inactive: nothing is filtering, and the UI rule assumes it is")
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
        found = _rule_present(lines, port, proto=proto, src=subnet)
        scoped = " (it names no destination, so it admits this port on every address this host has)"
    if found:
        return Check(
            "ui_edge_rule",
            OK,
            f"the edge may reach the UI: {proto} {where}port {port} from {subnet} ({whence}){scoped}",
        )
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
        "(deploy/setup.sh adds this one; prove it from inside an edge container, not from the host)",
    )


def check_unit_state_paths(run: Runner, cfg: Config, *, unit: str = UNIT) -> Check:
    """Does the installed unit actually grant write access to the paths `.env` names?"""
    template = f"{unit}@"  # the drop-in is per template; the loops are the process that writes most
    unit = f"{template}worker"
    dropin = f"{template}.service.d"
    code, state = run(["systemctl", "is-active", unit])
    if code == -1:
        return Check("unit_state_paths", SKIP, state)
    if state.splitlines()[:1] != ["active"]:
        return Check("unit_state_paths", SKIP, f"{unit}.service is {state or 'unknown'}: nothing to read")
    code, out = run(["systemctl", "show", unit, "--property=ReadWritePaths", "--property=ProtectSystem"])
    if code != 0:
        return Check("unit_state_paths", SKIP, f"systemctl could not read {unit}.service: {out[:120]}")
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
            f"re-run deploy/setup.sh, which regenerates /etc/systemd/system/{dropin}/state.conf from .env",
        )
    return Check("unit_state_paths", OK, f"{len(want)} state path(s) granted by {dropin}")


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


def check_state_dirs(cfg: Config, *, user: str = SERVICE_USER) -> Check:
    if not cfg.db_path or not cfg.store_root:
        return Check("state_ownership", SKIP, "ARMARIUM_DB / ARMARIUM_STORE not configured")
    try:
        uid = pwd.getpwnam(user).pw_uid
    except KeyError:
        return Check("state_ownership", WARN, f"no such user {user!r}: the unit names a user that does not exist here")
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
    return [
        check_systemd_unit(run, unit),
        check_guest_domain(run, domain),
        check_guest_image_address(cfg, domain=domain),
        check_guest_network(run, network),
        *check_ufw(
            run,
            iface=iface,
            submit_port=cfg.submit_port,
            network=network,
            submit_dest=cfg.submit_url()[0].split("://", 1)[-1].rsplit(":", 1)[0],
        ),
        check_vm_egress_rule(run, vm_ip=cfg.vm_ip, iface=iface),
        check_ui_edge_rule(run, cfg),
        check_unit_state_paths(run, cfg, unit=unit),
        check_vm_boot_unit(run),
        check_state_dirs(cfg, user=service_user),
    ]
