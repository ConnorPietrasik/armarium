"""The host checks, answered by a stub instead of by a server.

Every one of these runs a command that exists only on the deployment box, so the offline suite answers
them. What is being tested is the *judgement* — which answer is ok, which is warn, which is a skip that
must not fail a run — and the shapes of real tool output are pasted in as they really print, including
the two column orders `ufw status` has been seen in.
"""

from __future__ import annotations

import getpass
import os

from app.doctor import check_worker as doctor_check_worker
from app.doctor_host import (
    _rule_present,
    _virsh_ip,
    check_guest_domain,
    check_guest_network,
    check_state_dirs,
    check_systemd_unit,
    check_ufw,
    host_checks,
    shell_runner,
)
from app.env import Config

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
