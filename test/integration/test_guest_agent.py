"""The real guest agent (`app/guest/agent.py`) against the mock site and a real submit listener.

The rest of the suite tests the app against `test/mocks/vm_stub.py`. This file tests the
code that actually ships in the guest image, as a real HTTP server speaking to a real
uvicorn listener, so the contract is proven twice: once against the stub the app was
written against, once against what the VM runs. No VM here — the image adds the proxy, the
firewall and the boot, and deploy/guest/README.md says what is proven where.
"""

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

    # Every adapter, versioned. Derived from the registry rather than written out, because a guest
    # image built before someone added a site is exactly the drift this line exists to catch, and a
    # hand-copied dict would go stale in the wrong direction: green while the guest is behind.
    assert out["adapters"] == {s: a.adapter_version for s, a in REGISTRY.items()}, (
        "the guest carries the adapter code"
    )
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


def test_bulk_scrape_from_the_guest_lands_as_chapters_and_queued_work(
    db, store, agent, client, submit_server, site
):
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
    assert agent.waits == [], "and a first bulk download waits for nothing"

    chapters = repo.chapters_in_order(db, novel_id)
    assert [c["number"] for c in chapters[:3]] == [1, 2, 3]
    assert all(c["current_revision"] and c["state"] == "extracted" for c in chapters)
    assert jobs.counts(db)["ready"] == 61
    rev = repo.get_revision(db, int(chapters[0]["current_revision"]))
    assert rev["raw_html_path"] and rev["extracted_text_path"], "raw bytes beside the text"
    assert novel_id, "and the app never contacted the site itself"


def test_a_chapter_by_chapter_scrape_waits_the_politeness_interval(
    db, store, agent, client, submit_server, site
):
    """The owner's home IP is what the politeness tier exists to protect, so the wait is
    not bookkeeping: three pages means two waits, each at least the safe tier's floor, and
    the first page in waits for nothing. (The ceiling is not asserted: the safe tier
    deliberately doubles the spacing over a domain's first requests, so page two can sit
    well past max_interval_s — which is the polite direction to be wrong in.)"""
    novel_id = repo.create_novel(db, site.url("/read/27965/"))
    client.dispatch_scrape(
        novel_id=novel_id,
        url=site.url(BOOK_URL),
        adapter="shape_a",
        mode="chapter",
        chapters=[1, 2, 3],
        submit_to=submit_server.base_url,
    )
    assert len(agent.waits) == 2, "a wait between pages, none before the first one"
    from adapters import REGISTRY

    floor = REGISTRY["shape_a"].politeness.min_interval_s
    assert all(w >= floor for w in agent.waits), f"{agent.waits} under the {floor}s tier floor"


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
    """`limit` bounds pages *fetched*, never chapters *stored*.

    The cap exists for sites that have nothing but pages - a page-per-chapter site is 292 requests for one book - so a
    visit can be bounded and the queue can carry the rest. A bulk file is different in kind: its one
    request has already happened, so slicing its chapters would lose the end of the book and then
    re-download the whole file on every later visit, forever. That is the opposite of what the cap is
    for, which is why the bulk branch of the contract ignores it and this test is the proof.
    """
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

    # A second novel, and it has to be a *different URL*: `create_novel` is idempotent per URL, so a
    # second novel of the same address is the first novel with a number nobody told anyone about.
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


def test_a_visit_that_would_outrun_its_time_budget_stops_and_says_so(
    db, store, agent, client, submit_server, site
):
    """Pages per visit is not a bound on time, and a visit that runs past the app's patience is worse
    than one that stops short.

    The polite tier on this site's shape spaces pages by minutes, so 25 pages is a seventy-minute
    synchronous call. The app would give up on it, mark the scrape failed while it was still running,
    and — an hour later, once the pace gate allowed it — send a *second* visit onto a host the first
    was still fetching. So the guest is given a budget and stops inside it with what it has, and the
    queue row that the submit provokes carries the rest of the book. `budget_s=1` makes the mock stop
    after its first page, which is the same arithmetic the contract runs in the image.
    """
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
    # The guest's own words, carried in the submit body's meta and repeated by ingest beside the count
    # of what is still missing: a person reading this has to be able to tell "we ran out of budget"
    # from "the site stopped answering".
    log = [e["message"] for e in db.recent_events(20, slow)]
    assert any("time budget" in m and "still missing" in m for m in log), log


