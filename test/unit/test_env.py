"""`Config` as the only place an address, a port or a path is decided.

The contract gate forbids address and port literals anywhere else, which is only worth anything if the
one file that is allowed to hold them actually answers the questions the deploy asks — including "what
URL does the guest get told to post its answers to", which is the one number in this file that can be
wrong in a way that looks like a dead guest.
"""

from __future__ import annotations

from app.doctor import check_submit_address, check_traefik
from app.env import Config


def test_the_submit_url_is_the_address_the_app_listens_on():
    """The listener is bound to `ARMARIUM_BIND`, so that is the only address worth sending the guest to.

    Deriving it (rather than trusting a second variable to agree) is what keeps `make sync` and the first
    scrape on a laptop pointed at the same socket the app opened.
    """
    cfg = Config(bind="192.168.122.1", submit_port=8791)
    url, problem = cfg.submit_url()
    assert url == "http://192.168.122.1:8791" and problem == ""


def test_an_explicit_submit_host_beats_the_bind():
    """The server's two audiences arrive on two bridges: Traefik on docker's, the guest on virbr0."""
    cfg = Config(bind="172.17.0.1", submit_host="192.168.122.1", submit_port=8791)
    assert cfg.submit_url()[0] == "http://192.168.122.1:8791"


def test_a_wildcard_bind_is_refused_rather_than_turned_into_a_url():
    """`http://0.0.0.0:8791` typed inside the guest is the guest's own door.

    Binding everything is the obvious thing to write on a box that must be reachable from two bridges, and
    the URL it produces is a syntax that means something else entirely on the other end: every scrape and
    every chapter comes back as "submit failed: connection refused" on a host whose listener is up and
    whose report is green. So this is a problem to name, not a URL to hand out.
    """
    for wildcard in ("0.0.0.0", "::"):
        url, problem = Config(bind=wildcard).submit_url()
        assert url == "" and "the guest itself" in problem, problem
        # ... unless the operator names the address the guest must use, which is the fix it offers.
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
    """A deployed `armarium.yml` holding one upstream, in a directory of its own; returns that directory.

    The port is spelled from `Config().port` rather than typed, so the file under test is a route and not
    a wiring literal (the contract gate's rule), and each call gets a fresh directory so a test can ask
    about a box where the file does not exist yet.
    """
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
    """The app is a host process and Traefik is a container, so the route's upstream is a wiring fact.

    Get it wrong — a `.env` still on the loopback default, or a route left dialling the address from
    before a renumber — and every request 502s with *nothing in the app's log*, because the connection
    never arrives. That reads as a broken Traefik rule and costs an evening, so it is said here.
    """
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
        "a hostname upstream cannot be compared with ARMARIUM_BIND from here; saying what was seen beats "
        "guessing at it"
    )


def test_a_route_dialling_loopback_is_the_container_dialling_itself(tmp_path):
    """`127.0.0.1` in the route file is Traefik's own loopback, not the host's."""
    got = check_traefik(Config(traefik_dynamic=_route(tmp_path, "127.0.0.1"), bind="10.0.0.5"))
    assert got.state == "warn" and "container" in got.detail and "502" in got.detail, got.detail


def test_a_route_dialling_the_wrong_port_or_a_placeholder_fails(tmp_path):
    """The route file is substituted by hand, so a leftover marker is the operator's mistake, not the panel's.

    Both shapes are refused. `REPLACE_ME_*` is the one this repo ships (the panel's doctor fails a
    `__X__` token that sits outside its sed targets, so the route file must not carry one); `__X__` is
    refused too, because a hand-merged file that grew one would make the *panel's* update go red.
    """
    for marker in ("REPLACE_ME_HOST", "__ARMARIUM_HOST__"):
        got = check_traefik(Config(traefik_dynamic=_route(tmp_path, marker), bind="10.0.0.5"))
        assert got.state == "fail" and marker in got.detail, (marker, got.detail)

    wrong = check_traefik(Config(traefik_dynamic=_route(tmp_path, "10.0.0.5", port=9999), bind="10.0.0.5"))
    assert wrong.state == "fail" and "9999" in wrong.detail, wrong.detail
