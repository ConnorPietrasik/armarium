"""The host half of the doctor: what the app cannot see from inside its own process.

`app.doctor` certifies what a process holding the database can certify — the store is writable, the
adapters are materialised, the guest answers, the router answers. Four things sit outside that, and all
four have made a deployment look healthy while it did nothing:

  * the unit. `is-active armarium` is the only way to know the thing is *running*; `/healthz` proves a
    process exists, and a process with two listeners and a dead queue loop answers it forever.
  * the guest domain. A rebuilt image and a stale registered definition boot into a root that no longer
    exists; `virsh dominfo` says `shut off` and the queue waits on a box that is not there.
  * the host firewall. With UFW at `INPUT DROP` the guest pings the host and every TCP connect to it
    times out, and guest DNS is a packet *to* the host's resolver: a missing `allow ... on virbr0` rule
    looks like a broken site, twice, with the same timeout. `route allow` looks even more right and
    matches nothing, because this traffic is delivered to the host and not forwarded through it.
  * who owns the state. A store root-owned 0700 and a service user that cannot write its own database is
    a service that starts, binds both ports and fails its first job.

Every check here runs a host command, so every one takes a `Runner` and every one says `skip` with a
reason when the tool is missing, the box is not running the thing, or root is needed to read it. A check
that cannot run must not be able to fail a deployment; a check that can run and finds the rule missing
must not be able to pass one.
"""

from __future__ import annotations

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


def _rule_present(lines: list[str], port: int | str, iface: str, proto: str = "") -> bool:
    """A line that allows *something to this port on this interface*, in whichever order ufw prints them.

    Deliberately tolerant of column order and of `53/tcp` versus a bare `53` (which is both protocols),
    because matching one exact printing is how a check starts passing on a box whose output changed shape.
    The question is only ever "is there a rule for this port, on virbr0, for this protocol" — and the
    protocol part is answered honestly: a line for `53/tcp` does not satisfy a query for `53/udp`, which
    is the mistake that leaves guest DNS dead while the rule for it looks present.
    """
    token = re.compile(rf"(?:^|[\s,]){re.escape(str(port))}(?:/(?:{re.escape(proto)}|any))?(?:$|[\s,])")
    for line in lines:
        low = line.lower()
        if "allow in" not in low or iface not in low:
            continue
        if token.search(low.split("allow in", 1)[0].strip()):
            return True
    return False


def check_ufw(
    run: Runner,
    *,
    iface: str = GUEST_IFACE,
    submit_port: int = 0,
    network: str = GUEST_NETWORK,
) -> list[Check]:
    """The two rules the guest needs from the host, checked against what the firewall actually says.

    Guest DNS is a packet *to* the host resolver and the guest's results are a TCP connect *to* the submit
    port; both are delivered to the host, so both need `allow in on <iface>`, never `route allow` (which
    lands in FORWARD, matches nothing, and leaves every fetch to die on its own timeout — two different
    sites failing identically and looking slow is what that mistake looks like from the Operations page).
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
    submit_ok = bool(submit_port) and _rule_present(lines, submit_port, iface, "tcp")
    submit = Check(
        "ufw_submit_port",
        OK if submit_ok else FAIL,
        (
            f"rule present: tcp {where} port {submit_port}"
            if submit_ok
            else f"no rule for the submit port ({submit_port or 'unknown'}) {where}: the guest can reach nothing back"
        ),
    )
    return [*dns, submit]


def check_state_dirs(cfg: Config, *, user: str = SERVICE_USER) -> Check:
    """Can the service user write what it owns? Root-owned state and an unprivileged unit is the pair that
    produces a running service whose every job fails on the first write."""
    if not cfg.db_path or not cfg.store_root:
        return Check("state_ownership", SKIP, "ARMARIUM_DB / ARMARIUM_STORE not configured")
    try:
        uid = pwd.getpwnam(user).pw_uid
    except KeyError:
        return Check(
            "state_ownership", WARN, f"no such user {user!r}: the unit names a user that does not exist here"
        )
    dirs = [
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
    return Check("state_ownership", OK, f"{len(checked)} director(ies) owned by {user}")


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
        check_guest_network(run, network),
        *check_ufw(run, iface=iface, submit_port=cfg.submit_port, network=network),
        check_state_dirs(cfg, user=service_user),
    ]
