"""The host checks, answered by a stub instead of by a server."""

from __future__ import annotations

import dataclasses
import json
import os
import socket
import subprocess
import sys

import pytest

from app.doctor import check_disk
from app.doctor import check_worker as doctor_check_worker
from app.doctor_host import (
    _DISPATCH_PROBE,
    _PROBE_MARKER,
    SERVICES,
    _fwd_rule_present,
    _rule_present,
    _tcp_open,
    _virsh_ip,
    check_container_mounts,
    check_containers,
    check_edge_reach,
    check_guest_domain,
    check_guest_image_address,
    check_guest_network,
    check_published_bindings,
    check_state_dirs,
    check_ufw,
    check_vm_boot_unit,
    check_vm_dispatch,
    check_vm_egress_rule,
    container_uid,
    host_checks,
    shell_runner,
)
from app.env import Config

#: ── captured, 2026-12-09, from a box where the guest is working ─────────────────────────
UFW_PLAIN_STATUS = """Status: active

To                         Action      From
--                         ------      ----
KDE Connect                ALLOW       Anywhere
192.168.122.1 8791/tcp on virbr0 ALLOW       192.168.122.0/24           # armarium: scraper VM submits chapters
192.168.122.1 8931/tcp on virbr0 ALLOW       192.168.122.0/24           # armarium lab: fixture site for the guest
192.168.122.1 53/udp on virbr0 ALLOW       Anywhere                   # armarium: guest DNS through the host resolver
192.168.122.1 53/tcp on virbr0 ALLOW       Anywhere                   # armarium: guest DNS through the host resolver
KDE Connect (v6)           ALLOW       Anywhere (v6)

Anywhere                   ALLOW FWD   Anywhere on virbr0         # armarium lab: NAT egress for the scraper VM
192.168.122.1 53           ALLOW FWD   Anywhere on virbr0         # armarium lab: guest DNS through the host resolver
"""

UFW_VERBOSE_STATUS = """Status: active
Logging: on (low)
Default: deny (incoming), allow (outgoing), allow (routed)
New profiles: skip

To                         Action      From
--                         ------      ----
1714:1764/udp (KDE Connect) ALLOW IN    Anywhere
192.168.122.1 8791/tcp on virbr0 ALLOW IN    192.168.122.0/24           # armarium: scraper VM submits chapters
192.168.122.1 8931/tcp on virbr0 ALLOW IN    192.168.122.0/24           # armarium lab: fixture site for the guest
192.168.122.1 53/udp on virbr0 ALLOW IN    Anywhere                   # armarium: guest DNS through the host resolver
192.168.122.1 53/tcp on virbr0 ALLOW IN    Anywhere                   # armarium: guest DNS through the host resolver
Anywhere                   ALLOW FWD   Anywhere on virbr0         # armarium lab: NAT egress for the scraper VM
"""

UFW_ROUTE_ALLOW_ONLY = """Status: active

To                         Action      From
--                         ------      ----
192.168.122.1 53           ALLOW FWD   Anywhere on virbr0         # armarium: guest DNS
192.168.122.1 8791         ALLOW FWD   192.168.122.0/24 on virbr0 # armarium: submits home
"""

UFW_WITH_RULES = """Status: active

To                         Action      From
--                         ------      ----
53/udp on 192.168.122.1 on virbr0  ALLOW IN    192.168.122.0/24
53/tcp on 192.168.122.1 on virbr0  ALLOW IN    192.168.122.0/24
8791/tcp on 192.168.122.1 on virbr0 ALLOW IN   192.168.122.0/24
"""

UFW_BARE_PORT_RULES = """Status: active

To                         Action      From
--                         ------      ----
53 on virbr0             ALLOW IN    192.168.122.0/24
8791 on virbr0           ALLOW IN    192.168.122.0/24
"""

UFW_HALF_A_RULE = """Status: active

To                         Action      From
--                         ------      ----
53/tcp                   ALLOW IN    192.168.122.0/24
53/udp on virbr0         ALLOW IN    10.0.0.0/8
"""

UFW_WITHOUT_RULES = """Status: active

To                         Action      From
--                         ------      ----
22/tcp                     ALLOW IN    any
"""

UFW_EDGE_RULE = """Status: active

To                         Action      From
--                         ------      ----
8790/tcp                   ALLOW       172.18.0.0/16                # armarium UI from the edge network
8791/tcp on virbr0         ALLOW IN    192.168.122.0/24             # armarium: submits home
"""

UFW_EDGE_RULE_STALE = """Status: active

To                         Action      From
--                         ------      ----
8790/tcp                   ALLOW       172.17.0.0/16                # armarium UI from the edge network
"""

UFW_EDGE_RULE_WIDE = """Status: active

To                         Action      From
--                         ------      ----
8790/tcp                   ALLOW IN    Anywhere                     # armarium UI
"""

NET_XML = "<network><ip address='192.168.122.1' netmask='255.255.255.0'><dhcp/></ip></network>"


def stub(**answers):
    """A runner from `argv joined -> (code, out)`, defaulting to "the tool is not installed"."""

    def run(argv):
        key = " ".join(argv)
        for pattern, value in answers.items():
            if pattern in key:
                return value
        return (-1, f"{argv[0]} is not installed here")

    return run


# --- the containers ----------------------------------------------------------------


def test_a_missing_container_is_a_failure_not_a_skip():
    """No container at all is exactly the deployment that translates nothing, so it may not pass."""
    c = check_containers(stub(**{"docker info": (0, "29.10.1")}))
    assert c.state == "fail" and "docker compose up" in c.detail


def test_an_unhealthy_container_fails_and_a_starting_one_only_warns():
    healthy = {
        "docker ps -a": (0, "armarium-armarium-ui-1"),
        "docker inspect": (0, "running|healthy|unless-stopped|0"),
    }
    assert check_containers(stub(**healthy)).state == "ok"
    unhealthy = dict(healthy, **{"docker inspect": (0, "running|unhealthy|unless-stopped|0")})
    c = check_containers(stub(**unhealthy))
    assert c.state == "fail" and "State.Health.Log" in c.detail
    starting = dict(healthy, **{"docker inspect": (0, "running|starting|unless-stopped|0")})
    assert check_containers(stub(**starting)).state == "warn"
    crashed = dict(healthy, **{"docker inspect": (0, "exited|none|unless-stopped|1")})
    c = check_containers(stub(**crashed))
    assert c.state == "fail" and "docker logs" in c.detail


def test_a_cleanly_stopped_container_warns_but_a_crashed_one_fails():
    """The old unit check read `failed` and `inactive` the same way: a planned stop is not a
    broken deployment, a non-zero exit is."""
    healthy = {"docker ps -a": (0, "armarium-armarium-ui-1")}
    stopped = dict(healthy, **{"docker inspect": (0, "exited|none|unless-stopped|0")})
    c = check_containers(stub(**stopped))
    assert c.state == "warn" and "docker compose up -d" in c.detail, c.detail


def test_one_dead_role_is_a_failed_check_even_when_another_is_only_starting():
    """The severity is the worst of the roles, not the last one read."""

    def run(argv):
        cmd = " ".join(argv)
        if "docker ps -a" in cmd:
            service = next(a.split("=", 2)[-1] for a in argv if "com.docker.compose.service=" in a)
            return (
                0,
                {
                    "armarium-ui": "armarium-armarium-ui-1",
                    "armarium-submit": "armarium-armarium-submit-1",
                    "armarium-worker": "armarium-armarium-worker-1",
                }.get(service, ""),
            )
        if "docker inspect" in cmd:
            return (
                0,
                {
                    "armarium-armarium-ui-1": "exited|none|unless-stopped|1",
                    "armarium-armarium-submit-1": "running|starting|unless-stopped|0",
                    "armarium-armarium-worker-1": "running|healthy|unless-stopped|0",
                }.get(argv[-1], "running|healthy|unless-stopped|0"),
            )
        return (-1, "absent")

    c = check_containers(run)
    assert c.state == "fail", c.detail
    assert "ui is exited" in c.detail and "submit is running, health starting" in c.detail


