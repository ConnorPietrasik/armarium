"""The guest's ruleset, rendered rather than installed: the proxy carries no policy, so this is the
only thing that says the scraper box may reach the web and not your network."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
NFT = REPO / "deploy" / "guest" / "guest" / "armarium-nftables.sh"

ENV = {
    "ARMARIUM_VM_IP": "192.168.122.91",
    "ARMARIUM_EDGE_SUBNET": "172.17.0.0/16",
    "ARMARIUM_OPS_SUBNET": "192.168.122.0/24",
    "ARMARIUM_EDGE_GATEWAY": "192.168.122.1",
    "ARMARIUM_GUEST_PORT": "8790",
    "ARMARIUM_GUEST_PROXY": "http://127.0.0.1:8888",
    "ARMARIUM_SUBMIT_HOST": "192.168.122.1",
    "ARMARIUM_SUBMIT_PORT": "8791",
    "ARMARIUM_EGRESS_PORTS": "80 443",
}

# the image's two service users do not exist on a dev box, and the script resolves them by name
ID_STUB = """#!/bin/sh
case "$2" in
  armarium-proxy) echo 990 ;;
  armarium) echo 991 ;;
  *) command id "$@" ;;
esac
"""


def render(tmp_path: Path, *, router: str = "", **over: str) -> tuple[str, subprocess.CompletedProcess]:
    stub = tmp_path / "bin"
    stub.mkdir(exist_ok=True)
    id_stub = stub / "id"
    id_stub.write_text(ID_STUB, encoding="utf-8")
    id_stub.chmod(0o755)
    out = tmp_path / "ruleset.nft"
    env_file = tmp_path / "guest.env"
    env_file.write_text(
        "".join(f'{k}="{v}"\n' if " " in str(v) else f"{k}={v}\n" for k, v in {**ENV, **over}.items()),
        encoding="utf-8",
    )
    conf = tmp_path / "router-exception.json"
    if router:
        conf.write_text(router, encoding="utf-8")
    env = {
        **os.environ,
        "PATH": f"{stub}:{os.environ['PATH']}",
        # the script reads the router exception through the app's own digest helper
        "PYTHONPATH": str(REPO),
        "PYTHON": sys.executable,
        # where the image keeps deploy/, so the fallback runs the file the build renders with
        "ARMARIUM_GATEWAY_PY": str(REPO / "deploy" / "guest" / "gateway.py"),
        "ARMARIUM_NFT_ENV": str(env_file),
        "ARMARIUM_NFT_RENDER": str(out),
        "ARMARIUM_ROUTER_EXCEPTION": str(conf),
    }
    proc = subprocess.run(["bash", str(NFT)], capture_output=True, text=True, env=env, timeout=60, check=False)
    return (out.read_text(encoding="utf-8") if out.exists() else ""), proc


def output_chain(ruleset: str) -> list[str]:
    """The output rules in order, comments dropped."""
    return [
        ln.strip()
        for ln in ruleset.splitlines()
        if ln.strip().startswith("add rule") and " armarium output " in ln and not ln.strip().startswith("#")
    ]


PRIVATE = ("10.", "172.16.", "192.168.", "127.", "169.254.")


def test_the_image_ships_with_nothing_that_reopens_your_network(tmp_path):
    """Nothing after the drop accepts a private destination: the proxy's egress is to the web only."""
    ruleset, proc = render(tmp_path)
    assert proc.returncode == 0, proc.stderr
    chain = output_chain(ruleset)
    drop = next(i for i, r in enumerate(chain) if "private_drop" in r)
    for rule in chain[drop:]:
        assert not ("accept" in rule and any(p in rule for p in PRIVATE)), rule


def test_your_own_addresses_are_dropped_before_the_proxy_may_use_them(tmp_path):
    ruleset, _ = render(tmp_path)
    chain = output_chain(ruleset)
    private = next((i for i, r in enumerate(chain) if "private_drop" in r and " drop" in r), None)
    proxy = next((i for i, r in enumerate(chain) if "skuid 990" in r and "accept" in r), None)
    loopback = next((i for i, r in enumerate(chain) if "oifname lo" in r and "accept" in r), None)
    assert private is not None, chain
    assert proxy is not None, chain
    assert private < proxy, "the proxy's egress accept has to come after the drop or the drop never fires"
    assert loopback is not None and loopback < private, "the agent still has to reach the proxy on loopback"


def test_the_drop_covers_the_ranges_a_home_network_and_a_cloud_metadata_port_use(tmp_path):
    ruleset, _ = render(tmp_path)
    line = next(r for r in output_chain(ruleset) if "private_drop" in r)
    for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8", "169.254.0.0/16"):
        assert cidr in line, f"{cidr} is not in the drop: {line}"


