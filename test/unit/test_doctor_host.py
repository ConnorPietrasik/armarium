"""The host checks, answered by a stub instead of by a server."""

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


def test_both_real_printings_pass_the_firewall_checks():
    for shape in (UFW_PLAIN_STATUS, UFW_VERBOSE_STATUS):
        run = stub(**{"ufw status": (0, shape), "net-dumpxml": (0, NET_XML)})
        checks = check_ufw(run, submit_port=8791)
        assert [c.name for c in checks] == ["ufw_guest_dns", "ufw_guest_dns", "ufw_submit_port"]
        assert [c.state for c in checks] == ["ok", "ok", "ok"], [c.detail for c in checks]


def test_a_route_allow_rule_answers_none_of_the_three_questions():
    run = stub(**{"ufw status": (0, UFW_ROUTE_ALLOW_ONLY), "net-dumpxml": (0, NET_XML)})
    checks = check_ufw(run, submit_port=8791)
    assert [c.state for c in checks] == ["fail", "fail", "fail"], [c.detail for c in checks]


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


def test_the_edge_container_needs_its_own_ingress_rule_and_nothing_wrote_it():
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
    out = check_ui_edge_rule(lambda argv: (0, UFW_EDGE_RULE), Config(bind="127.0.0.1", port=8790))
    assert out.state == "skip", out.detail
    assert "the app binds 127.0.0.1" in out.detail and "the bind, not the firewall" in out.detail

    out = check_ui_edge_rule(
        lambda argv: (1, "ERROR: could not run iptables: run me as root"),
        Config(bind="172.18.0.1", port=8790, edge_subnet="172.18.0.0/16", edge_key="k" * 40),
    )
    assert out.state == "skip" and "root" in out.detail, out.detail

    out = check_ui_edge_rule(
        lambda argv: (0, "Status: inactive"),
        Config(bind="172.18.0.1", port=8790, edge_subnet="172.18.0.0/16", edge_key="k" * 40),
    )
    assert out.state == "warn" and "inactive" in out.detail, out.detail


def test_the_edge_range_comes_from_docker_when_docker_answers_and_from_the_env_when_it_does_not():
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

    env_only = Config(bind="172.18.0.1", port=8790, edge_subnet="172.19.0.0/16", edge_key="k" * 40)
    out = check_ui_edge_rule(no_docker, env_only)
    assert out.state == "fail", out.detail
    assert "ARMARIUM_EDGE_SUBNET" in out.detail, out.detail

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
    loose = stub(**{"is-active": (0, "active"), "show": (0, "ProtectSystem=no\n")})
    assert check_unit_state_paths(loose, cfg).state == "ok"
    assert check_unit_state_paths(stub(), cfg).state == "skip"
    stopped = stub(**{"is-active": (3, "inactive")})
    assert check_unit_state_paths(stopped, cfg).state == "skip"
    assert check_unit_state_paths(stub(**{"is-active": (0, "active")}), Config()).state == "skip"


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


# --- the whole host section --------------------------------------------------


def test_the_host_section_reports_every_check_and_never_raises(tmp_path):
    cfg = Config(db_path=str(tmp_path / "db.sqlite3"), store_root=str(tmp_path / "store"))
    checks = host_checks(cfg, run=stub())
    names = [c.name for c in checks]
    assert {"systemd_unit", "guest_domain", "guest_network", "ufw_guest_dns", "ufw_submit_port"} <= set(names)
    for c in checks:
        assert c.state in ("ok", "warn", "fail", "skip")
    assert host_checks(cfg, run=shell_runner)[0].name == "systemd_unit"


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
    """`deploy/doctor.sh` says run it as root, and the unit runs as `armarium`."""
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