def test_the_running_container_is_the_one_inspected_when_a_recreate_window_has_two():
    """Both the old (stopped) and the new (starting) container match the label filter at once;
    callers must get the live one, not whichever docker listed first."""
    from app.doctor_host import _docker_containers

    def run(argv):
        assert "--format" in argv
        return (
            0,
            "armarium-armarium-ui-1\texited\t2026-06-12 09:00:00 +0000 UTC\n"
            "armarium-armarium-ui-2\trunning\t2026-06-12 09:05:00 +0000 UTC\n",
        )

    assert _docker_containers(run, "armarium-ui") == ["armarium-armarium-ui-2", "armarium-armarium-ui-1"]

    def only_stopped(argv):
        return (0, "old-1\texited\t2026-06-12 09:00:00 +0000 UTC")

    assert _docker_containers(only_stopped, "armarium-ui") == ["old-1"], "a stopped container is still reportable"


def test_a_container_with_no_healthcheck_warns_because_nothing_would_notice():
    """The panel counts a healthcheck-less container as healthy, so silence is not evidence."""
    run = stub(
        **{
            "docker ps -a": (0, "armarium-armarium-worker-1"),
            "docker inspect": (0, "running|none|unless-stopped|0"),
        }
    )
    c = check_containers(run)
    assert c.state == "warn" and "healthcheck" in c.detail


def test_no_docker_at_all_is_a_skip():
    """A laptop with no daemon is not a failed deployment, but a box with docker and no container is."""
    assert check_containers(stub()).state == "skip", "a laptop has no docker"
    stopped = stub(**{"docker info": (1, "Cannot connect to the Docker daemon")})
    assert check_containers(stopped).state == "skip", "a stopped daemon is not a failed deployment either"


# --- the guest and its network -----------------------------------------------


def test_a_running_domain_is_ok_and_a_stopped_one_only_warns():
    assert check_guest_domain(stub(**{"dominfo": (0, "Id: 7\nState:           running")})).state == "ok"
    assert check_guest_domain(stub(**{"dominfo": (0, "State:           shut off")})).state == "warn"
    c = check_guest_domain(stub(**{"dominfo": (1, "error: failed to get domain 'x'")}))
    assert c.state == "fail" and "domain.xml" in c.detail


def test_a_session_uri_that_cannot_see_the_system_guest_is_a_skip():
    c = check_guest_domain(stub(**{"dominfo": (1, "error: failed to connect to the hypervisor: authentication failed")}))
    assert c.state == "skip" and "sudo" in c.detail


def test_the_baked_guest_address_is_compared_with_the_one_the_app_dials(tmp_path):
    images = tmp_path / "deploy" / "guest" / "images"
    images.mkdir(parents=True)
    manifest = images / "manifest.json"
    manifest.write_text(json.dumps({"image_version": "0.2.7", "guest": {"addr": "192.168.122.50"}}))
    cfg = Config(vm_ip="192.168.122.50", repo_env=str(tmp_path / ".env"))

    ok = check_guest_image_address(cfg)
    assert ok.state == "ok" and "192.168.122.50" in ok.detail

    moved = check_guest_image_address(Config(vm_ip="192.168.122.90", repo_env=str(tmp_path / ".env")))
    assert moved.state == "fail", "a guest that owns no address the app dials is not a warning"
    assert "192.168.122.50" in moved.detail and "192.168.122.90" in moved.detail

    manifest.write_text(json.dumps({"image_version": "0.2.6"}))
    assert check_guest_image_address(cfg).state == "skip", "an image older than this field"
    assert check_guest_image_address(Config(vm_ip="")).state == "skip"
    away = Config(vm_ip="192.168.122.50", repo_env=str(tmp_path / "nope" / ".env"))
    assert check_guest_image_address(away).state == "skip", "a laptop that never built an image"


def test_the_network_must_be_active_and_autostarted():
    net = stub(
        **{
            "net-info": (0, "Name:           default\nActive:         yes\nAutostart:      yes"),
            "net-dumpxml": (0, NET_XML),
        }
    )
    c = check_guest_network(net)
    assert c.state == "ok" and "192.168.122.1" in c.detail, "the host address is read from libvirt, not from code"
    off = stub(**{"net-info": (0, "Name: default\nActive: no\nAutostart: no"), "net-dumpxml": (0, NET_XML)})
    assert check_guest_network(off).state == "fail"
    noself = stub(**{"net-info": (0, "Name: default\nActive: yes\nAutostart: no"), "net-dumpxml": (0, NET_XML)})
    assert check_guest_network(noself).state == "warn", "a reboot without autostart strands the guest"


def test_the_ip_regex_survives_both_quote_styles():
    single = stub(**{"net-dumpxml": (0, NET_XML)})
    double = stub(**{"net-dumpxml": (0, NET_XML.replace("'", '"'))})
    assert (
        _virsh_ip(single, "default")
        == _virsh_ip(double, "default")
        == (
            "192.168.122.1",
            "255.255.255.0",
        )
    )


# --- the firewall ------------------------------------------------------------


def test_both_ufw_printings_are_recognised():
    for shape in (UFW_WITH_RULES, UFW_BARE_PORT_RULES):
        run = stub(**{"ufw status": (0, shape), "net-dumpxml": (0, NET_XML)})
        checks = check_ufw(run)
        assert [c.state for c in checks] == ["ok", "ok"], [c.detail for c in checks]


def test_a_missing_dns_rule_fails_and_names_the_interface():
    run = stub(**{"ufw status": (0, UFW_WITHOUT_RULES), "net-dumpxml": (0, NET_XML)})
    dns = check_ufw(run)
    assert [c.state for c in dns] == ["fail", "fail"] and all("virbr0" in c.detail for c in dns)


def test_a_rule_on_the_wrong_interface_or_the_wrong_protocol_is_no_rule():
    run = stub(**{"ufw status": (0, UFW_HALF_A_RULE), "net-dumpxml": (0, NET_XML)})
    tcp, udp = check_ufw(run)
    assert tcp.state == "fail", "53/tcp with no `on virbr0` is a rule for traffic that never arrives this way"
    assert udp.state == "ok"


def test_an_inactive_firewall_and_an_unreadable_one_are_not_failures():
    off = stub(**{"ufw status": (0, "Status: inactive")})
    assert [c.state for c in check_ufw(off)] == ["warn"]
    root = stub(**{"ufw status": (1, "ERROR: You need to be root to run this script")})
    assert all(c.state == "skip" for c in check_ufw(root))
    assert all(c.state == "skip" for c in check_ufw(stub()))


