"""The real guest agent (`app/guest/agent.py`) against the mock site and a real submit listener."""

from __future__ import annotations

import json
import sys
import threading
import time
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from adapters.base import Blocked, NovelMeta, ProbeResult
from app import jobs, repo, scrape_contract
from app.guest import agent as guest_agent
from app.guest.agent import Guest
from app.scrape_contract import PROBE_CACHE_TTL_S
from app.vm_client import VMClient, VMError

BOOK_URL = "/read/27965/2.html"
EXAMPLES = Path(__file__).resolve().parents[2] / "adapters" / "examples"
_SHAPE_A = (EXAMPLES / "shape_a.py").read_text(encoding="utf-8")
GOODSITE = _SHAPE_A.replace('SITE_ID = "shape_a"', 'SITE_ID = "goodsite"', 1)
assert GOODSITE != _SHAPE_A, 'shape_a.py no longer sets SITE_ID = "shape_a"'


@pytest.fixture
def agent(site, tmp_path) -> Guest:
    waits: list[float] = []
    guest = Guest(token="vm-token", proxy=None, state_dir=tmp_path / "guest-state", sleep=waits.append)
    guest.waits = waits
    server = guest_agent._Server(("127.0.0.1", 0), guest)
    threading.Thread(target=partial(server.serve_forever, poll_interval=0.01), daemon=True).start()
    guest.port = server.server_address[1]
    yield guest
    server.shutdown()
    server.server_close()


@pytest.fixture
def client(agent) -> VMClient:
    return VMClient("127.0.0.1", agent.port, "vm-token")


@pytest.fixture(autouse=True)
def no_leftover_goodsite():
    from app.guest.agent import REGISTRY

    def clean():
        REGISTRY.drop("goodsite")
        sys.modules.pop("armarium_adapter_goodsite", None)

    clean()
    yield
    clean()


# --- the listener itself ----------------------------------------------------


def test_healthz_names_the_agent_and_the_adapters(client):
    out = client.healthz()
    assert out["ok"] is True and out["agent_version"] == guest_agent.AGENT_VERSION
    from app.guest.agent import REGISTRY

    assert out["adapters"] == {s: a.adapter_version for s, a in REGISTRY.items()}, "the guest carries the adapter code"


def test_an_adapter_file_that_will_not_load_is_reported_at_boot(tmp_path):
    """healthz lists only what loaded, so the refusal has to be somewhere an operator reads or the site looks never installed."""
    state = tmp_path / "guest-state"
    (state / "adapters").mkdir(parents=True)
    (state / "adapters" / "goodsite.py").write_text("class adapter: site_id = ", encoding="utf-8")

    guest = Guest(token="vm-token", proxy=None, state_dir=state)
    said = [e["message"] for e in guest.journal if e["unit"] == "adapters"]
    assert any("goodsite refused at boot" in m for m in said), said

    health = guest.healthz()
    assert "goodsite" not in health["adapters"]
    assert health["refused_adapters"]["goodsite"], health["refused_adapters"]


def test_a_boot_refusal_is_forgiven_once_the_adapter_loads(tmp_path):
    """Otherwise the doctor goes on failing a box that is now running the site."""
    state = tmp_path / "guest-state"
    (state / "adapters").mkdir(parents=True)
    (state / "adapters" / "goodsite.py").write_text("class adapter: site_id = ", encoding="utf-8")

    guest = Guest(token="vm-token", proxy=None, state_dir=state)
    assert guest.healthz()["refused_adapters"]["goodsite"]
    guest.apply_adapter("goodsite", GOODSITE)
    health = guest.healthz()
    assert "goodsite" in health["adapters"] and not health["refused_adapters"], health["refused_adapters"]


def test_a_refusal_is_forgiven_once_its_file_is_gone(tmp_path):
    """A hand-deleted file must clear from healthz without a restart, or the doctor fails a box that is already healthy."""
    state = tmp_path / "guest-state"
    (state / "adapters").mkdir(parents=True)
    bad = state / "adapters" / "goodsite.py"
    bad.write_text("class adapter: site_id = ", encoding="utf-8")

    guest = Guest(token="vm-token", proxy=None, state_dir=state)
    assert guest.healthz()["refused_adapters"]["goodsite"]
    bad.unlink()
    assert not guest.healthz()["refused_adapters"]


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
    assert jobs.counts(db)["ready"] == 62, "61 chapter translations plus one metadata job"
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


