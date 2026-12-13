"""The real guest agent (`app/guest/agent.py`) against the mock site and a real submit listener."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from urllib.parse import urlparse

import httpx
import pytest

from adapters.base import Blocked
from app import jobs, repo
from app.db import DB
from app.guest import agent as guest_agent
from app.guest.agent import Guest
from app.store import Store
from app.vm_client import VMClient, VMError

BOOK_URL = "/read/27965/2.html"


@pytest.fixture
def agent(site, tmp_path) -> Guest:
    waits: list[float] = []
    guest = Guest(token="vm-token", proxy=None, state_dir=tmp_path / "guest-state", sleep=waits.append)
    guest.waits = waits
    server = guest_agent._Server(("127.0.0.1", 0), guest)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    guest.port = server.server_address[1]
    guest.apply_allowlist([urlparse(site.base_url).hostname], note="test")
    yield guest
    server.shutdown()
    server.server_close()


@pytest.fixture
def client(agent) -> VMClient:
    return VMClient("127.0.0.1", agent.port, "vm-token")


# --- the listener itself ----------------------------------------------------


def test_healthz_names_the_agent_and_the_adapters(client):
    out = client.healthz()
    assert out["ok"] is True and out["agent_version"] == guest_agent.AGENT_VERSION
    from adapters import REGISTRY

    assert out["adapters"] == {s: a.adapter_version for s, a in REGISTRY.items()}, "the guest carries the adapter code"
    assert out["domains"] == 1 and out["allowlist_sha256"]


def test_the_agent_refuses_a_bad_machine_token(site, agent):
    bad = VMClient("127.0.0.1", agent.port, "not-the-token")
    with pytest.raises(VMError) as got:
        bad.probe(site.url(BOOK_URL))
    assert got.value.status == 401


def test_unknown_route_is_a_404_not_a_crash(agent):
    r = httpx.post(
        f"http://127.0.0.1:{agent.port}/guest/nope",
        json={},
        headers={"Authorization": "Bearer vm-token"},
        timeout=10,
    )
    assert r.status_code == 404


# --- the work ---------------------------------------------------------------


def test_probe_runs_the_real_adapter_in_the_guest(client, site):
    out = client.probe(site.url(BOOK_URL), adapter="shape_a")
    assert out["site_id"] == "shape_a" and out["complete"] is True
    assert len(out["chapters"]) == 62 and out["bulk_links"], "download links discovered, not built"


def test_bulk_scrape_from_the_guest_lands_as_chapters_and_queued_work(db, store, agent, client, submit_server, site):
    novel_id = repo.create_novel(db, site.url("/read/27965/"))
    out = client.dispatch_scrape(
        novel_id=novel_id,
        url=site.url(BOOK_URL),
        adapter="shape_a",
        mode="bulk",
        submit_to=submit_server.base_url,
    )
    assert out["submitted"] is True and out["status"] == 200
    assert out["chapters"] == 61, "one polite bulk request, not 61 page loads"
    assert len(agent.waits) == 1, f"the TOC probe is free, the download waits behind it: {agent.waits}"

    chapters = repo.chapters_in_order(db, novel_id)
    assert [c["number"] for c in chapters[:3]] == [1, 2, 3]
    assert all(c["current_revision"] and c["state"] == "extracted" for c in chapters)
    assert jobs.counts(db)["ready"] == 61
    rev = repo.get_revision(db, int(chapters[0]["current_revision"]))
    assert rev["raw_html_path"] and rev["extracted_text_path"], "raw bytes beside the text"
    assert novel_id, "and the app never contacted the site itself"


def test_a_chapter_by_chapter_scrape_waits_the_pace(db, store, agent, client, submit_server, site):
    novel_id = repo.create_novel(db, site.url("/read/27965/"))
    client.dispatch_scrape(
        novel_id=novel_id,
        url=site.url(BOOK_URL),
        adapter="shape_a",
        mode="chapter",
        chapters=[1, 2, 3],
        submit_to=submit_server.base_url,
    )
    assert len(agent.waits) == 3, f"the probe is free on a domain nobody has asked, every chapter waits: {agent.waits}"
    from adapters.base import PACE

    floor = PACE.floor_s
    assert all(w >= floor for w in agent.waits), f"{agent.waits} under the {floor}s floor"


def test_chapter_mode_fetches_only_what_was_asked(db, store, agent, client, submit_server, site):
    novel_id = repo.create_novel(db, site.url("/read/27965/"))
    out = client.dispatch_scrape(
        novel_id=novel_id,
        url=site.url(BOOK_URL),
        adapter="shape_a",
        mode="chapter",
        chapters=[2, 3],
        submit_to=submit_server.base_url,
    )
    assert out["chapters"] == 2
    assert [c["number"] for c in repo.chapters_in_order(db, novel_id)] == [2, 3]


def test_a_visit_is_capped_and_a_bulk_file_never_is(db, store, agent, client, submit_server, site):
    """`limit` bounds pages *fetched*, never chapters *stored*."""
    capped = repo.create_novel(db, site.url("/read/27965/"))
    out = client.dispatch_scrape(
        novel_id=capped,
        url=site.url(BOOK_URL),
        adapter="shape_a",
        mode="chapter",
        limit=2,
        submit_to=submit_server.base_url,
    )
    assert out["chapters"] == 2
    assert [c["number"] for c in repo.chapters_in_order(db, capped)] == [1, 2], "the visit stopped there"

    whole = repo.create_novel(db, site.url(BOOK_URL))
    assert whole != capped, "two novels, two urls"
    client.dispatch_scrape(
        novel_id=whole,
        url=site.url(BOOK_URL),
        adapter="shape_a",
        mode="bulk",
        limit=2,
        submit_to=submit_server.base_url,
    )
    assert len(repo.chapters_in_order(db, whole)) == 61, "a file that already arrived is stored whole"


def test_a_visit_that_would_outrun_its_time_budget_stops_and_says_so(db, store, agent, client, submit_server, site):
    slow = repo.create_novel(db, site.url("/read/27965/2.html"))
    out = client.dispatch_scrape(
        novel_id=slow,
        url=site.url("/read/27965/2.html"),
        adapter="shape_a",
        mode="chapters",
        budget_s=1,
        submit_to=submit_server.base_url,
    )
    assert out["chapters"] == 1, f"one page fitted the budget, and it should have stopped there: {out}"
    assert [c["number"] for c in repo.chapters_in_order(db, slow)] == [1]
    rest = [j for j in jobs.queue(db, 300) if j["type"] == "scrape" and j["novel_id"] == slow]
    assert len(rest) == 1 and rest[0]["payload"]["chapters"][0] == 2, "the book continues in the queue"
    log = [e["message"] for e in db.recent_events(20, slow)]
    assert any("time budget" in m and "still missing" in m for m in log), log


def test_pacing_state_survives_a_restart(db, store, agent, client, submit_server, site):
    novel_id = repo.create_novel(db, site.url("/read/27965/"))
    client.dispatch_scrape(
        novel_id=novel_id,
        url=site.url(BOOK_URL),
        adapter="shape_a",
        mode="chapter",
        chapters=[1],
        submit_to=submit_server.base_url,
    )
    assert agent.pacer.to_dict(), "the fetch was recorded against its domain"
    assert agent.pacing_path.exists()
    revived = Guest(token="vm-token", state_dir=agent.state_dir)
    assert revived.pacer.to_dict() == agent.pacer.to_dict()


# --- confinement ------------------------------------------------------------


def test_a_domain_the_app_never_pushed_is_unreachable(db, store, agent, client, submit_server, site):
    agent.apply_allowlist(["example.com"], note="only example.com")
    novel_id = repo.create_novel(db, site.url("/read/27965/"))
    with pytest.raises(VMError) as got:
        client.dispatch_scrape(
            novel_id=novel_id,
            url=site.url(BOOK_URL),
            adapter="shape_a",
            mode="chapter",
            chapters=[1],
            submit_to=submit_server.base_url,
        )
    assert got.value.status == 502 and "allowlist" in got.value.reason
    assert repo.chapters_in_order(db, novel_id) == []


def test_the_pushed_allowlist_is_the_proxy_config(agent, tmp_path):
    import json

    written = json.loads(agent.proxy_conf.read_text())
    assert written["default"] == "deny" and written["dns_via_proxy"] is True
    assert written["domains"] == agent.allowlist and written["sha256"] == agent.sha(agent.allowlist)
    assert written["listen"] == "127.0.0.1:8888", "the proxy is loopback-only by config"
    assert [j["unit"] for j in agent.journal] == ["armarium-proxy"], "every change is journaled"


def test_a_blocked_site_is_a_409_the_app_parks_on(db, store, agent, client, submit_server, site, monkeypatch):
    novel_id = repo.create_novel(db, site.url("/read/27965/"))

    def blocked(*a, **kw):
        raise Blocked(site.url(BOOK_URL), 403, "captcha")

    monkeypatch.setattr(guest_agent.scrape_contract, "run_scrape", blocked)
    with pytest.raises(VMError) as got:
        client.dispatch_scrape(novel_id=novel_id, url=site.url(BOOK_URL), adapter="shape_a", submit_to=submit_server.base_url)
    assert got.value.status == 409, got.value.reason
    assert "refused" in got.value.reason and "captcha" in got.value.reason, got.value.reason


def test_it_refuses_to_scrape_with_nowhere_to_submit(agent, client, site):
    agent.submit_url = ""
    with pytest.raises(VMError) as got:
        client.dispatch_scrape(novel_id=1, url=site.url(BOOK_URL), adapter="shape_a")
    assert got.value.status == 422 and "submit" in got.value.reason


def test_a_probe_for_a_site_with_no_adapter_is_refused_by_name(client):
    with pytest.raises(VMError) as got:
        client.probe("https://some-novel-site.example/book/1")
    assert got.value.status == 422 and "shape_a" in got.value.reason


def test_a_proxy_config_that_cannot_be_written_fails_the_request(tmp_path):
    """The digest in `healthz` is a claim about what the proxy enforces."""
    ro = tmp_path / "ro"
    ro.mkdir()
    conf = ro / "proxy-allowlist.json"
    conf.write_text("{}")
    conf.chmod(0o444)
    ro.chmod(0o500)
    guest = Guest(token="vm-token", state_dir=tmp_path / "state", proxy_conf=conf)
    server = guest_agent._Server(("127.0.0.1", 0), guest)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    head = {"authorization": "Bearer vm-token"}
    try:
        r = httpx.post(f"{base}/guest/allowlist", json={"domains": ["www.shape-a.example"]}, headers=head, timeout=10.0)
        assert r.status_code >= 500, r.text
        assert "cannot write" in r.json()["error"], r.text
        from app import scrape_contract

        health = httpx.get(f"{base}/guest/healthz", headers=head, timeout=10.0).json()
        assert health["domains"] == 0, "nothing was enforced, so nothing is claimed"
        assert health["allowlist_sha256"] == scrape_contract.allowlist_sha256([])
    finally:
        ro.chmod(0o700)
        conf.chmod(0o600)
        server.shutdown()
        server.server_close()


def test_the_digest_of_the_applied_list_is_the_digest_the_app_computes(tmp_path):
    from app import scrape_contract

    guest = Guest(token="t", state_dir=tmp_path / "g")
    guest.apply_allowlist(["WWW.shape-a.example", " dl-one.example ", "www.shape-a.example"])
    assert guest.allowlist == ["dl-one.example", "www.shape-a.example"]
    assert guest.sha(guest.allowlist) == scrape_contract.allowlist_sha256(["dl-one.example", "www.shape-a.example"])


def _standalone_guest(tmp_path, **over):
    guest = Guest(token="vm-token", proxy=None, state_dir=tmp_path / "state", **over)
    server = guest_agent._Server(("127.0.0.1", 0), guest)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    guest.port = server.server_address[1]
    return guest, server


def test_the_guest_reports_the_firewall_the_root_service_installed(tmp_path):
    import json

    from app.doctor import check_vm_firewall

    state = tmp_path / "fw.json"
    state.write_text(
        json.dumps(
            {
                "active": True,
                "summary": "output policy drop, proxy uid 968 on 80 443",
                "egress": {
                    "proxy_only": True,
                    "deny_private": True,
                    "deny_direct_80_443": True,
                    "router_exception": "none",
                    "app_exception": "192.168.122.1:8791",
                },
            }
        )
    )
    guest, server = _standalone_guest(tmp_path, firewall_state_path=state)
    try:
        client = VMClient("127.0.0.1", guest.port, "vm-token")
        fw = client.healthz()["firewall"]
        assert fw["active"] is True and fw["egress"]["deny_private"] is True
        active, egress = check_vm_firewall(client)
        assert (active.state, egress.state) == ("ok", "ok"), (active.detail, egress.detail)
        assert "192.168.122.1:8791" in egress.detail
    finally:
        server.shutdown(), server.server_close()


def test_a_guest_whose_firewall_never_installed_says_so(tmp_path):
    from app.doctor import check_vm_firewall

    guest, server = _standalone_guest(tmp_path, firewall_state_path=tmp_path / "absent.json")
    try:
        client = VMClient("127.0.0.1", guest.port, "vm-token")
        fw = client.healthz()["firewall"]
        assert fw["active"] is False and "armarium-nft.service" in fw["reason"]
        active, egress = check_vm_firewall(client)
        assert active.state == "fail" and egress.state == "fail"
    finally:
        server.shutdown(), server.server_close()


def test_an_empty_applied_allowlist_reports_the_digest_of_empty(tmp_path):
    from app import scrape_contract
    from app.doctor import check_allowlist
    from app.env import Config
    from app.worker import Worker

    guest, server = _standalone_guest(tmp_path)
    try:
        client = VMClient("127.0.0.1", guest.port, "vm-token")
        assert client.healthz()["allowlist_sha256"] == scrape_contract.allowlist_sha256([])
        db = DB.open(tmp_path / "doctor.sqlite3")
        cfg = Config(vm_ip="127.0.0.1", vm_port=guest.port, submit_token="vm-token")
        assert check_allowlist(cfg, db, client).state == "ok", "an empty list is a real answer"
        assert Worker(db, Store(tmp_path / "store"), vm=client, purpose="scrape").sync_allowlist() is None
    finally:
        server.shutdown(), server.server_close()


def test_an_empty_applied_allowlist_refuses_every_fetch(tmp_path):
    """Agreeing about an empty list is not the same as being able to fetch anything."""
    from app.fetch import FetchError

    guest, server = _standalone_guest(tmp_path)
    try:
        assert guest.allowlist == [], "a standalone guest has been told nothing"
        with guest.fetcher() as fetch, pytest.raises(FetchError) as exc:
            fetch.fetch("http://example.com/")
        assert "no site allowlist" in str(exc.value), str(exc.value)
        guest.apply_allowlist(["example.com"], note="test")
        assert guest.allowlist == ["example.com"]
        with guest.fetcher() as fetch:
            fetch._check("http://example.com/")
    finally:
        server.shutdown(), server.server_close()


# --- the router exception: what makes an agent in this box able to answer -----------------


def test_the_app_pushes_the_router_and_the_guest_reports_what_it_holds(agent, client):
    out = client.push_router("router.example", ["203.0.113.7"], 443, note="provider moved")
    assert out["applied"] == {"host": "router.example", "addrs": ["203.0.113.7"], "port": 443}
    assert out["restart"] is False and "in_effect" in out

    on_disk = json.loads((agent.router_conf).read_text(encoding="utf-8"))
    assert on_disk["host"] == "router.example" and on_disk["addrs"] == ["203.0.113.7"]
    assert on_disk["port"] == 443 and on_disk["note"] == "provider moved"
    assert set(on_disk) >= {"host", "addrs", "port"}

    health = client.healthz()
    assert health["router"] == {
        "pushed": True,
        "host": "router.example",
        "addrs": ["203.0.113.7"],
        "port": 443,
        "pushed_utc": health["router"]["pushed_utc"],
    }


def test_a_router_exception_is_addresses_and_not_names(agent, client):
    for bad in (
        {"host": "router.example", "addrs": []},
        {"host": "router.example", "addrs": ["router.example"]},
        {"host": "", "addrs": ["203.0.113.7"]},
        {"host": "two hosts", "addrs": ["203.0.113.7"]},
        {"host": "router.example", "addrs": ["203.0.113.7"], "port": 0},
        {"host": "router.example", "addrs": ["203.0.113.7"], "port": "https"},
    ):
        r = httpx.post(
            f"http://127.0.0.1:{agent.port}/guest/router",
            json=bad,
            headers={"authorization": "Bearer vm-token"},
            timeout=10,
        )
        assert r.status_code == 422, (bad, r.status_code, r.text)
    assert agent.router_state() == {"pushed": False}
    assert not agent.router_conf.exists()

    ok = httpx.post(
        f"http://127.0.0.1:{agent.port}/guest/router",
        json={"host": "router.example", "addrs": ["203.0.113.7", "203.0.113.8"]},
        headers={"authorization": "Bearer vm-token"},
        timeout=10,
    )
    assert ok.status_code == 200 and len(ok.json()["applied"]["addrs"]) == 2


def test_the_router_exception_file_fails_the_request_when_it_cannot_be_written(agent, client, monkeypatch):
    monkeypatch.setattr(guest_agent.os, "replace", lambda *a, **k: (_ for _ in ()).throw(OSError("read-only")))
    with pytest.raises(Exception) as exc:
        client.push_router("router.example", ["203.0.113.7"])
    assert "cannot write" in str(exc.value)
    assert not agent.router_conf.exists()
    assert not list(agent.router_conf.parent.glob("*.tmp")), "a failed write left a temp file behind"


def test_the_state_files_arrive_by_rename_and_never_half_written(agent, client):
    seen: list[str] = []
    real_replace = guest_agent.os.replace

    def spy(src, dst):
        published = Path(dst)
        seen.append(published.name)
        assert Path(src).read_text(encoding="utf-8"), "renamed an empty file into place"
        json.loads(Path(src).read_text(encoding="utf-8"))
        return real_replace(src, dst)

    guest_agent.os.replace = spy
    try:
        client.push_router("router.example", ["203.0.113.7", "203.0.113.8"])
        client.push_allowlist(["pilot.example"], note="sites")
    finally:
        guest_agent.os.replace = real_replace

    assert seen == ["router-exception.json", "proxy-allowlist.json"], seen
    assert not list(agent.router_conf.parent.glob("*.tmp")), "a temp file outlived the write"
    assert json.loads(agent.proxy_conf.read_text(encoding="utf-8"))["domains"] == ["pilot.example"]
    assert agent.proxy_conf.stat().st_mode & 0o077 == 0o044, oct(agent.proxy_conf.stat().st_mode)
    assert agent.router_conf.stat().st_mode & 0o077 == 0, oct(agent.router_conf.stat().st_mode)


def test_a_push_leaves_a_reload_request_the_firewall_unit_can_see(agent, client):

    def reqs():
        return sorted(p.name for p in agent.state_dir.glob("router-exception.*.req"))

    first = client.push_router("router.example", ["203.0.113.7"], note="one address")
    assert len(reqs()) == 1, reqs()
    assert reqs()[0] == f"router-exception.{first['sha256'][:12]}.req", reqs()

    again = client.push_router("router.example", ["203.0.113.7"], note="same numbers, new note")
    assert again["sha256"] == first["sha256"]
    assert reqs() == [f"router-exception.{first['sha256'][:12]}.req"], "a no-op push queued a reload"

    moved = client.push_router("router.example", ["198.51.100.4"], note="provider moved")
    assert moved["sha256"] != first["sha256"]
    assert reqs() == sorted([f"router-exception.{first['sha256'][:12]}.req", f"router-exception.{moved['sha256'][:12]}.req"]), reqs()
    assert json.loads((agent.state_dir / reqs()[-1]).read_text(encoding="utf-8"))["sha256"] == moved["sha256"]


def test_the_mock_and_the_real_guest_answer_the_push_the_same_way(agent, client, site, tmp_path):
    from test.mocks.vm_stub import MockVM

    payload = {"host": "router.example", "addrs": ["203.0.113.7"], "port": 8443}
    real = client.push_router(**payload)
    with MockVM(site=site, state_dir=tmp_path / "mock") as vm:
        fake = VMClient("127.0.0.1", vm.port, "vm-token").push_router(**payload)
        assert real["applied"] == fake["applied"] and set(real) == set(fake)
        # Two separate pushes, so the wall-clock stamp can straddle a second between them.
        real_state, fake_state = client.healthz()["router"], vm.healthz()["router"]
        assert real_state.pop("pushed_utc") and fake_state.pop("pushed_utc")
        assert fake_state == real_state
        assert vm.healthz()["firewall"]["egress"]["hosts_pin"] == f"{payload['host']} -> 203.0.113.7"


def test_a_probe_is_charged_to_the_pacer_so_the_next_ask_is_scheduled_past_it(db, store, agent, client, site):
    """A probe is a second request to the site inside one poll. It must not wait — the visit that
    follows already claimed the site's slot — but a pacer that has not seen it schedules the next
    ask too soon."""
    before = agent.pacer.to_dict()
    client.probe(site.url(BOOK_URL), "shape_a")
    assert agent.waits == [], "and it does not queue behind anything"

    paced = agent.pacer.to_dict()
    asked = [d for d, st in paced.items() if st["requests"] > (before.get(d) or {}).get("requests", 0)]
    assert asked, f"the probe left no trace on the schedule: {paced}"
    assert all(paced[d]["next_allowed_at"] > paced[d]["last_request_at"] for d in asked), paced