def test_a_rule_is_matched_by_port_and_interface_not_by_line_shape():
    assert _rule_present(["53/udp on virbr0   ALLOW IN   any"], 53, "virbr0", "udp")
    assert _rule_present(["53 on virbr0   ALLOW IN   any"], 53, "virbr0", "udp"), "a bare port is both protocols"
    assert _rule_present(["53/tcp on virbr0   ALLOW IN   any"], 53, "virbr0", "udp") is False, (
        "tcp is not udp: matching the number alone passes a box that has one of the two, which is the"
        " shape of the bug where guest DNS-over-tcp works and every lookup still fails"
    )
    assert _rule_present(["1053/tcp on virbr0   ALLOW IN   any"], 53, "virbr0", "tcp") is False, "not a substring"
    assert _rule_present(["8791/tcp   ALLOW IN   any"], 8791, "virbr0", "tcp") is False, "no virbr0, no rule"
    assert _rule_present(["53/tcp on virbr0  DENY IN  any"], 53, "virbr0", "tcp") is False
    assert _rule_present(["53/tcp on virbr0   ALLOW IN   any"], 53, "br0", "tcp") is False, (
        "`br0` is a substring of `virbr0`: the interface is matched as a word or the doctor certifies an interface this box does not have"
    )
    assert (
        _rule_present(
            ["192.168.122.9 8791/tcp on virbr0   ALLOW IN   any   # written for 172.17.0.1"],
            8791,
            "virbr0",
            "tcp",
            "172.17.0.1",
        )
        is False
    ), "a comment is prose somebody typed; the destination is matched in the To column"


def test_both_real_printings_pass_the_dns_checks():
    for shape in (UFW_PLAIN_STATUS, UFW_VERBOSE_STATUS):
        run = stub(**{"ufw status": (0, shape), "net-dumpxml": (0, NET_XML)})
        checks = check_ufw(run)
        assert [c.name for c in checks] == ["ufw_guest_dns", "ufw_guest_dns"]
        assert [c.state for c in checks] == ["ok", "ok"], [c.detail for c in checks]


def test_a_route_allow_rule_answers_none_of_the_questions_it_is_asked():
    """A FWD rule is not an INPUT rule: it says nothing about the guest reaching the host's resolver."""
    run = stub(**{"ufw status": (0, UFW_ROUTE_ALLOW_ONLY), "net-dumpxml": (0, NET_XML)})
    checks = check_ufw(run)
    assert [c.state for c in checks] == ["fail", "fail"], [c.detail for c in checks]


def test_the_shell_helper_and_the_doctor_answer_the_firewall_the_same_way():
    import subprocess
    from pathlib import Path

    helper = Path(__file__).resolve().parents[2] / "deploy" / "ufw_rule.sh"
    for shape in (
        UFW_PLAIN_STATUS,
        UFW_VERBOSE_STATUS,
        UFW_ROUTE_ALLOW_ONLY,
        UFW_WITHOUT_RULES,
        UFW_EDGE_RULE,
        UFW_EDGE_RULE_STALE,
        UFW_EDGE_RULE_WIDE,
    ):
        lines = shape.splitlines()
        for port, proto, iface, dest, src in (
            (53, "udp", "virbr0", "", ""),
            (53, "tcp", "virbr0", "192.168.122.1", ""),
            (53, "udp", "virbr0", "10.0.0.1", ""),
            (8791, "tcp", "virbr0", "192.168.122.1", ""),
            (8791, "tcp", "virbr0", "172.17.0.1", ""),
            (8791, "tcp", "br0", "", ""),
            (22, "tcp", "virbr0", "", ""),
            (8790, "tcp", "", "", "172.18.0.0/16"),
            (8790, "tcp", "", "", "172.17.0.0/16"),
            (8790, "tcp", "", "", "10.20.0.0/24"),
            (8790, "tcp", "", "192.168.122.1", "172.18.0.0/16"),
            (8791, "tcp", "virbr0", "192.168.122.1", "192.168.122.0/24"),
        ):
            want = _rule_present(lines, port, iface or None, proto, dest or None, src or None)
            argv = [str(helper), "--port", str(port), "--proto", proto]
            if iface:
                argv += ["--iface", iface]
            if dest:
                argv += ["--dest", dest]
            if src:
                argv += ["--from", src]
            got = subprocess.run(argv, input=shape, capture_output=True, text=True)
            assert got.returncode in (0, 1), got.stderr
            assert (got.returncode == 0) is want, (
                f"{helper.name} and _rule_present disagree on {port}/{proto}"
                f"{(' ' + iface) if iface else ''} -> {dest or 'any'} from {src or 'any'}"
                f" (shell={got.returncode}, doctor={want})"
            )


def test_the_shell_helper_reads_a_forward_rule_the_same_way_the_doctor_does():
    """The same two readers, on the one question setup.sh asks before it writes a rule: is this address let out?"""
    import subprocess
    from pathlib import Path

    helper = Path(__file__).resolve().parents[2] / "deploy" / "ufw_rule.sh"
    hand_written = "Any                        ALLOW FWD    192.168.122.91/32\n"
    for shape in (
        UFW_WITH_RULES,
        UFW_GUEST_EGRESS,
        UFW_OTHER_VMS_EGRESS,
        UFW_ROUTE_ALLOW_ONLY,
        UFW_WITHOUT_RULES,
        UFW_WITH_RULES + hand_written,
    ):
        for ip in ("192.168.122.91", "192.168.122.1", "172.18.0.15", "192.168.122.9"):
            want = _fwd_rule_present(shape.splitlines(), ip)
            got = subprocess.run([str(helper), "--fwd-from", ip], input=shape, capture_output=True, text=True)
            assert got.returncode in (0, 1), got.stderr
            assert (got.returncode == 0) is want, f"{helper.name} and _fwd_rule_present disagree on {ip}\n{shape}"


def test_a_forward_rule_with_the_mask_written_down_is_still_that_guests_rule():
    """ufw drops a /32 when it writes one, so only a hand-edited user.rules keeps it — and it works."""
    assert _fwd_rule_present(["Any  ALLOW FWD  192.168.122.91/32"], "192.168.122.91") is True
    assert _fwd_rule_present(["Any  ALLOW FWD  192.168.122.91/24"], "192.168.122.91") is False


def test_the_app_has_to_be_on_the_edge_network_for_traefik_to_find_it():
    """Not a firewall question any more: both are containers on one bridge, so it is membership."""
    cfg = Config(bind="0.0.0.0", port=8790, edge_subnet="172.18.0.0/16", edge_key="k" * 40)

    def run(argv, attached="edge ", subnet="172.18.0.0/16\n"):
        cmd = " ".join(argv)
        if "docker ps -a" in cmd:
            return 0, "armarium-armarium-ui-1"
        if "NetworkSettings.Networks" in cmd:
            return 0, attached
        if "docker network inspect" in cmd:
            return 0, subnet
        return (-1, "absent")

    out = check_edge_reach(run, cfg)
    assert out.state == "ok" and "armarium-ui" in out.detail, out.detail

    elsewhere = check_edge_reach(lambda argv: run(argv, attached="bridge "), cfg)
    assert elsewhere.state == "fail" and "edge" in elsewhere.detail, elsewhere.detail

    assert check_edge_reach(stub(), cfg).state == "skip", "no container: nothing to ask"


def test_the_edge_range_is_reported_from_docker_not_from_the_env_that_may_disagree():
    """The committed ARMARIUM_EDGE_SUBNET default is wrong on a real box, so docker is asked first."""
    cfg = Config(bind="0.0.0.0", port=8790, edge_subnet="172.17.0.0/16", edge_key="k" * 40)
    seen: list[str] = []

    def run(argv):
        cmd = " ".join(argv)
        seen.append(cmd)
        if "docker ps -a" in cmd:
            return 0, "armarium-armarium-ui-1"
        if "NetworkSettings.Networks" in cmd:
            return 0, "edge "
        if "docker network inspect" in cmd:
            return 0, "172.18.0.0/16\n"
        return (-1, "absent")

    out = check_edge_reach(run, cfg)
    assert out.state == "ok" and "172.18.0.0/16" in out.detail, out.detail
    assert not any("172.17.0.0/16" in c for c in seen), "the env range must not be consulted at all"