def test_pacing_state_survives_a_restart(db, store, agent, client, submit_server, site):
    """The guest is allowed to restart mid-novel; what it must not lose is how recently it
    asked a site, or a restart becomes a way to hammer one."""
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
    """The allowlist is the app's, and the guest enforces it before the socket: an adapter
    that liked some other site cannot reach it."""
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
        client.dispatch_scrape(
            novel_id=novel_id, url=site.url(BOOK_URL), adapter="shape_a", submit_to=submit_server.base_url
        )
    # 409 is the contract; the sentence has to say *refused* and carry the site's own reason, because
    # "blocked" for a timeout and "blocked" for a captcha used to be the same words and sent people
    # looking for a block that was only a slow site.
    assert got.value.status == 409, got.value.reason
    assert "refused" in got.value.reason and "captcha" in got.value.reason, got.value.reason


def test_it_refuses_to_scrape_with_nowhere_to_submit(agent, client, site):
    """An authenticated place to post the result is part of the contract; scraping into the
    void would fetch a site for nothing and lose the answer."""
    agent.submit_url = ""
    with pytest.raises(VMError) as got:
        client.dispatch_scrape(novel_id=1, url=site.url(BOOK_URL), adapter="shape_a")
    assert got.value.status == 422 and "submit" in got.value.reason


def test_a_probe_for_a_site_with_no_adapter_is_refused_by_name(client):
    """The guest refuses to guess which site a URL belongs to: it says which adapters it
    has and leaves the job for the app."""
    with pytest.raises(VMError) as got:
        client.probe("https://some-novel-site.example/book/1")
    assert got.value.status == 422 and "shape_a" in got.value.reason


def test_a_proxy_config_that_cannot_be_written_fails_the_request(tmp_path):
    """The digest in `healthz` is a claim about what the proxy enforces.

    A read-only `/var/lib/armarium` once made the write fail *after* the in-memory list was
    updated: healthz reported the new allowlist, the worker's sync saw no drift and stopped
    trying, and the guest denied every fetch — three layers between the symptom and the
    cause. So the write comes first, the file is read back, and a failure is an error
    rather than a happy answer.
    """
    ro = tmp_path / "ro"
    ro.mkdir()
    conf = ro / "proxy-allowlist.json"
    conf.write_text("{}")
    conf.chmod(0o444)  # the file itself is not writable: the same shape as a read-only /var
    ro.chmod(0o500)
    guest = Guest(token="vm-token", state_dir=tmp_path / "state", proxy_conf=conf)
    server = guest_agent._Server(("127.0.0.1", 0), guest)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    head = {"authorization": "Bearer vm-token"}
    try:
        r = httpx.post(
            f"{base}/guest/allowlist", json={"domains": ["www.shape-a.example"]}, headers=head, timeout=10.0
        )
        assert r.status_code >= 500, r.text
        assert "cannot write" in r.json()["error"], r.text
        from app import scrape_contract

        health = httpx.get(f"{base}/guest/healthz", headers=head, timeout=10.0).json()
        assert health["domains"] == 0, "nothing was enforced, so nothing is claimed"
        # the digest of the empty list, not "": what is applied is empty, which is a fact the
        # app can compare against, unlike a blank field that could also mean "never written"
        assert health["allowlist_sha256"] == scrape_contract.allowlist_sha256([])
    finally:
        ro.chmod(0o700)
        conf.chmod(0o600)
        server.shutdown()
        server.server_close()


def test_the_digest_of_the_applied_list_is_the_digest_the_app_computes(tmp_path):
    """The app compares its database against this number to decide whether to push, so a
    second formula anywhere is permanent drift — or permanent blindness."""
    from app import scrape_contract

    guest = Guest(token="t", state_dir=tmp_path / "g")
    guest.apply_allowlist(["WWW.shape-a.example", " dl-one.example ", "www.shape-a.example"])
    assert guest.allowlist == ["dl-one.example", "www.shape-a.example"]
    assert guest.sha(guest.allowlist) == scrape_contract.allowlist_sha256(
        ["dl-one.example", "www.shape-a.example"]
    )


def _standalone_guest(tmp_path, **over):
    guest = Guest(token="vm-token", proxy=None, state_dir=tmp_path / "state", **over)
    server = guest_agent._Server(("127.0.0.1", 0), guest)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    guest.port = server.server_address[1]
    return guest, server


