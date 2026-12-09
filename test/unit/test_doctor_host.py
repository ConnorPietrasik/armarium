"""The host checks, answered by a stub instead of by a server.

Every one of these runs a command that exists only on the deployment box, so the offline suite answers
them. What is being tested is the *judgement* — which answer is ok, which is warn, which is a skip that
must not fail a run — and the shapes of real tool output are pasted in as they really print, including
the two column orders `ufw status` has been seen in.
"""

from __future__ import annotations

import getpass
import json
import os

import pytest

from app.doctor import check_disk
from app.doctor import check_worker as doctor_check_worker
from app.doctor_host import (
    _fwd_rule_present,
    _rule_present,
    _virsh_ip,
    check_guest_domain,
    check_guest_image_address,
    check_guest_network,
    check_state_dirs,
    check_systemd_unit,
    check_ufw,
    check_ui_edge_rule,
    check_unit_state_paths,
    check_vm_boot_unit,
    check_vm_egress_rule,
    host_checks,
    shell_runner,
)
from app.env import Config

#: ── captured, 2026-12-09, from a box where the guest is working ─────────────────────────
#: The whole point of these two is that they are what `ufw` (0.36.2) really prints, in both of its
#: printings, for the same rules. `ufw status` renders an ingress rule as a bare `ALLOW`; `verbose` renders
#: `ALLOW IN`. A matcher written against one of them fails on every real box served the other — which is
#: exactly what happened here, on a box whose two armarium rules were installed and whose doctor reported
#: both missing (see `_ALLOW_ACTION`). Everything above this block is hand-written shapes, including the
#: `ALLOW IN` columns, which is how 668 offline tests stayed green through it.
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

#: the same rules, `ufw status verbose`: same lines, and the ingress ones say `ALLOW IN`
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

#: the RUNBOOK's own first attempt, and the reason it is a fixture: `route allow` writes exactly this
#: `ALLOW FWD` line, it names port 53 and it names virbr0, and it delivers nothing to the host resolver
UFW_ROUTE_ALLOW_ONLY = """Status: active

To                         Action      From
--                         ------      ----
192.168.122.1 53           ALLOW FWD   Anywhere on virbr0         # armarium: guest DNS
192.168.122.1 8791         ALLOW FWD   192.168.122.0/24 on virbr0 # armarium: submits home
"""

#: `ufw status` on a box where the RUNBOOK's rules were applied, in the order this host prints them
UFW_WITH_RULES = """Status: active

To                         Action      From
--                         ------      ----
53/udp on 192.168.122.1 on virbr0  ALLOW IN    192.168.122.0/24
53/tcp on 192.168.122.1 on virbr0  ALLOW IN    192.168.122.0/24
8791/tcp on 192.168.122.1 on virbr0 ALLOW IN   192.168.122.0/24
"""

#: a rule added without a protocol covers both, and ufw prints it as a bare port
UFW_BARE_PORT_RULES = """Status: active

To                         Action      From
--                         ------      ----
53 on virbr0             ALLOW IN    192.168.122.0/24
8791 on virbr0           ALLOW IN    192.168.122.0/24
"""

#: the shape that must *not* satisfy the DNS check: a rule on the wrong interface, and one protocol only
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

#: The RUNBOOK's `ui-edge` rule — Traefik's container into a host process — in the printing plain
#: `ufw status` gives, which is what `deploy/setup.sh` reads. This is the shape Portcullis ships for its
#: own host-resident service (`allow from <edge subnet> to 172.17.0.1 port 8010 proto tcp`).
UFW_EDGE_RULE = """Status: active

To                         Action      From
--                         ------      ----
8790/tcp                   ALLOW       172.18.0.0/16                # armarium UI from the edge network
8791/tcp on virbr0         ALLOW IN    192.168.122.0/24             # armarium: submits home
"""

#: The same rule naming the subnet the edge used to be on. Portcullis's doctor fails on exactly this shape
#: ("allow from 172.17.0.0/16 to 172.17.0.1 port 8010 when docker edge is on a different range"), because a
#: stale rule is a second way in that reads as configured.
UFW_EDGE_RULE_STALE = """Status: active

To                         Action      From
--                         ------      ----
8790/tcp                   ALLOW       172.17.0.0/16                # armarium UI from the edge network
"""