# --- can a container reach the guest? -------------------------------------------------------

REFUSED = "ConnectionRefusedError: [Errno 111] Connection refused"
TIMED_OUT = "TimeoutError: timed out"


def _box(answers, *, libvirt="missing\tguest_input", route=True, seen=None, route_get=None, route_via=False):
    """A box: *answers* maps a role to what its container's probe says (a value beginning with `!` is
    what the container printed *instead of* running the probe), `libvirt` is what
    deploy/libvirt_route.py answers and None stands for "the table cannot be read". *seen*, given,
    collects every argv."""

    def run(argv):
        cmd = " ".join(argv)
        if seen is not None:
            seen.append(list(argv))
        if "route get" in cmd:
            if route_via:
                return 0, "192.168.122.91 via 10.0.0.1 dev wlan0 src 10.0.0.139 uid 0\n"
            if route_get:
                return 0, f"192.168.122.91 dev {route_get} src 192.168.122.1 uid 0\n"
            return (-1, "absent")
        if "docker info" in cmd:
            return (0, "29.10.1") if route else (-1, "Cannot connect to the Docker daemon")
        if "docker ps -a" in cmd:
            for role, service in SERVICES.items():
                if f"service={service}" in cmd:
                    if answers.get(role):
                        return (0, f"armarium-{service}-1\trunning\t2026-12-19T00:00:00Z")
                    return (-1, "absent")
            return (-1, "absent")
        if "docker exec" in cmd:
            for role, service in SERVICES.items():
                if answers.get(role) and f"armarium-{service}-1" in cmd:
                    said = answers[role]
                    return (0, said[1:] if said.startswith("!") else f"dispatch probe: {said}")
            return (-1, "no such container")
        if "libvirt_route.py" in cmd:
            return (0, libvirt) if libvirt is not None else (-1, "nft: Operation not permitted")
        return (-1, "absent")

    return run


def _every(role_answers="connected"):
    """Every role's container present, each answering *role_answers* from inside."""
    return dict.fromkeys(SERVICES, role_answers)


def test_every_container_the_app_dispatches_from_is_asked_and_not_the_host():
    """The host's route to the guest is not a container's, so the question is asked where the dispatch
    happens — and every role builds a VM client (app/main.py build()), so all three are asked."""
    cfg = Config(vm_ip="192.168.122.91", vm_port=8790)
    seen: list[list[str]] = []
    out = check_vm_dispatch(_box(_every(), seen=seen), cfg, wait=6.5, probe=lambda *_: "")
    assert out.state == "ok", out.detail
    asked = [argv for argv in seen if argv[:2] == ["docker", "exec"]]
    assert len(asked) == len(SERVICES), seen
    # Every argument the snippet reads out of sys.argv: drop one and it dies with IndexError, which the
    # check then reports as a route that does not work — a wrong word, and no test the wiser.
    for argv in asked:
        assert argv[3:] == ["python", "-c", _DISPATCH_PROBE, "192.168.122.91", "8790", "6.5"], argv


def test_a_host_that_cannot_reach_the_guest_does_not_leave_the_doctor_guessing():
    """The reverse asymmetry: the dispatch route is fine, and it is the doctor's own VM checks that are
    down. The host's reason is the part worth reading, so it rides along rather than a bare green."""
    cfg = Config(vm_ip="192.168.122.91", vm_port=8790)
    out = check_vm_dispatch(_box(_every()), cfg, probe=lambda *_: TIMED_OUT)
    assert out.state == "ok", out.detail
    assert TIMED_OUT in out.detail and f"{cfg.vm_ip}:{cfg.vm_port}" in out.detail, out.detail


def test_a_refusal_is_reported_with_the_chain_that_caused_it():
    """The failure this check exists for: `vm` green from the host, every dispatch loop timing out. The
    cause is the chain libvirt's own table names, not a guess at one."""
    cfg = Config(vm_ip="192.168.122.91", vm_port=8790)
    out = check_vm_dispatch(_box({"worker": REFUSED}), cfg, probe=lambda *_: "")
    assert out.state == "fail", out.detail
    for want in ("armarium-armarium-worker-1", f"{cfg.vm_ip}:{cfg.vm_port}", REFUSED, "guest_input", "dispatch-route.sh"):
        assert want in out.detail, f"{want!r} missing from {out.detail}"


def test_a_container_left_waiting_is_not_reported_as_a_refusal():
    """A reject answers; a silence does not. Naming libvirt for a dropped connect sends the operator to
    the one file that cannot hold the cause, so the table is reported and the chain is not blamed."""
    cfg = Config(vm_ip="192.168.122.91", vm_port=8790)
    out = check_vm_dispatch(_box({"worker": TIMED_OUT}), cfg, probe=lambda *_: "")
    assert out.state == "fail", out.detail
    assert TIMED_OUT in out.detail and "guest_input" not in out.detail, out.detail


def test_mixed_refusals_and_timeouts_are_reported_as_both():
    """Some containers get a reset and others wait: saying 'nothing answered' erases the reset, and
    blaming the chain for a timeout sends the operator to the wrong file."""
    cfg = Config(vm_ip="192.168.122.91", vm_port=8790)
    out = check_vm_dispatch(_box({"worker": REFUSED, "ui": TIMED_OUT}), cfg, probe=lambda *_: "")
    assert out.state == "fail", out.detail
    assert "some failures were refused" in out.detail and "some timed out" in out.detail, out.detail
    assert "nothing answered" not in out.detail and "guest_input" not in out.detail, out.detail


def test_a_container_that_could_not_be_asked_is_named_in_a_failure_too():
    cfg = Config(vm_ip="192.168.122.91", vm_port=8790)
    out = check_vm_dispatch(
        _box({"worker": REFUSED, "submit": "!Error response from daemon: container is not running"}), cfg, probe=lambda *_: ""
    )
    assert out.state == "fail" and "could not be asked" in out.detail and "not running" in out.detail, out.detail


def test_the_libvirt_table_is_read_for_the_bridge_the_host_routes_on():
    """A renamed bridge must be read where it is, not assumed to be virbr0."""
    cfg = Config(vm_ip="192.168.122.91", vm_port=8790)
    seen: list[list[str]] = []
    out = check_vm_dispatch(_box({"worker": REFUSED}, seen=seen, route_get="virbr1"), cfg, probe=lambda *_: "")
    assert out.state == "fail", out.detail
    assert any(argv[1].endswith("libvirt_route.py") and argv[2] == "virbr1" for argv in seen), seen


def test_a_route_through_a_gateway_falls_back_to_the_libvirt_bridge():
    """When the bridge is down the lookup names the default route's device; the table to read is
    still libvirt's bridge."""
    cfg = Config(vm_ip="192.168.122.91", vm_port=8790)
    seen: list[list[str]] = []
    out = check_vm_dispatch(_box({"worker": REFUSED}, seen=seen, route_via=True), cfg, probe=lambda *_: "")
    assert out.state == "fail", out.detail
    assert any(argv[1].endswith("libvirt_route.py") and argv[2] == "virbr0" for argv in seen), seen


def test_an_absent_table_is_not_offered_the_remedy():
    """No table at all is a backend-off fact, not a rule that needs opening."""
    cfg = Config(vm_ip="192.168.122.91", vm_port=8790)
    out = check_vm_dispatch(_box({"worker": REFUSED}, libvirt="absent\t"), cfg, probe=lambda *_: "")
    assert out.state == "fail" and "no firewall table" in out.detail, out.detail
    assert "dispatch-route.sh" not in out.detail, out.detail