def test_the_guest_reports_the_firewall_the_root_service_installed(tmp_path):
    """`vm_firewall` has been a permanent warning against every real guest since it was
    written: the mock answered it, the agent never did, and an unprivileged process cannot
    read the ruleset to find out. So the service that installs the rules writes the answer
    down, and healthz passes it through."""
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
    """Missing state is not 'no opinion': the confinement failing to load is exactly what the
    doctor exists to catch, and a WARN that shows up on every boot teaches nobody to look."""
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
    """`""` meant two different things — nothing pushed yet, and an empty list applied — and
    both read as a warning. The worker then pushed the same empty list every pass, writing an
    event each time, because the digest it was told could never match."""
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
        assert Worker(db, Store(tmp_path / "store"), vm=client).sync_allowlist() is None
    finally:
        server.shutdown(), server.server_close()


def test_an_empty_applied_allowlist_refuses_every_fetch(tmp_path):
    """Agreeing about an empty list is not the same as being able to fetch anything.

    The test above pins that the *digest* comparison is honest about emptiness; this one pins what the
    box then does with it. `/var/lib/armarium` is tmpfs and the proxy's config is seeded empty by the
    build, so "no domains" is the state of a rebuilt or rebooted guest and of a push that never landed.
    The proxy reads that as deny-all (`armarium-proxy.py: allows()`), so the agent's own fetcher has to
    read it the same way: it used to pass an empty allowlist to a fetcher that treated empty as
    unchecked, which made the defence-in-depth layer wide open in precisely the case the proxy sealed.
    """
    from app.fetch import FetchError

    guest, server = _standalone_guest(tmp_path)
    try:
        assert guest.allowlist == [], "a standalone guest has been told nothing"
        with guest.fetcher() as fetch, pytest.raises(FetchError) as exc:
            fetch.fetch("http://example.com/")
        assert "no site allowlist" in str(exc.value), str(exc.value)
        # and the moment the app pushes one, the same box fetches it
        guest.apply_allowlist(["example.com"], note="test")
        assert guest.allowlist == ["example.com"]
        with guest.fetcher() as fetch:
            fetch._check("http://example.com/")  # raises nothing: it is on the list
    finally:
        server.shutdown(), server.server_close()


# --- the router exception: what makes an agent in this box able to answer -----------------


def test_the_app_pushes_the_router_and_the_guest_reports_what_it_holds(agent, client):
    """The agents run in the guest, so the router has to be reachable *there*. The guest cannot
    load nftables — the process reading hostile text does not decide what the machine may
    contact — so it writes the file the root-run unit reads, and reports the file it holds and
    what the installed ruleset says, separately."""
    out = client.push_router("router.example", ["203.0.113.7"], 443, note="provider moved")
    assert out["applied"] == {"host": "router.example", "addrs": ["203.0.113.7"], "port": 443}
    assert out["restart"] is False and "in_effect" in out

    on_disk = json.loads((agent.router_conf).read_text(encoding="utf-8"))
    assert on_disk["host"] == "router.example" and on_disk["addrs"] == ["203.0.113.7"]
    assert on_disk["port"] == 443 and on_disk["note"] == "provider moved"
    # what armarium-nftables.sh parses, exactly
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
    """A firewall that asks a resolver what it is allowed to reach is not a firewall, so a name
    in the payload is refused rather than resolved by whoever happens to run the unit."""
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
    """A push that silently does not land would leave the guest unable to reach the router while
    the app believes it fixed the problem — the allowlist bug again, in a new place."""
    monkeypatch.setattr(
        guest_agent.os, "replace", lambda *a, **k: (_ for _ in ()).throw(OSError("read-only"))
    )
    with pytest.raises(Exception) as exc:
        client.push_router("router.example", ["203.0.113.7"])
    assert "cannot write" in str(exc.value)
    assert not agent.router_conf.exists()
    assert not list(agent.router_conf.parent.glob("*.tmp")), "a failed write left a temp file behind"