def test_the_dev_loop_is_the_one_address_it_may_cross(tmp_path):
    ruleset, proc = render(tmp_path, ARMARIUM_EGRESS_PRIVATE="192.168.122.1/32")
    assert proc.returncode == 0, proc.stderr
    chain = output_chain(ruleset)
    excepted = next((i for i, r in enumerate(chain) if "192.168.122.1/32" in r), None)
    private = next(i for i, r in enumerate(chain) if "private_drop" in r)
    assert excepted is not None and excepted < private, chain
    assert "skuid 990" in chain[excepted], "the exception is the proxy's alone"
    assert "tcp dport { 80,443 }" in chain[excepted], "and on the ports egress is already for"


@pytest.mark.parametrize("bad", ["all of it", "1.2.3.4/99", "10/8", "*", "fd00::/8"])
def test_a_value_that_is_not_a_cidr_is_refused_rather_than_installed(tmp_path, bad):
    _, proc = render(tmp_path, ARMARIUM_EGRESS_PRIVATE=bad)
    assert proc.returncode != 0
    assert "ARMARIUM_EGRESS_PRIVATE" in proc.stderr


@pytest.mark.parametrize(
    ("ops", "gateway"),
    [
        ("192.168.122.0/24", "192.168.122.1"),
        ("10.66.128.0/17", "10.66.128.1"),
    ],
)
def test_the_gateway_is_derived_when_the_env_lost_the_line(tmp_path, ops, gateway):
    """build.sh renders ARMARIUM_EDGE_GATEWAY into guest.env with deploy/guest/gateway.py; a hand-edited
    env may have dropped the line, so the fallback runs that same file rather than a derivation of its
    own that could answer differently."""
    ruleset, proc = render(tmp_path, ARMARIUM_EDGE_GATEWAY="", ARMARIUM_OPS_SUBNET=ops)
    assert proc.returncode == 0, proc.stderr
    for proto in ("udp", "tcp"):
        assert f"ip daddr {gateway} {proto} dport 53" in ruleset, (proc.stderr, ruleset)


@pytest.mark.parametrize("ops", ["192.168.122.5/32", "192.168.122.0", "192.168.122.128/31", "all of it", "1.2.3.4/99"])
def test_a_segment_with_no_gateway_address_is_refused_rather_than_rendered(tmp_path, ops):
    """A /31 or /32 (a bare address parses as one) names no address a gateway can be, and neither
    does a value ipaddress rejects: rendering a DNS rule to the network's own number would install
    a ruleset that resolves nothing, so the script says which knob to set instead."""
    _, proc = render(tmp_path, ARMARIUM_EDGE_GATEWAY="", ARMARIUM_OPS_SUBNET=ops)
    assert proc.returncode != 0
    assert "ARMARIUM_OPS_SUBNET" in proc.stderr and "ARMARIUM_EDGE_GATEWAY" in proc.stderr