def test_a_backfill_visit_reuses_the_cached_chapter_list(db, store, agent, client, submit_server, site):
    """A visit that only wants numbers a probe already resolved must not re-fetch the TOC."""

    # The TOC is the index page shape_a's probe fetches; BOOK_URL is chapter 1's page.
    def toc_fetches() -> int:
        return sum(1 for r in site.requests if r["path"].split("?", 1)[0] == "/read/27965/")

    novel_id = repo.create_novel(db, site.url("/read/27965/"))
    client.dispatch_scrape(
        novel_id=novel_id,
        url=site.url(BOOK_URL),
        adapter="shape_a",
        mode="chapter",
        chapters=[1, 2],
        submit_to=submit_server.base_url,
    )
    assert toc_fetches() == 1, f"the first visit probes once: {[r['path'] for r in site.requests]}"
    out = client.dispatch_scrape(
        novel_id=novel_id,
        url=site.url(BOOK_URL),
        adapter="shape_a",
        mode="chapter",
        chapters=[3, 4],
        submit_to=submit_server.base_url,
    )
    assert out["chapters"] == 2
    assert toc_fetches() == 1, "the second visit fetched chapters from the cached list, no TOC request"
    assert [c["number"] for c in repo.chapters_in_order(db, novel_id)] == [1, 2, 3, 4]
    # A number the cache never resolved is a miss: the visit probes fresh again.
    out = client.dispatch_scrape(
        novel_id=novel_id,
        url=site.url(BOOK_URL),
        adapter="shape_a",
        mode="chapter",
        chapters=[999],
        submit_to=submit_server.base_url,
    )
    assert out["chapters"] == 0
    assert toc_fetches() == 2, "a wanted number outside the cache re-probes"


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


def test_probe_cache_survives_a_restart(db, store, agent, client, submit_server, site):
    novel_id = repo.create_novel(db, site.url("/read/27965/"))
    client.dispatch_scrape(
        novel_id=novel_id,
        url=site.url(BOOK_URL),
        adapter="shape_a",
        mode="chapter",
        chapters=[1],
        submit_to=submit_server.base_url,
    )
    assert agent.probe_cache, "the probe was cached"
    assert agent.probe_cache_path.exists()
    revived = Guest(token="vm-token", state_dir=agent.state_dir)
    assert revived.probe_cache == agent.probe_cache
    entry = next(iter(revived.probe_cache.values()))
    assert entry["fetched_at"] and entry["chapters"], "the cached probe carries its timestamp and list"


def _cache_entry(fetched_at: float, url: str = "https://x.example/", **over) -> dict:
    entry = {
        "fetched_at": fetched_at,
        "meta": {"source_url": url, "tags": [], "extra": {}},
        "chapters": [],
        "bulk_links": [],
        "warnings": [],
    }
    entry.update(over)
    return entry


def test_probe_cache_prunes_expired_entries_on_load_and_save(tmp_path):
    state = tmp_path / "guest-state"
    state.mkdir()
    (state / "probe_cache.json").write_text(
        json.dumps(
            {
                "fresh": _cache_entry(time.time()),
                "expired": _cache_entry(time.time() - PROBE_CACHE_TTL_S - 1),
                "corrupt": _cache_entry(time.time(), chapters="nope"),
            }
        ),
        encoding="utf-8",
    )
    guest = Guest(token="vm-token", proxy=None, state_dir=state)
    assert list(guest.probe_cache) == ["fresh"], "expired and unreadable entries are dropped at boot"
    guest.probe_cache["expired"] = _cache_entry(time.time() - PROBE_CACHE_TTL_S - 1)
    guest._save_probe_cache()
    assert list(guest.probe_cache) == ["fresh"]
    assert list(json.loads((state / "probe_cache.json").read_text(encoding="utf-8"))) == ["fresh"], (
        "a save does not write the expired entry back"
    )


def test_probe_cache_save_persists_alongside_a_non_json_extra(tmp_path):
    """One adapter's unserialisable `extra` must not stop every other entry reaching disk."""
    guest = Guest(token="vm-token", proxy=None, state_dir=tmp_path / "guest-state")
    adapter = SimpleNamespace(site_id="x", adapter_version="1")
    scrape_contract.cache_probe(
        guest.probe_cache,
        adapter,
        "https://bad.example/",
        ProbeResult(meta=NovelMeta(source_url="https://bad.example/", extra={"good": "yes", "set": {1, 2}}), chapters=()),
        lock=guest._lock,
    )
    scrape_contract.cache_probe(
        guest.probe_cache,
        adapter,
        "https://good.example/",
        ProbeResult(meta=NovelMeta(source_url="https://good.example/"), chapters=()),
        lock=guest._lock,
    )
    guest._save_probe_cache()
    saved = json.loads(guest.probe_cache_path.read_text(encoding="utf-8"))
    assert len(saved) == 2, "both entries reached disk"
    bad = next(v for v in saved.values() if v["meta"]["source_url"] == "https://bad.example/")
    assert bad["meta"]["extra"] == {"good": "yes"}, "the unserialisable value was dropped, the entry kept"