#: A rule for the UI port with nothing on the From column: the shape that removes the only gate the app
#: applies to itself, and the one an operator reaches for when the scoped rule 502s and they want that to
#: stop. The agent-concurrency of it is invisible; the edge credential is the only thing left.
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


# --- the unit ----------------------------------------------------------------


def test_a_missing_unit_is_a_failure_not_a_skip():
    """An uninstalled unit is exactly the deployment that translates nothing, so it may not pass."""
    c = check_systemd_unit(stub(**{"list-unit-files": (0, "")}))
    assert c.state == "fail" and "setup.sh" in c.detail


def test_an_installed_but_stopped_unit_warns_and_a_failed_one_fails():
    run = stub(**{"list-unit-files": (0, "armarium.service enabled"), "is-active": (3, "inactive")})
    assert check_systemd_unit(run).state == "warn"
    run = stub(**{"list-unit-files": (0, "armarium.service enabled"), "is-active": (1, "failed")})
    c = check_systemd_unit(run)
    assert c.state == "fail" and "journalctl" in c.detail


def test_an_active_unit_is_ok_and_no_systemd_is_a_skip():
    run = stub(
        **{
            "list-unit-files": (0, "armarium.service enabled"),
            "is-active": (0, "active"),
            "show": (0, "Mon 2026-12-08 21:00:00 CET\narmarium"),
        }
    )
    assert check_systemd_unit(run).state == "ok"
    assert check_systemd_unit(stub()).state == "skip", "a laptop has no systemctl"


# --- the guest and its network -----------------------------------------------


def test_a_running_domain_is_ok_and_a_stopped_one_only_warns():
    assert check_guest_domain(stub(**{"dominfo": (0, "Id: 7\nState:           running")})).state == "ok"
    assert check_guest_domain(stub(**{"dominfo": (0, "State:           shut off")})).state == "warn"
    c = check_guest_domain(stub(**{"dominfo": (1, "error: failed to get domain 'x'")}))
    assert c.state == "fail" and "domain.xml" in c.detail


def test_a_session_uri_that_cannot_see_the_system_guest_is_a_skip():
    """`virsh` without root can answer "no such domain" about a guest that is running. That answer is a
    lie, and a doctor that prints it as FAIL teaches an operator to ignore the FAILs."""
    c = check_guest_domain(
        stub(**{"dominfo": (1, "error: failed to connect to the hypervisor: authentication failed")})
    )
    assert c.state == "skip" and "sudo" in c.detail


def test_the_baked_guest_address_is_compared_with_the_one_the_app_dials(tmp_path):
    """The address is rendered into the image at build time, so a moved `.env` is invisible everywhere
    except here: the domain reports `running`, the app dials an address nothing owns, and every dispatch
    times out. This is the one place the two facts are put next to each other."""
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
    assert c.state == "ok" and "192.168.122.1" in c.detail, (
        "the host address is read from libvirt, not from code"
    )
    off = stub(**{"net-info": (0, "Name: default\nActive: no\nAutostart: no"), "net-dumpxml": (0, NET_XML)})
    assert check_guest_network(off).state == "fail"
    noself = stub(
        **{"net-info": (0, "Name: default\nActive: yes\nAutostart: no"), "net-dumpxml": (0, NET_XML)}
    )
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
    """Per-protocol rules and a bare-port rule both answer the question; what matters is that the doctor
    reads what the firewall says rather than one exact way of saying it."""
    for shape in (UFW_WITH_RULES, UFW_BARE_PORT_RULES):
        run = stub(**{"ufw status": (0, shape), "net-dumpxml": (0, NET_XML)})
        checks = check_ufw(run, submit_port=8791)
        assert [c.state for c in checks] == ["ok", "ok", "ok"], [c.detail for c in checks]


def test_a_missing_rule_fails_and_names_the_port():
    run = stub(**{"ufw status": (0, UFW_WITHOUT_RULES), "net-dumpxml": (0, NET_XML)})
    dns, submit = check_ufw(run, submit_port=8791)[0], check_ufw(run, submit_port=8791)[-1]
    assert dns.state == "fail" and "virbr0" in dns.detail
    assert submit.state == "fail" and "8791" in submit.detail


def test_a_rule_on_the_wrong_interface_or_the_wrong_protocol_is_no_rule():
    run = stub(**{"ufw status": (0, UFW_HALF_A_RULE), "net-dumpxml": (0, NET_XML)})
    tcp, udp, submit = check_ufw(run, submit_port=8791)
    assert tcp.state == "fail", "53/tcp with no `on virbr0` is a rule for traffic that never arrives this way"
    assert udp.state == "ok"
    assert submit.state == "fail"