def test_a_table_that_cannot_be_read_blames_nobody():
    """nft needs root. A check that cannot look says so instead of reaching for the usual suspect."""
    cfg = Config(vm_ip="192.168.122.91", vm_port=8790)
    out = check_vm_dispatch(_box({"worker": REFUSED}, libvirt=None), cfg, probe=lambda *_: "")
    assert out.state == "fail" and "root" in out.detail, out.detail
    assert "guest_input" not in out.detail, out.detail


def test_a_route_that_is_already_open_is_not_offered_as_the_fix():
    """A check that says "open it" about a flow libvirt already accepts is wrong twice: the operator is
    sent to fix the one thing on the path that is not broken."""
    cfg = Config(vm_ip="192.168.122.91", vm_port=8790)
    out = check_vm_dispatch(_box({"worker": REFUSED}, libvirt="open\tguest_input"), cfg, probe=lambda *_: "")
    assert out.state == "fail", out.detail
    assert "guest_input" not in out.detail and "dispatch-route.sh" not in out.detail, out.detail


def test_a_guest_that_answers_neither_side_is_a_different_failure():
    """Saying "the route is broken" when the box is off sends the operator to the wrong file."""
    cfg = Config(vm_ip="192.168.122.91", vm_port=8790)
    out = check_vm_dispatch(_box({"worker": REFUSED}), cfg, probe=lambda *_: REFUSED)
    assert out.state == "fail", out.detail
    assert "guest_domain" in out.detail, out.detail


def test_a_container_that_never_ran_the_probe_is_a_skip_that_says_what_it_said_instead():
    """A skipped check is not a pass, and the reason is the only useful part of it."""
    cfg = Config(vm_ip="192.168.122.91", vm_port=8790)
    out = check_vm_dispatch(_box({"worker": "!Error response from daemon: container is not running"}), cfg)
    assert out.state == "skip" and "not running" in out.detail, out.detail


def test_no_vm_and_no_docker_are_each_their_own_skip():
    """Two boxes that cannot be asked, and only one of them is about a container being stopped."""
    cfg = Config(vm_ip="192.168.122.91", vm_port=8790)
    assert check_vm_dispatch(_box({}), Config()).state == "skip", "no guest address to ask about"
    no_docker = check_vm_dispatch(_box(_every(), route=False), cfg)
    assert no_docker.state == "skip" and "docker" in no_docker.detail.lower(), no_docker.detail


def test_the_probe_the_container_runs_is_the_one_the_app_fails_on():
    """If the snippet stops being `socket.create_connection`, the check stops proving the dispatch."""
    assert "socket.create_connection" in _DISPATCH_PROBE
    assert _PROBE_MARKER in _DISPATCH_PROBE
    compile(_DISPATCH_PROBE, "<probe>", "exec")