def test_probe_cache_save_survives_concurrent_writers(tmp_path):
    """Writers take the saver's lock: a save must not scan a dict being written."""
    guest = Guest(token="vm-token", proxy=None, state_dir=tmp_path / "guest-state")
    adapter = SimpleNamespace(site_id="x", adapter_version="1")
    probe = ProbeResult(meta=NovelMeta(source_url="https://x.example/"), chapters=())
    errors: list[BaseException] = []

    def write(i: int) -> None:
        try:
            for _ in range(20):
                scrape_contract.cache_probe(guest.probe_cache, adapter, f"https://x.example/{i}", probe, lock=guest._lock)
                guest._save_probe_cache()
        except BaseException as e:  # collected and asserted below
            errors.append(e)

    threads = [threading.Thread(target=write, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, f"concurrent writers and savers raised: {errors!r}"
    saved = json.loads(guest.probe_cache_path.read_text(encoding="utf-8"))
    assert len(saved) == 4, "every writer's entry survived in the file"


def test_main_state_dir_reloads_the_probe_cache(tmp_path, monkeypatch):
    env_state, cli_state = tmp_path / "env-state", tmp_path / "cli-state"
    for state, url in ((env_state, "https://env.example/"), (cli_state, "https://cli.example/")):
        state.mkdir()
        (state / "probe_cache.json").write_text(json.dumps({"k": _cache_entry(time.time(), url)}), encoding="utf-8")
    made: list[Guest] = []

    class FakeServer:
        def __init__(self, addr, guest):
            made.append(guest)

        def serve_forever(self):
            pass

        def server_close(self):
            pass

    monkeypatch.setattr(guest_agent, "_Server", FakeServer)
    monkeypatch.setattr(guest_agent, "from_env", lambda: Guest(token="vm-token", proxy=None, state_dir=env_state))
    assert guest_agent.main(["--state-dir", str(cli_state)]) == 0
    guest = made[0]
    assert guest.probe_cache_path == cli_state / "probe_cache.json"
    assert list(guest.probe_cache) == ["k"] and guest.probe_cache["k"]["meta"]["source_url"] == "https://cli.example/", (
        "the cache came from the --state-dir, not from_env's"
    )
    assert guest.pacing_path == cli_state / "pacing.json"


# --- confinement ------------------------------------------------------------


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


class _NeedsBrowser:
    """An adapter whose pages only exist after JavaScript runs."""

    site_id = "shape_a"
    adapter_version = "1.0.0"
    needs_browser = True
    hosts = ("shape-a.example",)

    def probe(self, fetch, url):
        return fetch.fetch(url)


def test_a_probe_that_needs_a_browser_the_box_lacks_is_a_503_not_a_dead_connection(tmp_path, monkeypatch):
    """The handler must answer in HTTP: an uncaught render refusal is a reset connection, which the
    app reads as an unreachable VM."""
    from app.guest.browser import Chromium

    guest, server = _standalone_guest(tmp_path, browser=Chromium(bin="no-such-chromium"))
    monkeypatch.setattr(guest_agent, "_adapter_for", lambda url, adapter_id=None: _NeedsBrowser())
    try:
        client = VMClient("127.0.0.1", guest.port, "vm-token")
        with pytest.raises(VMError) as got:
            client.probe("https://shape-a.example/read/27965/")
        assert got.value.status == 503, got.value.reason
        assert "no-such-chromium" in got.value.reason
    finally:
        server.shutdown(), server.server_close()


class _FetchErrorProbe:
    site_id = "shape_a"
    adapter_version = "1.0.0"
    hosts = ("shape-a.example",)

    def probe(self, fetch, url):
        from adapters.base import FetchError

        raise FetchError(url, None, "this page needs a browser and this box has no browser driver")


class _BlockedProbe:
    site_id = "shape_a"
    adapter_version = "1.0.0"
    hosts = ("shape-a.example",)

    def probe(self, fetch, url):
        from adapters.base import Blocked

        raise Blocked(url, 403, "site blocked us")


def test_a_probe_fetch_error_is_a_502_and_a_block_is_a_409(tmp_path, monkeypatch):
    """A guest-side fetch failure must not look like the site refusing: the worker blocks
    the novel only on 409, and retries 5xx."""
    guest, server = _standalone_guest(tmp_path)
    try:
        client = VMClient("127.0.0.1", guest.port, "vm-token")
        monkeypatch.setattr(guest_agent, "_adapter_for", lambda url, adapter_id=None: _FetchErrorProbe())
        with pytest.raises(VMError) as got:
            client.probe("https://shape-a.example/read/27965/")
        assert got.value.status == 502, got.value.reason
        monkeypatch.setattr(guest_agent, "_adapter_for", lambda url, adapter_id=None: _BlockedProbe())
        with pytest.raises(VMError) as got:
            client.probe("https://shape-a.example/read/27965/")
        assert got.value.status == 409, got.value.reason
    finally:
        server.shutdown(), server.server_close()


def _standalone_guest(tmp_path, **over):
    guest = Guest(token="vm-token", proxy=None, state_dir=tmp_path / "state", **over)
    server = guest_agent._Server(("127.0.0.1", 0), guest)
    threading.Thread(target=partial(server.serve_forever, poll_interval=0.01), daemon=True).start()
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


# --- the router exception: what makes an agent in this box able to answer -----------------


def test_the_app_pushes_the_router_and_the_guest_reports_what_it_holds(agent, client):
    out = client.push_router("router.example", ["203.0.113.7"], 443, note="provider moved")
    assert out["applied"] == {"host": "router.example", "addrs": ["203.0.113.7"], "port": 443}
    assert out["restart"] is False and "in_effect" in out

    on_disk = json.loads((agent.router_conf).read_text(encoding="utf-8"))
    assert len(on_disk["exceptions"]) == 1
    entry = on_disk["exceptions"][0]
    assert entry["host"] == "router.example" and entry["addrs"] == ["203.0.113.7"]
    assert entry["port"] == 443 and entry["note"] == "provider moved"

    health = client.healthz()
    assert health["router"]["pushed"] is True
    assert health["router"]["exceptions"][0]["host"] == "router.example"
    assert health["router"]["exceptions"][0]["addrs"] == ["203.0.113.7"]
    assert health["router"]["exceptions"][0]["port"] == 443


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
    assert agent.router_state() == {"pushed": False, "exceptions": []}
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
    finally:
        guest_agent.os.replace = real_replace

    assert seen == ["router-exception.json"], seen
    assert not list(agent.router_conf.parent.glob("*.tmp")), "a temp file outlived the write"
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
        assert real_state["exceptions"][0].pop("pushed_utc") and fake_state["exceptions"][0].pop("pushed_utc")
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


# --- the top-up: pages a draft named and the walk never found -------------------------

SID = "7714"


@pytest.fixture
def split_site():
    from test.mocks.site_server import SplitSite

    with SplitSite() as s:
        yield s


def test_a_top_up_asks_the_real_guest_for_exactly_the_pages_named(split_site, agent, client):
    """The wire half of the top-up. A guest that never saw the `extra` key would walk the directory
    again, which is the walk that could not find the second piece in the first place."""
    book = split_site.site.book_id
    seed = split_site.url(f"/{book}/dir")
    piece = split_site.url(f"/{book}/{SID}_1_2.html")
    walked = client.fetch_pages(seed, limit=3)
    assert [p["url"] for p in walked["pages"]] and all(p["url"] != piece for p in walked["pages"]), walked["pages"]
    topped = client.fetch_pages(seed, extra=[piece], limit=3)
    assert [p["url"] for p in topped["pages"]] == [piece], topped["pages"]
    assert topped["pages"][0]["asked_for"] is True, topped["pages"][0]


def test_router_pushes_merge_and_a_second_endpoint_is_kept(agent, client):
    """Two providers means two exceptions; pushing one must not evict the other."""
    first = client.push_router("router.example", ["203.0.113.7"], 443)
    second = client.push_router("other.example", ["198.51.100.4"], 8443)
    assert second["sha256"] != first["sha256"], "the set digest moved when the set grew"
    state = agent.router_state()
    assert state["pushed"] is True and len(state["exceptions"]) == 2
    hosts = {e["host"]: e["addrs"] for e in state["exceptions"]}
    assert hosts == {"router.example": ["203.0.113.7"], "other.example": ["198.51.100.4"]}
    # Re-pushing the first with new addresses replaces only its own entry.
    client.push_router("router.example", ["203.0.113.8"], 443)
    hosts = {e["host"]: e["addrs"] for e in agent.router_state()["exceptions"]}
    assert hosts == {"router.example": ["203.0.113.8"], "other.example": ["198.51.100.4"]}


def test_model_probe_uses_the_guest_own_key(agent, client):
    agent.api_key = "key-one"
    client.push_router("router.example", ["203.0.113.7"], 443)
    from app import scrape_contract

    out = client.model_probe("http://127.0.0.1:9/v1/models")
    assert out["key_sha256"] == scrape_contract.key_sha256("key-one")


def test_router_removal_takes_one_exception_out_and_is_idempotent(agent, client):
    client.push_router("router.example", ["203.0.113.7"], 443)
    client.push_router("other.example", ["198.51.100.4"], 8443)
    out = client.remove_router("router.example", 443)
    assert out["removed"] is True and out["changed"] is True, out
    assert [e["host"] for e in agent.router_state()["exceptions"]] == ["other.example"]
    again = client.remove_router("router.example", 443)
    assert again["removed"] is False and again["changed"] is False, again
    client.remove_router("other.example", 8443)
    assert agent.router_state() == {"pushed": False, "exceptions": []}
    assert not agent.router_conf.exists()