def test_an_inactive_firewall_and_an_unreadable_one_are_not_failures():
    off = stub(**{"ufw status": (0, "Status: inactive")})
    assert [c.state for c in check_ufw(off, submit_port=8791)] == ["warn", "warn"]
    root = stub(**{"ufw status": (1, "ERROR: You need to be root to run this script")})
    assert all(c.state == "skip" for c in check_ufw(root, submit_port=8791))
    assert all(c.state == "skip" for c in check_ufw(stub(), submit_port=8791))


def test_a_rule_is_matched_by_port_and_interface_not_by_line_shape():
    assert _rule_present(["53/udp on virbr0   ALLOW IN   any"], 53, "virbr0", "udp")
    assert _rule_present(["53 on virbr0   ALLOW IN   any"], 53, "virbr0", "udp"), (
        "a bare port is both protocols"
    )
    assert _rule_present(["53/tcp on virbr0   ALLOW IN   any"], 53, "virbr0", "udp") is False, (
        "tcp is not udp: matching the number alone passes a box that has one of the two, which is the"
        " shape of the bug where guest DNS-over-tcp works and every lookup still fails"
    )
    assert _rule_present(["1053/tcp on virbr0   ALLOW IN   any"], 53, "virbr0", "tcp") is False, (
        "not a substring"
    )
    assert _rule_present(["8791/tcp   ALLOW IN   any"], 8791, "virbr0", "tcp") is False, "no virbr0, no rule"
    assert _rule_present(["53/tcp on virbr0  DENY IN  any"], 53, "virbr0", "tcp") is False
    assert _rule_present(["53/tcp on virbr0   ALLOW IN   any"], 53, "br0", "tcp") is False, (
        "`br0` is a substring of `virbr0`: the interface is matched as a word or the doctor certifies"
        " an interface this box does not have"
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


def test_both_real_printings_pass_the_firewall_checks():
    """The regression this whole block exists for.

    Captured `ufw status` and captured `ufw status verbose`, same box, same rules. The matcher used to
    require the words `allow in`, which only the second one prints, so on the running host
    `ufw_guest_dns` and `ufw_submit_port` both FAILED against rules that were installed and working — and
    every fixture in this file was written from `numbered`, so nothing here could see it. A doctor that
    fails a healthy box is worse than one that passes a broken one: the operator is told to add a second
    rule, and the first real lesson they learn about this deployment is that its checks are noise.
    """
    for shape in (UFW_PLAIN_STATUS, UFW_VERBOSE_STATUS):
        run = stub(**{"ufw status": (0, shape), "net-dumpxml": (0, NET_XML)})
        checks = check_ufw(run, submit_port=8791)
        assert [c.name for c in checks] == ["ufw_guest_dns", "ufw_guest_dns", "ufw_submit_port"]
        assert [c.state for c in checks] == ["ok", "ok", "ok"], [c.detail for c in checks]


def test_a_route_allow_rule_answers_none_of_the_three_questions():
    """`ufw route allow` is the command this RUNBOOK used to carry, and it writes an `ALLOW FWD` line that
    names the port and the bridge. It is FORWARD: the DNS lookup and the submit POST are *delivered* to the
    host, so they die in INPUT and the rule matches nothing. The doctor must read a `route allow` box as
    missing rules, because that is what it is."""
    run = stub(**{"ufw status": (0, UFW_ROUTE_ALLOW_ONLY), "net-dumpxml": (0, NET_XML)})
    checks = check_ufw(run, submit_port=8791)
    assert [c.state for c in checks] == ["fail", "fail", "fail"], [c.detail for c in checks]


def test_the_shell_helper_and_the_doctor_answer_the_firewall_the_same_way():
    """`deploy/setup.sh` asks `deploy/ufw_rule.sh` before it adds a rule; the doctor asks
    `app.doctor_host._rule_present`. Two implementations of one rule, so they are fed the same captured
    output here and any disagreement fails — a shell grep and a Python matcher drifting apart is how a
    re-run of setup.sh offers to add a firewall rule that is already there."""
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
            # the UI rule: no interface to name, and the source range is the whole question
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


def test_the_edge_container_needs_its_own_ingress_rule_and_nothing_wrote_it():
    """Traefik is a container and the app is a host process, so a request for the public hostname is a
    connection from the docker segment into a `DROP` INPUT chain — the same reason the guest's two rules
    exist, pointing the other way. Portcullis ships exactly such a rule for its own host-resident service
    (`allow from <edge subnet> to 172.17.0.1 port 8010 proto tcp`) over this same network, and its doctor
    fails when that rule is missing, so "the panel admits the containers, it will admit this one" was never
    going to be true. What this check exists to name is a 502 with nothing in the app's log and a
    `/healthz` that answers from the host: `ui-edge` and the route look identical from every screen this
    app has, and only one of them is a firewall."""
    cfg = Config(bind="172.18.0.1", port=8790, edge_subnet="172.18.0.0/16", edge_key="k" * 40)
    shape = "ok"

    def run(argv):
        cmd = " ".join(argv)
        if "docker network inspect" in cmd:
            return 0, "172.18.0.0/16\n"
        if "ufw status" in cmd:
            return 0, {"ok": UFW_EDGE_RULE, "stale": UFW_EDGE_RULE_STALE, "wide": UFW_EDGE_RULE_WIDE}[shape]
        return (-1, f"{argv[0]} is not installed here")

    for shape, state, needle in (
        ("ok", "ok", "172.18.0.0/16"),
        ("stale", "fail", "not the edge segment"),
        ("wide", "fail", "Anywhere"),
    ):
        out = check_ui_edge_rule(run, cfg)
        assert out.state == state, (shape, out.detail)
        assert needle in out.detail, (shape, out.detail)


def test_the_edge_rule_is_not_asked_of_a_box_that_refuses_the_edge_by_binding_loopback():
    """Before step 6 the app *must* be loopback-only (rule 1, and `main.build` enforces it), and a red
    firewall line in that state teaches an operator to ignore the doctor. Same reasoning as
    `check_ufw_submit_port`, which skips rather than fails when there is no address it can name."""
    out = check_ui_edge_rule(lambda argv: (0, UFW_EDGE_RULE), Config(bind="127.0.0.1", port=8790))
    assert out.state == "skip", out.detail
    assert "the app binds 127.0.0.1" in out.detail and "the bind, not the firewall" in out.detail

    # a doctor run without root cannot read the firewall, and "I could not look" must not read as "no rule"
    out = check_ui_edge_rule(
        lambda argv: (1, "ERROR: could not run iptables: run me as root"),
        Config(bind="172.18.0.1", port=8790, edge_subnet="172.18.0.0/16", edge_key="k" * 40),
    )
    assert out.state == "skip" and "root" in out.detail, out.detail

    # and a box where ufw says it is off, with a bind that is meant to be routed: "off" is not a rule, and
    # the docker defaults could be allowing the edge today and not after the next reboot
    out = check_ui_edge_rule(
        lambda argv: (0, "Status: inactive"),
        Config(bind="172.18.0.1", port=8790, edge_subnet="172.18.0.0/16", edge_key="k" * 40),
    )
    assert out.state == "warn" and "inactive" in out.detail, out.detail


def test_the_edge_range_comes_from_docker_when_docker_answers_and_from_the_env_when_it_does_not():
    """This fleet's `edge` network sits on an *auto*-subnet, so the range `ARMARIUM_EDGE_SUBNET` ships with
    (docker0's) is not necessarily the range the proxy is on. Asking docker first is the difference between
    a rule that admits Traefik and a rule scoped to a network nobody lives on — and the check says which of
    the two it believed, because a rule that admits nobody reads as configured."""
    cfg = Config(bind="172.18.0.1", port=8790, edge_subnet="172.17.0.0/16", edge_key="k" * 40)
    seen: list[str] = []

    def run(argv):
        cmd = " ".join(argv)
        seen.append(cmd)
        if "docker network inspect" in cmd:
            return 0, "172.18.0.0/16\n"
        return (0, UFW_EDGE_RULE) if "ufw status" in cmd else (-1, "absent")

    out = check_ui_edge_rule(run, cfg)
    assert out.state == "ok", out.detail
    assert "the live 'edge' network" in out.detail, out.detail
    assert not any("172.17.0.0/16" in c for c in seen), "the env range must not be consulted at all"

    def no_docker(argv):
        cmd = " ".join(argv)
        if "docker network inspect" in cmd:
            return 1, "Error: No such network: edge"
        return (0, UFW_EDGE_RULE_STALE) if "ufw status" in cmd else (-1, "absent")

    # a box where docker has no such network (or is not installed) falls back to the env, and the report
    # has to say so: the number it is holding is a guess the operator wrote, not a fact about the kernel
    env_only = Config(bind="172.18.0.1", port=8790, edge_subnet="172.19.0.0/16", edge_key="k" * 40)
    out = check_ui_edge_rule(no_docker, env_only)
    assert out.state == "fail", out.detail
    assert "ARMARIUM_EDGE_SUBNET" in out.detail, out.detail

    # and with neither source there is no range to require, which is a skip and not a red line
    blind = Config(bind="172.18.0.1", port=8790, edge_subnet="", edge_key="k" * 40)
    out = check_ui_edge_rule(no_docker, blind)
    assert out.state == "skip" and "no edge range" in out.detail, out.detail


# --- who owns the state ------------------------------------------------------


def test_state_directories_are_checked_for_the_user_they_are_written_by(tmp_path):
    cfg = Config(
        db_path=str(tmp_path / "state" / "armarium.sqlite3"),
        store_root=str(tmp_path / "store"),
        adapter_dir=str(tmp_path / "adapters"),
        library_root=str(tmp_path / "library"),
    )
    for d in (tmp_path / "state", tmp_path / "store", tmp_path / "adapters", tmp_path / "library"):
        d.mkdir()
    me = getpass.getuser()
    assert check_state_dirs(cfg, user=me).state == "ok"
    assert check_state_dirs(cfg, user="nobody-here").state == "warn"
    os.chmod(tmp_path / "store", 0o757)
    assert "world-writable" in check_state_dirs(cfg, user=me).detail
    (tmp_path / "library").rmdir()
    assert "missing" in check_state_dirs(cfg, user=me).detail


def test_state_ownership_is_skipped_without_configuration():
    assert check_state_dirs(Config()).state == "skip"


# --- what the unit grants ------------------------------------------------------


def _state_cfg(tmp_path, **kw) -> Config:
    return Config(
        db_path=str(tmp_path / "state" / "armarium.sqlite3"),
        store_root=str(tmp_path / "store"),
        adapter_dir=str(tmp_path / "adapters"),
        library_root=str(tmp_path / "library"),
        **kw,
    )


def test_a_unit_that_cannot_write_its_own_state_is_a_failure(tmp_path):
    """`.env` moved the store and nobody re-ran setup.sh, so the drop-in still names the old one.

    `ProtectSystem=strict` means the service then starts, binds both ports, answers `/healthz` and
    cannot write a byte — and `check_state_dirs` reports OK because the directory is owned correctly.
    """
    cfg = _state_cfg(tmp_path)
    run = stub(
        **{
            "is-active": (0, "active"),
            "show": (0, f"ReadWritePaths=/opt/armarium-repo/var {tmp_path}/store\nProtectSystem=strict\n"),
        }
    )
    c = check_unit_state_paths(run, cfg)
    assert c.state == "fail", c.detail
    assert "adapters" in c.detail and "library" in c.detail and "setup.sh" in c.detail

    whole = stub(
        **{
            "is-active": (0, "active"),
            "show": (0, f"ReadWritePaths=/opt/armarium-repo/var {tmp_path}\nProtectSystem=strict\n"),
        }
    )
    assert check_unit_state_paths(whole, cfg).state == "ok", check_unit_state_paths(whole, cfg).detail


def test_a_unit_without_the_sandbox_or_without_systemd_does_not_fail_a_deployment(tmp_path):
    cfg = _state_cfg(tmp_path)
    # No ProtectSystem=strict: the drop-in is decoration, and saying "fail" here would be a false alarm
    # about a box whose filesystem is not fenced off at all.
    loose = stub(**{"is-active": (0, "active"), "show": (0, "ProtectSystem=no\n")})
    assert check_unit_state_paths(loose, cfg).state == "ok"
    # a laptop: no systemctl, or the unit not running (the doctor's own host checks skip for the same reason)
    assert check_unit_state_paths(stub(), cfg).state == "skip"
    stopped = stub(**{"is-active": (3, "inactive")})
    assert check_unit_state_paths(stopped, cfg).state == "skip"
    assert check_unit_state_paths(stub(**{"is-active": (0, "active")}), Config()).state == "skip"


# --- the queue loop's heartbeat ----------------------------------------------


def test_the_doctor_asks_when_the_worker_last_passed(db):
    from app import repo

    assert doctor_check_worker(db).state == "warn"
    db.set_setting("worker_heartbeat", {"at": 1.0, "worker": "host:1:2"})
    c = doctor_check_worker(db)
    assert c.state == "warn" and "stopped" in c.detail
    db.set_setting("worker_heartbeat", {"at": repo.now(), "worker": "host:1:2"})
    c = doctor_check_worker(db)
    assert c.state == "ok" and "host:1:2" in c.detail


def test_a_non_dict_heartbeat_is_treated_as_none(db):
    """A setting written by an older app, or by hand, must not raise inside a read-only check."""
    db.set_setting("worker_heartbeat", "yesterday")
    assert doctor_check_worker(db).state == "warn"


# --- the whole host section --------------------------------------------------


def test_the_host_section_reports_every_check_and_never_raises(tmp_path):
    """On a laptop with none of the tools, everything skips or fails cleanly; the doctor's own rollup has
    to survive that, and `shell_runner` must be the default so nobody runs the suite with real commands."""
    cfg = Config(db_path=str(tmp_path / "db.sqlite3"), store_root=str(tmp_path / "store"))
    checks = host_checks(cfg, run=stub())
    names = [c.name for c in checks]
    assert {"systemd_unit", "guest_domain", "guest_network", "ufw_guest_dns", "ufw_submit_port"} <= set(names)
    for c in checks:
        assert c.state in ("ok", "warn", "fail", "skip")
    assert host_checks(cfg, run=shell_runner)[0].name == "systemd_unit"


# --- the one rule that lets the guest reach the internet ----------------------

#: the two ingress rules are present and nothing is forwarded: the guest can be told it is healthy
#: (it answers `/guest/healthz`) while every site it asks for times out
UFW_INGRESS_ONLY = UFW_WITH_RULES
UFW_GUEST_EGRESS = UFW_WITH_RULES + "Any                        ALLOW FWD    192.168.122.91\n"
#: somebody else's VM has an egress rule. That is not this guest's, and an `ALLOW FWD` line anywhere
#: is exactly the false positive a whole-output grep would give.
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
        "the two fixes the RUNBOOK names, because either one alone may be the missing half"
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
    """A rule documented in DESIGN.md and in the RUNBOOK and answered by no code is the worst kind of
    check: every reader of that table believes the guest's egress is watched."""
    names = [c.name for c in host_checks(Config(vm_ip="192.168.122.91"), run=stub())]
    assert "vm_egress_rule" in names


def test_every_check_the_runbook_table_promises_exists():
    """Step 8's table is the deploy gate's own documentation, and it had drifted.

    It promised `vm_boot_unit` for a month while no such check was written, and it printed the names of
    three checks under different names than the doctor reports — so an operator reading a red line off
    the screen could not find it in the table, which is how a table stops being believed. The table is in
    the deploy doc and the names are in code; only a test holds the two together.
    """
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    sources = "\n".join(
        (root / p).read_text(encoding="utf-8") for p in ("app/doctor.py", "app/doctor_host.py")
    )
    emitted = set(re.findall(r'Check\(\s*"([a-z_]+)"', sources))
    assert emitted, "the doctor's checks stopped looking like checks; this test needs updating too"

    runbook = (root / "deploy" / "portcullis" / "RUNBOOK.md").read_text(encoding="utf-8")
    step8 = runbook.split("## Step 8")[1].split("\n## Step 9")[0]
    named: set[str] = set()
    for line in step8.splitlines():
        if not line.startswith("|"):
            continue
        first = line.split("|")[1].strip().strip("`*")
        for token in re.split(r"[,/]", first):
            token = token.strip().strip("`*")
            # Every check name this doctor emits has an underscore in it; the prose in the first column
            # of a few rows does not, and matching it would turn the label "adapters" into a promise.
            if re.fullmatch(r"[a-z][a-z]*_[a-z_]+", token):
                named.add(token)
    assert len(named) > 10, f"did not find the table to check: {sorted(named)}"
    missing = sorted(named - emitted)
    assert not missing, f"the RUNBOOK promises checks that do not exist: {missing}"


def test_the_guest_is_started_again_after_a_reboot():
    """`enabled` is the only word that means the guest comes back; libvirt's own autostart fires too
    early for it to be the answer, and a `shut off` domain after a reboot reads as a busy queue."""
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
    """A root-owned database in a directory the service user owns is the failure the whole tree of
    directories being right does not catch — and `deploy/doctor.sh` runs as root by design."""
    me = getpass.getuser()
    cfg = Config(
        db_path=str(tmp_path / "armarium.sqlite3"),
        store_root=str(tmp_path / "store"),
        adapter_dir=str(tmp_path / "adapters"),
    )
    (tmp_path / "store").mkdir()
    (tmp_path / "adapters").mkdir()
    db_file = tmp_path / "armarium.sqlite3"
    db_file.write_text("x", encoding="utf-8")
    assert check_state_dirs(cfg, user=me).state == "ok"
    db_file.chmod(0o666)
    got = check_state_dirs(cfg, user=me)
    assert got.state != "ok" and "armarium.sqlite3" in got.detail


# --- the doctor never lays down the state it is only asked about ---------------


def test_the_doctor_does_not_create_the_database_it_is_only_asked_about(tmp_path):
    """`deploy/doctor.sh` says run it as root, and the unit runs as `armarium`.

    Opening a missing SQLite path read-write *creates* it — root-owned, in a directory the service
    owns, at the exact moment the RUNBOOK tells the operator to run the doctor and then start the
    service. The service then binds both ports, answers `/healthz`, and cannot write its own queue.
    """
    from app.doctor import open_reported_db

    cfg = Config(db_path=str(tmp_path / "armarium.sqlite3"))
    db, missing = open_reported_db(cfg)
    assert missing is not None and missing.state == "warn", (
        '"not yet" is the state a fresh install is in when the doctor is first run, so it is said '
        "and not failed — but it is never silently fixed by creating the file as the wrong user"
    )
    assert "systemctl start" in missing.detail
    assert not (tmp_path / "armarium.sqlite3").exists(), "the doctor created the database the service owns"
    assert db.conn.execute("select 1").fetchone()[0] == 1, "the other checks still get a database"

    db_file = tmp_path / "armarium.sqlite3"
    db_file.write_bytes(b"")
    db, missing = open_reported_db(cfg)
    assert missing is None and db.path == str(db_file)


def test_the_doctor_does_not_create_the_store_directories_either(tmp_path):
    """`Store` makes its kind directories on construction, which is right for the app and wrong for a
    root-run doctor: thirteen root-owned directories inside a store the service user owns."""
    from app.doctor import check_store
    from app.store import Store

    root = tmp_path / "store"
    store = Store.open(root, create=False)
    assert not root.exists()
    assert check_store(store, server=False, prefix=str(tmp_path)).state == "warn"
    assert not root.exists()
    Store.open(root)  # the app's own construction does create it
    assert check_store(Store(root), server=False, prefix=str(tmp_path)).state == "ok"


# --- the submit rule has to name the address the app bound ---------------------

#: the app on the docker host-gateway address, so the guest's packets are addressed there even
#: though they arrive on virbr0 — and the bridge-gateway rule below is then worth nothing
UFW_SUBMIT_VIRBR0_GATEWAY = UFW_WITH_RULES + (
    "8791/tcp on 192.168.122.1 on virbr0  ALLOW IN    192.168.122.0/24\n"
)
UFW_SUBMIT_HOSTGWAY = UFW_WITH_RULES + "8791/tcp on 172.17.0.1 on virbr0  ALLOW IN    192.168.122.0/24\n"


def test_a_submit_rule_for_another_address_is_not_this_submit_rule():
    """The guest posts to the address the app bound; a rule scoped elsewhere matches nothing.

    The source really is the guest's network here, so the interface alone says "yes" about a rule that
    will drop every packet: `ufw status numbered` shows a line that reads exactly like the one the
    RUNBOOK tells you to write, and the Operations page shows scrapes failing to come home.
    """
    lines = UFW_SUBMIT_VIRBR0_GATEWAY.splitlines()
    assert _rule_present(lines, 8791, "virbr0", "tcp")
    assert _rule_present(lines, 8791, "virbr0", "tcp", "192.168.122.1")
    assert not _rule_present(lines, 8791, "virbr0", "tcp", "172.17.0.1"), (
        "an app bound to the host-gateway address needs a rule for that destination"
    )
    assert _rule_present(UFW_SUBMIT_HOSTGWAY.splitlines(), 8791, "virbr0", "tcp", "172.17.0.1")


def test_ufw_submit_port_is_asked_about_the_address_the_app_will_use():
    """`host_checks` passes the derived submit host down, or the check answers a question nobody asked."""
    cfg = Config(bind="172.17.0.1", submit_port=8791, vm_ip="192.168.122.91")
    run = stub(**{"ufw status": (0, UFW_SUBMIT_VIRBR0_GATEWAY), "ufw status verbose": (0, "")})
    names = {
        c.name: c
        for c in check_ufw(
            run,
            submit_port=cfg.submit_port,
            submit_dest=cfg.submit_url()[0].split("://", 1)[-1].rsplit(":", 1)[0],
        )
    }
    assert names["ufw_submit_port"].state == "fail"
    assert "172.17.0.1" in names["ufw_submit_port"].detail
    bound = check_ufw(run, submit_port=cfg.submit_port, submit_dest="192.168.122.1")
    assert {c.name: c.state for c in bound}["ufw_submit_port"] == "ok"


def test_the_manifest_is_found_in_the_checkout_and_not_beside_the_env_file(tmp_path):
    """`ARMARIUM_REPO` is a directory and `ARMARIUM_REPO_ENV` is a file, and a server that keeps its
    secrets outside the checkout (`setup.sh --env /etc/armarium/armarium.env`, the RUNBOOK's shape) puts
    them in two different places. Deriving one from the other sent this check looking for
    `/etc/deploy/guest/images/manifest.json`, where it SKIPs — so the address baked into the guest's disk
    went un-compared against the address the app dials, which is rule 40's own failure wearing a skip: the
    domain reports `running` and every dispatch to it times out."""
    images = tmp_path / "checkout" / "deploy" / "guest" / "images"
    images.mkdir(parents=True)
    (images / "manifest.json").write_text(
        json.dumps({"image_version": "0.2.13", "guest": {"addr": "192.168.122.91"}})
    )
    secrets = tmp_path / "etc" / "armarium"
    secrets.mkdir(parents=True)
    (secrets / "armarium.env").write_text("ARMARIUM_VM_IP=192.168.122.91\n")

    cfg = Config(
        vm_ip="192.168.122.91", repo_env=str(secrets / "armarium.env"), repo_dir=str(tmp_path / "checkout")
    )
    found = check_guest_image_address(cfg)
    assert found.state == "ok", found.detail
    assert str(images / "manifest.json") in found.detail, "and it names the manifest it read (rule 56)"

    # the same settings without the checkout named: the old behaviour, a skip that reads as "no image here"
    blind = check_guest_image_address(Config(vm_ip="192.168.122.91", repo_env=str(secrets / "armarium.env")))
    assert blind.state == "skip"
    assert "ARMARIUM_REPO" in blind.detail, "and the reason says which knob to set"


def test_the_edge_key_check_says_which_silence_it_is_hearing(tmp_path):
    """`not readable here` about a file that does not exist sends an operator to `chmod`, on the wrong
    file, on a box that has not merged the panel fragments yet — and this is the only check that answers
    the question a first deploy cannot answer for itself, so it has to name which of the two files is
    missing and which is merely private."""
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
    """`disk_space`: judged against a floor the caller names, because the box has whatever it has.

    The store is immutable for the life of a novel (rule 4) and a fix round writes a new candidate instead
    of editing one, so the tree only grows; nothing truncates a chapter to fit (rule 12). A full disk is
    therefore a *failed job that already spent its model tokens*, reported as a translation problem, and
    `/healthz` had been printing the raw number next to no threshold for months. `fail` is reserved for a
    box that claims to be the server (rule 40), so the same reading is amber under `--local`.
    """
    from app.store import Store

    store = Store.open(tmp_path / "store")
    assert check_disk(Config(min_free_gb=1), store).state == "ok"
    assert "floor 1 GB" in check_disk(Config(min_free_gb=1), store).detail
    tight = check_disk(Config(min_free_gb=100_000), store)
    assert tight.state == "fail" and "Purge an archived novel" in tight.detail
    assert check_disk(Config(min_free_gb=100_000), store, server=False).state == "warn"
    # A floor of 0 is not a very strict floor; it is the operator saying "do not judge this", and it says
    # so rather than passing. A store that does not exist yet is measured by nothing.
    assert check_disk(Config(min_free_gb=0), store).state == "skip"
    assert check_disk(Config(min_free_gb=1), Store.open(tmp_path / "nothing", create=False)).state == "skip"