def test_the_probe_answers_on_every_path_including_its_own_mistakes():
    """Run for real, against a listener and against a port nothing listens on.

    A snippet that raises instead of printing turns into a SKIP that reads as "the route is unknown",
    which blames the container for a bug in here. Loopback only: no network, no guest.
    """

    def run_against(host, port):
        proc = subprocess.run(
            [sys.executable, "-c", _DISPATCH_PROBE, host, str(port), "2"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert "Traceback" not in proc.stderr, proc.stderr
        lines = [line for line in proc.stdout.splitlines() if line.startswith(_PROBE_MARKER)]
        assert len(lines) == 1, (proc.stdout, proc.stderr)
        return lines[0][len(_PROBE_MARKER) :].strip()

    # Both sockets stay bound: a listening one answers, a bound-but-never-listening one gets an RST,
    # which is a refused connect without handing the port to anything else first.
    with socket.socket() as listener, socket.socket() as dark:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        dark.bind(("127.0.0.1", 0))
        assert run_against("127.0.0.1", listener.getsockname()[1]) == "connected"
        refused = run_against("127.0.0.1", dark.getsockname()[1])
    assert refused and refused != "connected", refused
    assert "Errno" in refused or "Error" in refused, refused


def test_the_host_half_answers_like_the_probe_instead_of_raising():
    """`_tcp_open` is the host's half of the same question, so it owes the same contract: a reason back,
    never an exception out of the doctor."""
    with socket.socket() as dark:
        dark.bind(("127.0.0.1", 0))
        refused = _tcp_open("127.0.0.1", dark.getsockname()[1], 2)
    assert refused and refused != "", refused
    assert "Errno" in refused or "Error" in refused, refused


def test_the_submit_port_is_published_to_the_address_the_guest_posts_back_to():
    """Docker's DNAT decides this, not ufw, so the binding is what has to be asserted."""
    cfg = Config(
        bind="0.0.0.0",
        port=8790,
        submit_port=8791,
        submit_host="192.168.122.1",
        vm_ip="192.168.122.91",
    )

    def run(argv, submit="8791/tcp -> 192.168.122.1:8791", ui=""):
        cmd = " ".join(argv)
        if "docker ps -a" in cmd:
            return 0, "armarium-armarium-submit-1" if "armarium-submit" in cmd else "armarium-armarium-ui-1"
        if "docker port" in cmd:
            return 0, ui if "armarium-ui" in cmd else submit
        return (-1, "absent")

    ok = check_published_bindings(run, cfg)
    assert ok.state == "ok", ok.detail

    wide = check_published_bindings(lambda a: run(a, submit="8791/tcp -> 0.0.0.0:8791"), cfg)
    assert wide.state == "fail" and "every interface" in wide.detail, wide.detail

    loopback = check_published_bindings(lambda a: run(a, submit="8791/tcp -> 127.0.0.1:8791"), cfg)
    assert loopback.state == "fail" and "the guest itself" in loopback.detail, loopback.detail

    other = check_published_bindings(lambda a: run(a, submit="8791/tcp -> 192.168.122.9:8791"), cfg)
    assert other.state == "fail" and "192.168.122.1" in other.detail, other.detail

    nowhere = check_published_bindings(lambda a: run(a, submit=""), cfg)
    assert nowhere.state == "fail" and "post back to" in nowhere.detail, nowhere.detail

    unpublished_ui = check_published_bindings(lambda a: run(a, ui=""), cfg)
    assert unpublished_ui.state == "ok", unpublished_ui.detail
    leaky = check_published_bindings(lambda a: run(a, ui="8790/tcp -> 0.0.0.0:8790"), cfg)
    assert leaky.state == "fail" and "widens it" in leaky.detail, leaky.detail

    # With no submit address the app can name, the comparison cannot be made — the check must say
    # so, not pass a binding it has no way to confirm.
    blind = Config(bind="0.0.0.0", port=8790, submit_port=8791, submit_host="", vm_ip="192.168.122.91")
    published = check_published_bindings(lambda a: run(a, submit="8791/tcp -> 1.2.3.4:8791", ui=""), blind)
    assert published.state == "fail" and "cannot build a submit URL" in published.detail, published.detail


def test_no_publish_is_fine_until_a_guest_needs_to_post_home():
    cfg = Config(bind="0.0.0.0", port=8790, submit_port=8791, submit_host="192.168.122.1", vm_ip="")

    def run(argv, submit=""):
        cmd = " ".join(argv)
        if "docker ps -a" in cmd:
            return 0, "armarium-armarium-submit-1" if "armarium-submit" in cmd else "armarium-armarium-ui-1"
        if "docker port" in cmd:
            return 0, submit if "armarium-submit" in cmd else ""
        return 0, ""

    out = check_published_bindings(run, cfg)
    assert out.state == "skip", out.detail
    # A loopback submit publish is only a failure when a guest is expected to post home: the dev
    # box with no VM_IP is in the state .env.example documents.
    dev = check_published_bindings(lambda a: run(a, submit="8791/tcp -> 127.0.0.1:8791"), cfg)
    assert dev.state != "fail" and "loopback only" in dev.detail, dev.detail
    # A stack that is not running at all is check_containers' failure to report, not a binding here.
    assert check_published_bindings(stub(), cfg).state == "skip"


# --- who owns the state ------------------------------------------------------


def test_state_directories_are_checked_for_the_uid_the_containers_run_as(tmp_path):
    cfg = Config(
        db_path=str(tmp_path / "state" / "armarium.sqlite3"),
        store_root=str(tmp_path / "store"),
        adapter_dir=str(tmp_path / "adapters"),
        library_root=str(tmp_path / "library"),
    )
    for d in (tmp_path / "state", tmp_path / "store", tmp_path / "adapters", tmp_path / "library"):
        d.mkdir()
    me = os.getuid()
    assert check_state_dirs(cfg, uid=me).state == "ok"
    assert check_state_dirs(cfg, uid=me + 1).state == "warn"
    os.chmod(tmp_path / "store", 0o757)
    assert "world-writable" in check_state_dirs(cfg, uid=me).detail
    (tmp_path / "library").rmdir()
    assert "missing" in check_state_dirs(cfg, uid=me).detail


def test_state_ownership_is_not_guessed_when_no_container_is_running(tmp_path):
    """The uid comes from the running container; without one there is nothing to compare against."""
    cfg = Config(db_path=str(tmp_path / "a.sqlite3"), store_root=str(tmp_path))
    assert check_state_dirs(cfg).state == "skip"
    assert container_uid(stub()) is None


def test_the_uid_is_read_from_the_container_and_not_from_a_default(tmp_path):
    """A wrong default here reads as "no container" and silently skips the ownership check."""

    def run(argv):
        cmd = " ".join(argv)
        if "docker ps -a" in cmd:
            assert "armarium-worker" in cmd, f"the service label must be the service name, got {cmd}"
            return 0, "armarium-armarium-worker-1"
        if ".Config.User" in cmd:
            return 0, "10001:10001"
        return (-1, "absent")

    assert container_uid(run) == 10001
    cfg = Config(db_path=str(tmp_path / "a.sqlite3"), store_root=str(tmp_path))
    (tmp_path / "store").mkdir()
    assert check_state_dirs(cfg, uid=os.getuid()).state == "ok"
    assert check_state_dirs(cfg, uid=10001).state == "warn"


def test_state_ownership_is_skipped_without_configuration():
    assert check_state_dirs(Config()).state == "skip"


# --- what the container mounts ------------------------------------------------


def _mounted_cfg() -> Config:
    """Production-shaped paths: everything the app writes lives under one prefix."""
    return Config(
        db_path="/models/armarium/store/armarium.sqlite3",
        store_root="/models/armarium/store",
        adapter_dir="/models/armarium/adapters",
        library_root="/models/armarium/library",
    )


def _mount_runner(mounts: str):
    def run(argv):
        cmd = " ".join(argv)
        if "docker ps -a" in cmd:
            return 0, "armarium-armarium-worker-1"
        if ".Mounts" in cmd:
            return 0, mounts
        return (-1, "absent")

    return run


def test_a_container_that_cannot_write_its_own_state_is_a_failure():
    """The image is read-only, so an unmounted state path fails at the first chapter, not at start-up."""
    c = check_container_mounts(_mount_runner(""), _mounted_cfg())
    assert c.state == "fail", c.detail
    assert "adapters" in c.detail and "library" in c.detail, c.detail

    narrow = _mount_runner("bind|/srv/armarium/store|/models/armarium/store\n")
    c = check_container_mounts(narrow, _mounted_cfg())
    assert c.state == "fail" and "adapters" in c.detail, c.detail

    whole = _mount_runner("bind|/srv/armarium|/models/armarium\n")
    c = check_container_mounts(whole, _mounted_cfg())
    assert c.state == "ok", c.detail

    # An unset ARMARIUM_ADAPTER_DIR is the app's default, var/adapters under the read-only checkout:
    # no mount can cover it, and the check must say so rather than skip the path.
    bare = dataclasses.replace(_mounted_cfg(), adapter_dir="")
    c = check_container_mounts(whole, bare)
    assert c.state == "fail" and "var/adapters" in c.detail, c.detail


def test_mounts_are_not_asked_of_a_box_with_no_container_and_no_configuration():
    assert check_container_mounts(stub(), _mounted_cfg()).state == "skip"
    assert check_container_mounts(_mount_runner("bind|/a|/b\n"), Config()).state == "skip"


# --- the queue loop's heartbeat ----------------------------------------------


def test_the_doctor_asks_when_the_worker_last_passed(db):
    from app import repo
    from app.worker import HEARTBEAT_PREFIX

    key = HEARTBEAT_PREFIX + "scrape:1"
    c = doctor_check_worker(db)
    assert c.state == "warn" and "no queue loop is reporting" in c.detail
    db.set_setting(key, {"at": 1.0, "worker": "host:1:2:scrape:1", "purpose": "scrape"})
    c = doctor_check_worker(db)
    assert c.state == "warn" and "stopped" in c.detail
    db.set_setting(key, {"at": repo.now(), "worker": "host:1:2:scrape:1", "purpose": "scrape"})
    c = doctor_check_worker(db)
    assert c.state == "ok" and "host:1:2:scrape:1" in c.detail


def test_a_loop_that_never_reported_is_not_hidden_by_its_sibling(db):
    """Two of four loops beating looks exactly like four beating from the beats alone: the configured
    count is what the check has to be read against."""
    from app import repo
    from app.worker import HEARTBEAT_PREFIX

    db.set_setting(HEARTBEAT_PREFIX + "scrape:1", {"at": repo.now(), "worker": "host:1:2:scrape:1", "purpose": "scrape"})
    c = doctor_check_worker(db, expect={"scrape": 2, "agent": 1})
    assert c.state == "warn", c.detail
    assert "agent:1" in c.detail and "scrape:2" in c.detail, c.detail

    db.set_setting(HEARTBEAT_PREFIX + "scrape:2", {"at": repo.now(), "worker": "host:1:2:scrape:2", "purpose": "scrape"})
    db.set_setting(HEARTBEAT_PREFIX + "agent:1", {"at": repo.now(), "worker": "host:1:2:agent:1", "purpose": "agent"})
    assert doctor_check_worker(db, expect={"scrape": 2, "agent": 1}).state == "ok"


def test_a_dead_loop_does_not_hide_behind_its_sibling(db):
    """Two loops of one purpose beat under their own names; one stopping must not stay quiet."""
    from app import repo
    from app.worker import HEARTBEAT_PREFIX

    db.set_setting(HEARTBEAT_PREFIX + "scrape:1", {"at": repo.now(), "worker": "host:1:2:scrape:1", "purpose": "scrape"})
    db.set_setting(HEARTBEAT_PREFIX + "scrape:2", {"at": 1.0, "worker": "host:1:2:scrape:2", "purpose": "scrape"})
    c = doctor_check_worker(db)
    assert c.state == "warn", c.detail
    assert "host:1:2:scrape:2" in c.detail and "host:1:2:scrape:1" in c.detail, c.detail


def test_a_job_in_hand_reads_as_working(db):
    from app import repo
    from app.worker import HEARTBEAT_PREFIX

    db.set_setting(
        HEARTBEAT_PREFIX + "scrape:1",
        {"at": repo.now(), "worker": "host:1:2:scrape:1", "purpose": "scrape", "job": 12, "busy_s": 300},
    )
    c = doctor_check_worker(db)
    assert c.state == "ok" and "job 12 in hand" in c.detail, c.detail


def test_a_garbled_heartbeat_is_treated_as_none(db):
    """A setting written by hand or by an older app must not raise inside a read-only check."""
    from app.worker import HEARTBEAT_PREFIX

    db.set_setting(HEARTBEAT_PREFIX + "scrape:1", "yesterday")
    assert doctor_check_worker(db).state == "warn"


# --- the update's hold on the queue -----------------------------------------


def test_the_doctor_says_when_an_update_is_holding_the_queue(db, monkeypatch):
    from app import drain, jobs
    from app.doctor import _how_long, check_queue_drain

    c = check_queue_drain(db)
    assert c.name == "queue_drain" and c.state == "ok" and "no hold" in c.detail

    drain.hold(db, 600, by="deploy/update.sh")
    c = check_queue_drain(db)
    assert c.state == "warn" and "deploy/update.sh" in c.detail and "10m" in c.detail, c.detail
    assert "--release" in c.detail

    # deploy/update.sh keeps the hold through its final doctor and says so: expected, not a warning.
    assert check_queue_drain(db, expect_drain=True).state == "ok"
    monkeypatch.setenv("ARMARIUM_DOCTOR_EXPECT_DRAIN", "1")
    assert check_queue_drain(db).state == "ok"
    monkeypatch.delenv("ARMARIUM_DOCTOR_EXPECT_DRAIN")
    assert check_queue_drain(db).state == "warn"

    drain.release(db)
    assert check_queue_drain(db).state == "ok"

    # An expired flag from a killed update is not a hold, and a garbled one must not raise.
    drain.hold(db, -1)
    assert check_queue_drain(db).state == "ok"
    db.set_setting(jobs.DRAIN_KEY, "draining")
    assert check_queue_drain(db).state == "ok"

    assert (_how_long(45), _how_long(250), _how_long(3900), _how_long(3599)) == ("45s", "4m", "1h 05m", "59m")


# --- the whole host section --------------------------------------------------


def test_the_host_section_reports_every_check_and_never_raises(tmp_path):
    cfg = Config(db_path=str(tmp_path / "db.sqlite3"), store_root=str(tmp_path / "store"))
    checks = host_checks(cfg, run=stub())
    names = [c.name for c in checks]
    assert {
        "containers",
        "guest_domain",
        "guest_network",
        "ufw_guest_dns",
        "vm_dispatch",
        "edge_reach",
        "published_bindings",
        "container_mounts",
    } <= set(names)
    for c in checks:
        assert c.state in ("ok", "warn", "fail", "skip")
    assert host_checks(cfg, run=shell_runner)[0].name == "containers"


# --- the one rule that lets the guest reach the internet ----------------------

UFW_INGRESS_ONLY = UFW_WITH_RULES
UFW_GUEST_EGRESS = UFW_WITH_RULES + "Any                        ALLOW FWD    192.168.122.91\n"
UFW_OTHER_VMS_EGRESS = UFW_WITH_RULES + "Any                        ALLOW FWD    172.18.0.15\n"
ROUTED_ALLOW = "Status: active\n\nDefault: deny (incoming), allow (outgoing), allow (routed)\n"


def test_the_egress_rule_is_a_forward_rule_for_this_guest_and_nothing_else():
    run = stub(**{"ufw status verbose": (0, ROUTED_ALLOW), "ufw status": (0, UFW_GUEST_EGRESS)})
    assert check_vm_egress_rule(run, vm_ip="192.168.122.91").state == "ok"
    off = stub(
        **{
            "ufw status verbose": (0, "Default: deny (incoming), allow (outgoing), deny (routed)"),
            "ufw status": (0, UFW_INGRESS_ONLY),
        }
    )
    got = check_vm_egress_rule(off, vm_ip="192.168.122.91")
    assert got.state == "fail" and "192.168.122.91" in got.detail
    assert "route allow" in got.detail and "default allow routed" in got.detail, (
        "the two fixes, because either one alone may be the missing half"
    )


def test_another_vms_egress_rule_is_not_this_guests():
    other = stub(**{"ufw status verbose": (0, "deny (routed)"), "ufw status": (0, UFW_OTHER_VMS_EGRESS)})
    assert check_vm_egress_rule(other, vm_ip="192.168.122.91").state == "fail"
    assert _fwd_rule_present(["Any  ALLOW FWD  192.168.122.191"], "192.168.122.1") is False, (
        "a substring match says an ingress rule the edge subnet appears in is an egress rule"
    )
    assert _fwd_rule_present(["Any  ALLOW FWD  192.168.122.91"], "192.168.122.91")


def test_an_allow_routed_policy_needs_no_rule_of_its_own():
    """The dev box forwards; the server does not. Failing the first would be failing a working host."""
    routed = stub(**{"ufw status verbose": (0, ROUTED_ALLOW), "ufw status": (0, UFW_INGRESS_ONLY)})
    got = check_vm_egress_rule(routed, vm_ip="192.168.122.91")
    assert got.state == "ok" and "routed" in got.detail


def test_the_egress_rule_skips_when_the_firewall_or_the_address_is_unknown():
    assert check_vm_egress_rule(stub(), vm_ip="192.168.122.91").state == "skip"
    root = stub(**{"ufw status": (1, "ERROR: You need to be root to run this script")})
    assert check_vm_egress_rule(root, vm_ip="192.168.122.91").state == "skip"
    assert check_vm_egress_rule(stub(**{"ufw status": (0, UFW_GUEST_EGRESS)}), vm_ip="").state == "skip"


def test_the_host_checks_ask_the_egress_question_at_all():
    names = [c.name for c in host_checks(Config(vm_ip="192.168.122.91"), run=stub())]
    assert "vm_egress_rule" in names


def test_the_guest_is_started_again_after_a_reboot():
    assert check_vm_boot_unit(stub(**{"is-enabled": (0, "enabled")})).state == "ok"
    missing = stub(
        **{
            "is-enabled": (
                4,
                "Failed to get unit file state for armarium-vm-boot.service: No such file or directory",
            )
        }
    )
    c = check_vm_boot_unit(missing)
    assert c.state == "fail" and "setup.sh" in c.detail, c.detail
    assert "shut off" in c.detail
    off = stub(**{"is-enabled": (1, "disabled")})
    assert check_vm_boot_unit(off).state == "fail" and "enable" in check_vm_boot_unit(off).detail
    assert check_vm_boot_unit(stub()).state == "skip", "no systemctl is a laptop, not a broken server"


def test_the_database_file_is_checked_and_not_only_its_directory(tmp_path):
    me = os.getuid()
    cfg = Config(
        db_path=str(tmp_path / "armarium.sqlite3"),
        store_root=str(tmp_path / "store"),
        adapter_dir=str(tmp_path / "adapters"),
    )
    (tmp_path / "store").mkdir()
    (tmp_path / "adapters").mkdir()
    db_file = tmp_path / "armarium.sqlite3"
    db_file.write_text("x", encoding="utf-8")
    assert check_state_dirs(cfg, uid=me).state == "ok"
    db_file.chmod(0o666)
    got = check_state_dirs(cfg, uid=me)
    assert got.state != "ok" and "armarium.sqlite3" in got.detail


# --- the doctor never lays down the state it is only asked about ---------------


def test_the_doctor_does_not_create_the_database_it_is_only_asked_about(tmp_path):
    """`deploy/doctor.sh` says run it as root, and the unit runs as `armarium`."""
    from app.doctor import open_reported_db

    cfg = Config(db_path=str(tmp_path / "armarium.sqlite3"))
    db, missing = open_reported_db(cfg)
    assert missing is not None and missing.state == "warn", (
        '"not yet" is the state a fresh install is in when the doctor is first run, so it is said '
        "and not failed — but it is never silently fixed by creating the file as the wrong user"
    )
    assert "docker compose up" in missing.detail
    assert not (tmp_path / "armarium.sqlite3").exists(), "the doctor created the database the service owns"
    assert db.conn.execute("select 1").fetchone()[0] == 1, "the other checks still get a database"

    db_file = tmp_path / "armarium.sqlite3"
    db_file.write_bytes(b"")
    db, missing = open_reported_db(cfg)
    assert missing is None and db.path == str(db_file)


def test_the_doctor_reports_an_unopenable_database_instead_of_crashing(tmp_path):
    """A read-only database (wrong uid, read-only mount) is a FAIL, not a traceback."""
    if os.geteuid() == 0:
        pytest.skip("root bypasses file permissions, so chmod 0444 does not make the database unopenable")
    from app.db import DB
    from app.doctor import open_reported_db

    db_file = tmp_path / "armarium.sqlite3"
    DB.open(str(db_file)).conn.close()
    db_file.chmod(0o444)
    try:
        db, missing = open_reported_db(Config(db_path=str(db_file)))
    finally:
        db_file.chmod(0o644)
    assert missing is not None and missing.state == "fail" and "database_openable" in missing.name
    assert db.conn.execute("select 1").fetchone()[0] == 1, "the other checks still get a database"


def test_the_doctor_reports_a_corrupt_database_instead_of_crashing(tmp_path):
    """A corrupt header is a FAIL, not a traceback — for any uid, root included."""
    from app.doctor import open_reported_db

    db_file = tmp_path / "armarium.sqlite3"
    db_file.write_bytes(b"this is not a sqlite database")
    db, missing = open_reported_db(Config(db_path=str(db_file)))
    assert missing is not None and missing.state == "fail" and "database_openable" in missing.name
    assert db.path == ":memory:", "the other checks still get a database"
    assert db.conn.execute("select 1").fetchone()[0] == 1


def test_the_doctor_does_not_create_the_store_directories_either(tmp_path):
    from app.doctor import check_store
    from app.store import Store

    root = tmp_path / "store"
    store = Store.open(root, create=False)
    assert not root.exists()
    assert check_store(store, server=False, prefix=str(tmp_path)).state == "warn"
    assert not root.exists()
    Store.open(root)
    assert check_store(Store(root), server=False, prefix=str(tmp_path)).state == "ok"


# --- the submit rule has to name the address the app bound ---------------------

UFW_SUBMIT_VIRBR0_GATEWAY = UFW_WITH_RULES + ("8791/tcp on 192.168.122.1 on virbr0  ALLOW IN    192.168.122.0/24\n")
UFW_SUBMIT_HOSTGWAY = UFW_WITH_RULES + "8791/tcp on 172.17.0.1 on virbr0  ALLOW IN    192.168.122.0/24\n"


def test_a_submit_rule_for_another_address_is_not_this_submit_rule():
    """The guest posts to the address the app bound; a rule scoped elsewhere matches nothing."""
    lines = UFW_SUBMIT_VIRBR0_GATEWAY.splitlines()
    assert _rule_present(lines, 8791, "virbr0", "tcp")
    assert _rule_present(lines, 8791, "virbr0", "tcp", "192.168.122.1")
    assert not _rule_present(lines, 8791, "virbr0", "tcp", "172.17.0.1"), (
        "an app bound to the host-gateway address needs a rule for that destination"
    )
    assert _rule_present(UFW_SUBMIT_HOSTGWAY.splitlines(), 8791, "virbr0", "tcp", "172.17.0.1")


def test_the_submit_binding_is_judged_against_the_address_the_app_will_use():
    """The ufw rule that used to stand in for this is gone; the question it asked is still asked."""
    cfg = Config(bind="0.0.0.0", submit_port=8791, submit_host="192.168.122.1", vm_ip="192.168.122.91")

    def run(argv, published):
        cmd = " ".join(argv)
        if "docker ps -a" in cmd:
            return 0, "armarium-armarium-submit-1" if "armarium-submit" in cmd else "armarium-armarium-ui-1"
        if "docker port" in cmd:
            return 0, published if "armarium-ui" not in cmd else ""
        return (-1, "absent")

    wrong = check_published_bindings(lambda a: run(a, "8791/tcp -> 172.17.0.1:8791"), cfg)
    assert wrong.state == "fail" and "192.168.122.1" in wrong.detail, wrong.detail
    right = check_published_bindings(lambda a: run(a, "8791/tcp -> 192.168.122.1:8791"), cfg)
    assert right.state == "ok", right.detail


def test_the_manifest_is_found_in_the_checkout_and_not_beside_the_env_file(tmp_path):
    images = tmp_path / "checkout" / "deploy" / "guest" / "images"
    images.mkdir(parents=True)
    (images / "manifest.json").write_text(json.dumps({"image_version": "0.2.13", "guest": {"addr": "192.168.122.91"}}))
    secrets = tmp_path / "etc" / "armarium"
    secrets.mkdir(parents=True)
    (secrets / "armarium.env").write_text("ARMARIUM_VM_IP=192.168.122.91\n")

    cfg = Config(vm_ip="192.168.122.91", repo_env=str(secrets / "armarium.env"), repo_dir=str(tmp_path / "checkout"))
    found = check_guest_image_address(cfg)
    assert found.state == "ok", found.detail
    assert str(images / "manifest.json") in found.detail, "and it names the manifest it read"

    blind = check_guest_image_address(Config(vm_ip="192.168.122.91", repo_env=str(secrets / "armarium.env")))
    assert blind.state == "skip"
    assert "ARMARIUM_REPO" in blind.detail, "and the reason says which knob to set"


def test_the_edge_key_check_says_which_silence_it_is_hearing(tmp_path):
    from app.doctor import check_edge_key

    present = tmp_path / "armarium.env"
    present.write_text("ARMARIUM_EDGE_KEY=abc123\n")
    away = tmp_path / "no-such-panel.env"

    missing = check_edge_key(Config(edge_key="abc123", panel_env=str(away), repo_env=str(present)))
    assert missing.state == "skip"
    assert "no such file" in missing.detail and str(away) in missing.detail
    assert str(present) not in missing.detail, "the file that is there is not part of the reason"

    private = tmp_path / "panel.env"
    private.write_text("ARMARIUM_EDGE_KEY=abc123\n")
    private.chmod(0o000)
    try:
        private.read_text()
    except PermissionError:
        pass
    else:
        pytest.skip("running as a user that permissions cannot refuse")
    hidden = check_edge_key(Config(edge_key="abc123", panel_env=str(private), repo_env=str(present)))
    assert hidden.state == "skip"
    assert "not readable" in hidden.detail and str(private) in hidden.detail
    private.chmod(0o644)


def test_a_store_that_cannot_grow_is_a_failing_deployment(tmp_path):
    """`disk_space`: judged against a floor the caller names, because the box has whatever it has."""
    from app.store import Store

    store = Store.open(tmp_path / "store")
    assert check_disk(Config(min_free_gb=1), store).state == "ok"
    assert "floor 1 GB" in check_disk(Config(min_free_gb=1), store).detail
    tight = check_disk(Config(min_free_gb=100_000), store)
    assert tight.state == "fail" and "Purge an archived novel" in tight.detail
    assert check_disk(Config(min_free_gb=100_000), store, server=False).state == "warn"
    assert check_disk(Config(min_free_gb=0), store).state == "skip"
    assert check_disk(Config(min_free_gb=1), Store.open(tmp_path / "nothing", create=False)).state == "skip"