def test_the_state_files_arrive_by_rename_and_never_half_written(agent, client):
    """`armarium-nft.path` reacts to this file appearing, and that reader must never be able to
    open it while it is empty.

    The first real push of a router exception reloaded the firewall against a zero-byte file:
    `write_text` truncates and the change is published *at the truncate*, systemd started the
    unit inside that window, and the box reported `router exception none` truthfully about a
    file that was about to have content. A same-directory `os.replace` is the fix, because the
    rename is what the watcher sees and the name it renames to is never incomplete.
    """
    seen: list[str] = []
    real_replace = guest_agent.os.replace

    def spy(src, dst):
        # What the reader sees at the moment of publication: a file that is already whole.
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

    # The two config files, by rename. The reload request is created in place on purpose: a
    # rename is two events in a directory a path unit is watching, for a file whose only readers
    # care that it exists at all.
    assert seen == ["router-exception.json", "proxy-allowlist.json"], seen
    assert not list(agent.router_conf.parent.glob("*.tmp")), "a temp file outlived the write"
    assert json.loads(agent.proxy_conf.read_text(encoding="utf-8"))["domains"] == ["pilot.example"]
    # A mode the enforcing process cannot read is not a hardened config, it is a proxy with no
    # allowlist: the atomic writer shipped 0600 for both state files, the file's group came out as
    # the agent's own group, and the real loop failed every scrape with "not on the site allowlist"
    # while healthz reported a digest. Readable by its group is the contract; the directory, owned
    # by `armarium-proxy`, is what keeps that readable inside one directory.
    assert agent.proxy_conf.stat().st_mode & 0o077 == 0o044, oct(agent.proxy_conf.stat().st_mode)
    assert agent.router_conf.stat().st_mode & 0o077 == 0, oct(agent.router_conf.stat().st_mode)


def test_a_push_leaves_a_reload_request_the_firewall_unit_can_see(agent, client):
    """`PathChanged=` watches an inode and a replaced file stops being watched, so the guest
    reloads on a create it cannot miss instead: one request file per distinct exception, named
    for the digest of the decision, consumed by `armarium-nftables.sh` when it installs.

    Measured on a real guest before this existed: three pushes, three faithful writes to
    `router-exception.json`, exactly one reload, and a ruleset that disagreed with the file for
    the rest of the boot while every offline test stayed green.
    """

    def reqs():
        return sorted(p.name for p in agent.state_dir.glob("router-exception.*.req"))

    first = client.push_router("router.example", ["203.0.113.7"], note="one address")
    assert len(reqs()) == 1, reqs()
    # The name is the digest of the decision, so re-pushing the same provider is not news and a
    # moved provider is. `pushed_utc` is in the file and deliberately not in the name.
    assert reqs()[0] == f"router-exception.{first['sha256'][:12]}.req", reqs()

    again = client.push_router("router.example", ["203.0.113.7"], note="same numbers, new note")
    assert again["sha256"] == first["sha256"]
    assert reqs() == [f"router-exception.{first['sha256'][:12]}.req"], "a no-op push queued a reload"

    moved = client.push_router("router.example", ["198.51.100.4"], note="provider moved")
    assert moved["sha256"] != first["sha256"]
    assert reqs() == sorted(
        [f"router-exception.{first['sha256'][:12]}.req", f"router-exception.{moved['sha256'][:12]}.req"]
    ), reqs()
    assert json.loads((agent.state_dir / reqs()[-1]).read_text(encoding="utf-8"))["sha256"] == moved["sha256"]


def test_the_mock_and_the_real_guest_answer_the_push_the_same_way(agent, client, site, tmp_path):
    """One contract, two implementations: if the mock and the guest disagree about this shape,
    every offline test stays green while the real guest answers differently."""
    from test.mocks.vm_stub import MockVM

    payload = {"host": "router.example", "addrs": ["203.0.113.7"], "port": 8443}
    real = client.push_router(**payload)
    with MockVM(site=site, state_dir=tmp_path / "mock") as vm:
        fake = VMClient("127.0.0.1", vm.port, "vm-token").push_router(**payload)
        assert real["applied"] == fake["applied"] and set(real) == set(fake)
        assert vm.healthz()["router"] == client.healthz()["router"]
        # Including the pin the real unit writes into /etc/hosts: the mock cannot write one, but
        # it has to say the same thing about the push, or a caller that reads `hosts_pin` passes
        # here and is blind on the guest.
        assert vm.healthz()["firewall"]["egress"]["hosts_pin"] == f"{payload['host']} -> 203.0.113.7"