@pytest.mark.parametrize("ops", ["192.168.122.128/31", "all of it", "1.2.3.4/99"])
def test_the_helper_says_why_rather_than_only_that_it_failed(tmp_path, ops):
    """The script keeps the helper's reason instead of discarding it: "cannot derive" reads the same
    whether the segment is a /31 or the interpreter is missing, and only one of those is a .env edit."""
    proc = subprocess.run(
        [sys.executable, str(REPO / "deploy" / "guest" / "gateway.py"), ops],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 1 and proc.stdout == "", (proc.returncode, proc.stdout)
    assert "gateway address" in proc.stderr or "not a network" in proc.stderr, proc.stderr


def test_the_helper_is_the_file_the_build_renders_with(tmp_path):
    """One derivation, two callers: if build.sh grows its own, the image's guest.env and the guest's
    fallback can disagree about which address the resolver is."""
    build = (REPO / "deploy" / "guest" / "build.sh").read_text(encoding="utf-8")
    assert "gateway.py" in build, "build.sh does not run the helper it claims to"
    ruleset, proc = render(tmp_path, ARMARIUM_EDGE_GATEWAY="", ARMARIUM_OPS_SUBNET="192.168.122.0/24")
    assert proc.returncode == 0, proc.stderr
    assert "ip daddr 192.168.122.1 udp dport 53" in ruleset, (proc.stderr, ruleset)


def test_build_honours_an_operator_named_gateway_instead_of_deriving_one():
    """`.env.example` tells the operator to set ARMARIUM_EDGE_GATEWAY when the gateway is not the
    first host: build.sh must take it (and check it is inside the segment), not overwrite it with
    the derivation."""
    build = (REPO / "deploy" / "guest" / "build.sh").read_text(encoding="utf-8")
    assert 'if [ -n "${ARMARIUM_EDGE_GATEWAY:-}" ]; then' in build, "build.sh never reads the override"
    assert 'GUEST_GW="$ARMARIUM_EDGE_GATEWAY"' in build, "build.sh does not use the override it reads"
    assert "is not an address inside ARMARIUM_OPS_SUBNET" in build, "an override outside the segment is not checked"


@pytest.mark.skipif(shutil.which("nft") is None, reason="nft is not on this box")
@pytest.mark.parametrize("extra", [{}, {"ARMARIUM_EGRESS_PRIVATE": "192.168.122.1/32"}])
def test_the_rendered_ruleset_is_one_nft_accepts(tmp_path, extra):
    """Only the syntax is checked here: `nft -c` without root stops at the kernel's door, so a name
    it cannot resolve is the next test's job. A set is comma-separated, and a space renders fine."""
    ruleset, _ = render(tmp_path, **extra)
    assert ruleset.strip(), "nothing was rendered"
    path = tmp_path / "check.nft"
    path.write_text(ruleset, encoding="utf-8")
    check = subprocess.run(["nft", "-c", "-f", str(path)], capture_output=True, text=True, timeout=60, check=False)
    assert "syntax error" not in check.stdout + check.stderr, check.stdout + check.stderr


@pytest.mark.parametrize("extra", [{}, {"ARMARIUM_EGRESS_PRIVATE": "192.168.122.1/32"}])
def test_every_named_counter_a_rule_uses_is_declared_in_the_table(tmp_path, extra):
    """`counter name private_drop` in a rule resolves against the table, and an undeclared one is
    rejected at install time — which is a guest with no egress confinement, not a cosmetic error."""
    ruleset, _ = render(tmp_path, **extra)
    declared = set(re.findall(r"^\s*counter (\w+) \{", ruleset, re.M))
    used = set(re.findall(r"counter name (\w+)", ruleset))
    assert used <= declared, f"referenced but never declared: {sorted(used - declared)}"


@pytest.mark.parametrize("extra", [{}, {"ARMARIUM_EGRESS_PRIVATE": "192.168.122.1/32"}])
def test_a_router_on_a_private_address_is_not_dropped_on_its_way_to_the_model(tmp_path, extra):
    """The regression this rule shipped with: a home LLM router lives at 10.x, the drop came first,
    and every agent run died on a connect timeout behind a firewall that looked perfect.

    Both rules are optional and both are usually present at once, so the pair is rendered together:
    two rules interpolated onto one line is a ruleset nft refuses to install."""
    ruleset, proc = render(tmp_path, router=json.dumps({"host": "router.home", "addrs": ["10.0.0.187"], "port": 443}), **extra)
    assert proc.returncode == 0, proc.stderr
    chain = output_chain(ruleset)
    drop = next(i for i, r in enumerate(chain) if "private_drop" in r)
    granted = next((i for i, r in enumerate(chain) if "10.0.0.187" in r and "accept" in r), None)
    assert granted is not None, chain
    assert granted < drop, f"the router exception has to be above the drop: {chain}"
    # the proxy's own egress names no destination and stays under the drop; an exception that names
    # one address is above it by design
    proxy = next((i for i, r in enumerate(chain) if "skuid 990" in r and " ip daddr " not in r), None)
    assert proxy is not None and drop < proxy, f"while the proxy still may not reach it: {chain}"


def test_a_set_of_router_exceptions_renders_one_rule_each(tmp_path):
    """Two providers means two holes; the ruleset must open both, and only those two."""
    ruleset, proc = render(
        tmp_path,
        router=json.dumps(
            {
                "exceptions": [
                    {"host": "router.home", "addrs": ["10.0.0.187"], "port": 443},
                    {"host": "fast.example", "addrs": ["198.51.100.4"], "port": 8443},
                ]
            }
        ),
    )
    assert proc.returncode == 0, proc.stderr
    chain = output_chain(ruleset)
    assert any("10.0.0.187" in r and "tcp dport 443" in r for r in chain), chain
    assert any("198.51.100.4" in r and "tcp dport 8443" in r for r in chain), chain
    assert sum(1 for r in chain if "skuid 991" in r) == 2, chain


def test_the_state_writer_emits_per_exception_router_exceptions():
    """`wait_for_router` confirms one exception in a set from the per-exception
    list; the state file the script writes must carry it, not only the set digest."""
    script = NFT.read_text(encoding="utf-8")
    assert "FIREWALL_ROUTER_EXCEPTIONS" in script, "the parse must hand the exceptions to the state writer"
    assert '"router_exceptions": router_exceptions' in script, "the state file must report every exception"
