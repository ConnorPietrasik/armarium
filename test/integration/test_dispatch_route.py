"""The host's half of the dispatch route: what libvirt's table says, and the rule that opens the flow.

Offline. A stub `nft` on PATH answers with a table captured from a box running libvirt's stock
'default' network, so both the reading and the rule it produces are checked without a firewall being
touched: `deploy/libvirt_route.py` for what the doctor reports, `deploy/dispatch-route.sh` for what
actually gets inserted.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
ROUTE_PY = REPO / "deploy" / "libvirt_route.py"
SCRIPT = REPO / "deploy" / "dispatch-route.sh"
UNIT = REPO / "deploy" / "guest" / "armarium-dispatch-route.service"
TIMER = REPO / "deploy" / "guest" / "armarium-dispatch-route.timer"

#: Captured from a dev box where libvirt's 'default' network is up. The shape that matters is
#: guest_input: it accepts established traffic to the segment and then refuses everything else, which
#: is what kills a container's connect while the host's own succeeds.
TABLE = """table ip libvirt_network {
\tcomment "Managed by libvirt for virtual networks: https://libvirt.org/firewall.html"
\tchain forward {
\t\ttype filter hook forward priority filter; policy accept;
\t\tcounter packets 3644485 bytes 1275445441 jump guest_cross
\t\tcounter packets 3644485 bytes 1275445441 jump guest_input
\t}

\tchain guest_output {
\t\tip saddr 192.168.122.0/24 iif "virbr0" counter packets 1352859 bytes 314129945 accept
\t\tiif "virbr0" counter packets 0 bytes 0 reject
\t}

\tchain guest_input {
\t\toif "virbr0" ip daddr 192.168.122.0/24 ct state established,related counter packets 1334594 accept
\t\toif "virbr0" counter packets 893905 bytes 53634300 reject
\t}

\tchain guest_cross {
\t\tiif "virbr0" oif "virbr0" counter packets 0 bytes 0 accept
\t}

\tchain guest_nat {
\t\ttype nat hook postrouting priority srcnat; policy accept;
\t\tmeta l4proto tcp ip saddr 192.168.122.0/24 ip daddr != 192.168.122.0/24 counter masquerade
\t}
}
"""

#: The same table with deploy/dispatch-route.sh's rule already in it, at the head of the chain.
OPEN = TABLE.replace(
    "\tchain guest_input {\n",
    '\tchain guest_input {\n\t\toif "virbr0" ip daddr 192.168.122.91 tcp dport 8790 ct state new counter accept\n',
)

# The route the script reads the bridge out of, in `ip -o -4 route get` shape. On-link: no `via`.
ROUTE_GET = "192.168.122.91 dev virbr0 src 192.168.122.1 uid 0\n"
# What the same lookup answers when the bridge is down: the default route, through a gateway.
ROUTE_VIA = "192.168.122.91 via 10.0.0.1 dev wlan0 src 10.0.0.139 uid 0\n"


def _stub(tmp_path: Path, table: str, *, nft_ok: bool = True, nft_stderr: str = "", route_get: str = ROUTE_GET) -> tuple[Path, Path]:
    """A PATH whose `nft` prints *table* (or fails like one without root) and whose `ip` knows the route."""
    stub = tmp_path / "bin"
    stub.mkdir(exist_ok=True)
    nft = stub / "nft"
    if nft_ok:
        body = f"printf %s '{table}'\n"
    else:
        body = (f"printf %s '{nft_stderr}' >&2\n" if nft_stderr else "") + "exit 1\n"
    nft.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    nft.chmod(0o755)
    ip = stub / "ip"
    ip.write_text("#!/bin/sh\ncat <<'EOF'\n" + route_get + "EOF\n", encoding="utf-8")
    ip.chmod(0o755)
    env_file = tmp_path / "guest.env"
    env_file.write_text("ARMARIUM_VM_IP=192.168.122.91\nARMARIUM_GUEST_PORT=8790\n", encoding="utf-8")
    return stub, env_file


def _run(tmp_path: Path, *args: str, table: str = TABLE, nft_ok: bool = True, nft_stderr: str = "") -> subprocess.CompletedProcess:
    stub, env_file = _stub(tmp_path, table, nft_ok=nft_ok, nft_stderr=nft_stderr)
    env = {
        **os.environ,
        "PATH": f"{stub}:{os.environ['PATH']}",
        "ARMARIUM_ENV_FILE": str(env_file),
        "PYTHONPATH": str(REPO),
    }
    return subprocess.run([sys.executable, str(ROUTE_PY), *args], capture_output=True, text=True, env=env, timeout=60, check=False)


def test_a_stock_table_reads_as_a_refusal_in_the_chain_that_refuses(tmp_path):
    """The chain is read out of the table, not assumed: libvirt has named it differently before."""
    out = _run(tmp_path, "virbr0", "192.168.122.91", "8790")
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "missing\tguest_input", out.stdout


def test_a_flow_libvirt_already_accepts_is_not_reported_as_blocked(tmp_path):
    out = _run(tmp_path, "virbr0", "192.168.122.91", "8790", table=OPEN)
    assert out.stdout.strip() == "open\tguest_input", out.stdout


def test_a_bridge_the_table_says_nothing_about_is_not_a_refusal(tmp_path):
    out = _run(tmp_path, "br-other", "192.168.122.91", "8790")
    assert out.stdout.rstrip("\n") == "none\t", out.stdout


def test_a_neighbouring_address_is_not_this_one(tmp_path):
    """`ip daddr 192.168.122.9` must not read as the accept for 192.168.122.91, or the doctor clears a
    flow that is still shut."""
    near = TABLE.replace("ip daddr 192.168.122.0/24 ct state established", "ip daddr 192.168.122.9 ct state established")
    assert _run(tmp_path, "virbr0", "192.168.122.91", "8790", table=near).stdout.strip() == "missing\tguest_input"


def test_an_accept_for_another_port_does_not_open_the_dispatch_flow(tmp_path):
    """The port is part of the flow: an accept for ssh is not an accept for dispatch."""
    other = TABLE.replace(
        "\tchain guest_input {\n",
        '\tchain guest_input {\n\t\toif "virbr0" ip daddr 192.168.122.91 tcp dport 22 ct state new counter accept\n',
    )
    assert _run(tmp_path, "virbr0", "192.168.122.91", "8790", table=other).stdout.strip() == "missing\tguest_input"


def test_an_accept_behind_the_reject_is_a_dead_rule(tmp_path):
    """Rule order decides: an accept sitting behind the reject never matches a packet."""
    behind = TABLE.replace(
        '\t\toif "virbr0" counter packets 893905 bytes 53634300 reject\n',
        '\t\toif "virbr0" counter packets 893905 bytes 53634300 reject\n'
        '\t\toif "virbr0" ip daddr 192.168.122.91 tcp dport 8790 ct state new counter accept\n',
    )
    assert _run(tmp_path, "virbr0", "192.168.122.91", "8790", table=behind).stdout.strip() == "missing\tguest_input"


def test_an_accept_for_established_traffic_only_does_not_open_a_new_connection(tmp_path):
    established = TABLE.replace(
        "\tchain guest_input {\n",
        '\tchain guest_input {\n\t\toif "virbr0" ip daddr 192.168.122.91 tcp dport 8790 ct state established,related counter accept\n',
    )
    assert _run(tmp_path, "virbr0", "192.168.122.91", "8790", table=established).stdout.strip() == "missing\tguest_input"


@pytest.mark.parametrize(
    "accept",
    [
        'oif "virbr0" ip daddr 192.168.122.0/24 tcp dport 8790 ct state new counter accept',
        "ip daddr 192.168.122.91 tcp dport 8790 ct state new counter accept",
        'oif "virbr0" ip daddr 192.168.122.91 tcp dport { 22, 8790 } ct state new counter accept',
    ],
)
def test_a_subnet_or_unrestricted_accept_for_this_flow_is_open(tmp_path, accept):
    table = TABLE.replace("\tchain guest_input {\n", f"\tchain guest_input {{\n\t\t{accept}\n")
    assert _run(tmp_path, "virbr0", "192.168.122.91", "8790", table=table).stdout.strip() == "open\tguest_input"


def test_a_table_that_cannot_be_read_is_not_a_verdict(tmp_path):
    """No root, no table: the caller has to be able to tell "shut" from "cannot look"."""
    out = _run(tmp_path, "virbr0", "192.168.122.91", "8790", nft_ok=False)
    assert out.stdout.rstrip("\n") == "unreadable\t", out.stdout


def test_a_missing_table_is_absent_not_unreadable(tmp_path):
    """A table that does not exist is a different fact from one that needs root: the doctor must not
    send the operator to run the remedy with sudo when there is no table to open."""
    out = _run(tmp_path, "virbr0", "192.168.122.91", "8790", nft_ok=False, nft_stderr="Error: No such file or directory")
    assert out.stdout.rstrip("\n") == "absent\t", out.stdout


def test_the_script_inserts_exactly_the_rule_the_doctor_asked_for(tmp_path):
    """Idempotent by reading first: what runs is one insert into the chain that refuses, and nothing
    else touches the firewall."""
    out = subprocess.run(
        ["bash", str(SCRIPT), "--dry-run"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env={
            **os.environ,
            "PATH": f"{_stub(tmp_path, TABLE)[0]}:{os.environ['PATH']}",
            "ARMARIUM_ENV_FILE": str(_stub(tmp_path, TABLE)[1]),
        },
    )
    assert out.returncode == 0, out.stderr
    assert "nft insert rule ip libvirt_network guest_input oif virbr0 ip daddr 192.168.122.91" in out.stdout, out.stdout
    assert "tcp dport 8790" in out.stdout, out.stdout


def test_the_script_leaves_a_flow_that_is_already_open_alone(tmp_path):
    stub, env_file = _stub(tmp_path, OPEN)
    out = subprocess.run(
        ["bash", str(SCRIPT), "--dry-run"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env={**os.environ, "PATH": f"{stub}:{os.environ['PATH']}", "ARMARIUM_ENV_FILE": str(env_file)},
    )
    assert out.returncode == 0, out.stderr
    assert "insert" not in out.stdout, out.stdout


def test_the_script_says_so_rather_than_inserting_blind_when_it_cannot_read(tmp_path):
    stub, env_file = _stub(tmp_path, TABLE, nft_ok=False)
    out = subprocess.run(
        ["bash", str(SCRIPT)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env={**os.environ, "PATH": f"{stub}:{os.environ['PATH']}", "ARMARIUM_ENV_FILE": str(env_file)},
    )
    assert out.returncode != 0 and "insert" not in out.stdout, (out.returncode, out.stdout, out.stderr)


def test_a_route_through_a_gateway_is_a_down_bridge_not_nothing_to_open(tmp_path):
    """`ip route get` answering via the default gateway means the bridge is down: reading the table
    for that device would claim nothing to open on a box where nothing works."""
    stub, env_file = _stub(tmp_path, TABLE, route_get=ROUTE_VIA)
    out = subprocess.run(
        ["bash", str(SCRIPT), "--dry-run"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env={**os.environ, "PATH": f"{stub}:{os.environ['PATH']}", "ARMARIUM_ENV_FILE": str(env_file)},
    )
    assert out.returncode != 0 and "insert" not in out.stdout, (out.returncode, out.stdout, out.stderr)
    assert "no direct route" in out.stderr, out.stderr


def test_an_explicit_env_wins_over_the_environment(tmp_path):
    """--env is the flag setup.sh passes; the environment must not silently override it."""
    stub, _ = _stub(tmp_path, TABLE)
    env_var = tmp_path / "env-var.env"
    env_var.write_text("ARMARIUM_VM_IP=192.168.122.99\nARMARIUM_GUEST_PORT=8790\n", encoding="utf-8")
    out = subprocess.run(
        ["bash", str(SCRIPT), "--dry-run", "--env", str(_stub(tmp_path, TABLE)[1])],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env={**os.environ, "PATH": f"{stub}:{os.environ['PATH']}", "ARMARIUM_ENV_FILE": str(env_var)},
    )
    assert out.returncode == 0, out.stderr
    assert "192.168.122.91" in out.stdout and "192.168.122.99" not in out.stdout, out.stdout


def _stateful_stub(tmp_path: Path) -> tuple[Path, Path]:
    """An `nft` that remembers the insert: `list` answers the stock table until one lands, then OPEN."""
    stub = tmp_path / "bin"
    stub.mkdir(exist_ok=True)
    nft = stub / "nft"
    nft.write_text(
        "#!/bin/sh\n"
        'dir="$(dirname "$0")"\n'
        'case "$1" in\n'
        '  insert) touch "$dir/.inserted"; echo "$*" >> "$dir/.inserted.log"; exit 0 ;;\n'
        f"  list) if [ -f \"$dir/.inserted\" ]; then printf %s '{OPEN}'; else printf %s '{TABLE}'; fi ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    nft.chmod(0o755)
    ip = stub / "ip"
    ip.write_text("#!/bin/sh\ncat <<'EOF'\n" + ROUTE_GET + "EOF\n", encoding="utf-8")
    ip.chmod(0o755)
    env_file = tmp_path / "guest.env"
    env_file.write_text("ARMARIUM_VM_IP=192.168.122.91\nARMARIUM_GUEST_PORT=8790\n", encoding="utf-8")
    return stub, env_file


def test_the_script_inserts_once_and_then_reads_its_own_rule_as_open(tmp_path):
    stub, env_file = _stateful_stub(tmp_path)
    env = {**os.environ, "PATH": f"{stub}:{os.environ['PATH']}", "ARMARIUM_ENV_FILE": str(env_file)}
    first = subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True, timeout=60, check=False, env=env)
    assert first.returncode == 0, first.stderr
    log = (stub / ".inserted.log").read_text(encoding="utf-8")
    assert "insert rule ip libvirt_network guest_input" in log and "tcp dport 8790" in log, log
    second = subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True, timeout=60, check=False, env=env)
    assert second.returncode == 0 and "already open" in second.stdout, (second.returncode, second.stdout, second.stderr)
    assert len((stub / ".inserted.log").read_text(encoding="utf-8").splitlines()) == 1, "the second run inserted again"


@pytest.mark.parametrize("args", [("virbr0",), ("virbr0", "192.168.122.91")])
def test_a_half_spoken_question_gets_the_usage_back(tmp_path, args):
    out = _run(tmp_path, *args)
    assert out.returncode == 2 and "usage" in out.stderr, (out.returncode, out.stderr)


def test_the_remedy_is_installed_and_re_applied_and_not_a_line_in_a_runbook():
    """The finding this exists for was a check that failed by design. A rule nobody installs is the same
    failure with an extra step, so the unit, the script it runs and the script that installs it all have
    to name each other."""
    unit = UNIT.read_text(encoding="utf-8")
    started = next((ln for ln in unit.splitlines() if ln.startswith("ExecStart=")), "")
    assert "dispatch-route.sh" in started, unit
    assert "@REPO@" in started, "the unit is a template: setup.sh renders it for the checkout it installs from"
    assert "RemainAfterExit" not in unit, "a unit that stays active cannot be re-run by its timer"
    assert "Restart=on-failure" in unit, "a boot-time run before the bridge is up must retry, not die once"
    assert SCRIPT.is_file() and os.access(SCRIPT, os.X_OK), "the script the unit runs is not shipped executable"
    assert "After=libvirtd.service" in unit, "libvirt rewrites the table after this unit, and the rule is gone"
    timer = TIMER.read_text(encoding="utf-8")
    assert "Unit=armarium-dispatch-route.service" in timer and "OnUnitActiveSec" in timer, (
        "no timer re-applies the rule after a network restart"
    )
    setup = (REPO / "deploy" / "setup.sh").read_text(encoding="utf-8")
    assert "armarium-dispatch-route.service" in setup, "setup.sh does not install the unit"
    assert "armarium-dispatch-route.timer" in setup, "setup.sh does not install the timer"
    assert "systemctl enable armarium-dispatch-route armarium-dispatch-route.timer" in setup, "and the rule would be gone at the next boot"
    assert "if [ -f /etc/systemd/system/armarium-dispatch-route.service ]" not in setup, "a stale or disabled unit must not survive setup"
    assert "dispatch-route.sh" in setup, "setup.sh applies the rule once rather than leaving it to the boot"
