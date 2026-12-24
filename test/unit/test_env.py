"""`Config` as the only place an address, a port or a path is decided."""

from __future__ import annotations

from app.doctor import check_submit_address, check_traefik
from app.env import Config


def test_the_submit_url_is_the_address_the_app_listens_on():
    """The listener is bound to `ARMARIUM_BIND`, so that is the only address worth sending the guest to."""
    cfg = Config(bind="192.168.122.1", submit_port=8791)
    url, problem = cfg.submit_url()
    assert url == "http://192.168.122.1:8791" and problem == ""


def test_an_explicit_submit_host_beats_the_bind():
    """The server's two audiences arrive on two bridges: Traefik on docker's, the guest on virbr0."""
    cfg = Config(bind="172.17.0.1", submit_host="192.168.122.1", submit_port=8791)
    assert cfg.submit_url()[0] == "http://192.168.122.1:8791"


def test_a_wildcard_bind_is_refused_rather_than_turned_into_a_url():
    """`http://0.0.0.0:8791` typed inside the guest is the guest's own door."""
    for wildcard in ("0.0.0.0", "::"):
        url, problem = Config(bind=wildcard).submit_url()
        assert url == "" and "the guest itself" in problem, problem
        fixed = Config(bind=wildcard, submit_host="192.168.122.1")
        assert fixed.submit_url() == ("http://192.168.122.1:8791", "")


def test_an_ipv6_literal_gets_its_brackets():
    assert Config(bind="fe80::1%virbr0").submit_url()[0].startswith("http://[fe80::1%virbr0]:")


def test_the_doctor_says_where_the_guest_is_told_to_submit():
    ok = check_submit_address(Config(bind="192.168.122.1", vm_ip="192.168.122.91"))
    assert ok.state == "ok" and "http://192.168.122.1:8791" in ok.detail

    loopback = check_submit_address(Config(bind="127.0.0.1", vm_ip="192.168.122.91"))
    assert loopback.state == "warn" and "is the guest itself" in loopback.detail, (
        "a guest configured on a box that binds loopback can never report anything — the fresh-install "
        "state before the edge merge, so it is said with its consequence and not failed"
    )
    assert check_submit_address(Config(bind="127.0.0.1")).state == "skip", "no guest, nothing to reach"

    wildcard = check_submit_address(Config(bind="0.0.0.0", vm_ip="192.168.122.91"))
    assert wildcard.state == "fail" and "ARMARIUM_SUBMIT_HOST" in wildcard.detail
    assert check_submit_address(Config(bind="0.0.0.0")).state == "warn"


# --- where the edge points ---------------------------------------------------


def _route(tmp_path, upstream: str, *, port: int | None = None) -> str:
    """A deployed `armarium.yml` holding one upstream, in a directory of its own; returns that directory."""
    port = port if port is not None else Config().port
    d = tmp_path / f"d{abs(hash((upstream, port)))}"
    d.mkdir(parents=True, exist_ok=True)
    (d / "armarium.yml").write_text(
        "http:\n  routers:\n    armarium:\n      entryPoints: [websecure]\n"
        f"      service: armarium\n  services:\n    armarium:\n      loadBalancer:\n        servers:\n"
        f'          - url: "http://{upstream}:{port}"\n',
        encoding="utf-8",
    )
    return str(d)


def test_no_route_file_is_a_dev_box_not_a_failure(tmp_path):
    assert check_traefik(Config(traefik_dynamic=str(tmp_path / "absent"))).state == "skip"


def test_a_route_may_not_point_at_an_address_the_app_does_not_listen_on(tmp_path):
    """The route dials a service name now; an address upstream only arises if someone writes one."""
    dyn = _route(tmp_path, "10.0.0.5")
    got = check_traefik(Config(traefik_dynamic=dyn, bind="10.0.0.5"))
    assert got.state == "ok" and "ARMARIUM_BIND" in got.detail, got.detail

    drift = check_traefik(Config(traefik_dynamic=dyn, bind="10.0.0.9"))
    assert drift.state == "warn" and "10.0.0.5" in drift.detail and "10.0.0.9" in drift.detail
    assert "502" in drift.detail, "and the symptom is named, because that is what the operator is looking at"

    wildcard = check_traefik(Config(traefik_dynamic=dyn, bind="0.0.0.0"))
    assert wildcard.state == "ok", "a wildcard bind covers the address the route dials"

    named = check_traefik(Config(traefik_dynamic=_route(tmp_path, "armarium-host")))
    assert named.state == "ok" and "(a name)" in named.detail, (
        "a hostname upstream cannot be compared with ARMARIUM_BIND from here; saying what was seen beats guessing at it"
    )


def test_a_route_dialling_loopback_is_the_container_dialling_itself(tmp_path):
    """`127.0.0.1` in the route file is Traefik's own loopback, not the host's."""
    got = check_traefik(Config(traefik_dynamic=_route(tmp_path, "127.0.0.1"), bind="10.0.0.5"))
    assert got.state == "warn" and "container" in got.detail and "502" in got.detail, got.detail


def test_a_route_dialling_the_wrong_port_or_a_placeholder_fails(tmp_path):
    """The route file is substituted by hand, so a leftover marker is the operator's mistake, not the panel's."""
    for marker in ("REPLACE_ME_HOST", "__ARMARIUM_HOST__"):
        got = check_traefik(Config(traefik_dynamic=_route(tmp_path, marker), bind="10.0.0.5"))
        assert got.state == "fail" and marker in got.detail, (marker, got.detail)

    wrong = check_traefik(Config(traefik_dynamic=_route(tmp_path, "10.0.0.5", port=9999), bind="10.0.0.5"))
    assert wrong.state == "fail" and "9999" in wrong.detail, wrong.detail


def test_the_queue_loop_counts_come_from_the_environment():
    """Scrape loops come from the environment, never zero; agent loops come from the box's
    `agent_concurrency`, so with no database to read they fall back to the default of 2."""
    base = {"ARMARIUM_DB": "/tmp/a.sqlite3", "ARMARIUM_STORE": "/tmp/store"}
    cfg = Config.from_env({**base, "ARMARIUM_SCRAPE_LOOPS": "3"})
    assert cfg.loop_counts() == {"scrape": 3, "agent": 2}

    for junk in ("", "many", "2.5"):
        assert Config.from_env({**base, "ARMARIUM_SCRAPE_LOOPS": junk}).loop_counts() == {"scrape": 2, "agent": 2}, junk

    assert Config.from_env({**base, "ARMARIUM_SCRAPE_LOOPS": "0"}).loop_counts()["scrape"] == 1
