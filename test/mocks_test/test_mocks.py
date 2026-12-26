"""The mocks themselves are tested."""

from __future__ import annotations

import re
import threading
import time
from dataclasses import FrozenInstanceError
from pathlib import Path

import httpx
import pytest

from app import scrape_contract
from app.fetch import DEFAULT_USER_AGENT, Blocked, HttpFetcher
from app.llm import Provider
from app.scrape_contract import collect_evidence
from test.mocks.llm_server import DEFAULT_ANSWER, MOCK_KEY, MockRouter
from test.mocks.site_server import BOOK_ID, DOWNLOAD_HOSTS, MockSite, SplitSite
from test.mocks.synthetic_site import SYNTH_TITLE, chapter_titles, pilot_like, split_like
from test.mocks.vm_stub import MockVM

CHAPTER_URL = f"/read/{BOOK_ID}/2.html"
LANDING = f"/txt/dl-{BOOK_ID}.html"


def get(site: MockSite, path: str, *, referer: str | None = None) -> bytes:
    headers = {"referer": referer} if referer else None
    with HttpFetcher() as fetch:
        return fetch.fetch(site.url(path), headers=headers).body


def download_links(site: MockSite) -> list[str]:
    """The absolute URLs as the landing page actually prints them — discovered, never built."""
    html = get(site, LANDING).decode("utf-8", "replace")
    return [m for m in html.split('"') if "doaction.php" in m and m.startswith("http")]


def fetch_url(site: MockSite, url: str, *, referer: str | None = None):
    headers = {"referer": referer} if referer else None
    with HttpFetcher() as fetch:
        return fetch.fetch(url, headers=headers)


# --- mock site ---------------------------------------------------------------


def test_a_tweaked_site_does_not_leak_into_the_next_call():
    """The generators are cached, so a handed-out site must be a copy the caller can
    only change for itself: fields are frozen and `paths` is a fresh dict."""
    first = pilot_like(book_id=BOOK_ID, chapters=3)
    expected_paths = dict(first.paths)
    assert expected_paths, "the fixture generated no pages to protect"
    with pytest.raises(FrozenInstanceError):
        first.title = "tweaked"
    assert first.title == SYNTH_TITLE, "the frozen assignment took effect anyway"
    first.paths.clear()
    again = pilot_like(book_id=BOOK_ID, chapters=3)
    assert again is not first and again.paths is not first.paths, "the cached site was handed out directly"
    assert again.title == SYNTH_TITLE, "the tweak reached the cached site"
    assert again.paths == expected_paths, "clearing the first site's paths emptied the cached one"
    again.paths.clear()
    third = pilot_like(book_id=BOOK_ID, chapters=3)
    assert third.paths == expected_paths, "clearing a second copy reached the cache too"


def test_the_split_site_serves_only_what_the_generator_wrote():
    """Shape C over a socket: a page that is not in the generator is a 404, not a guess."""
    site = split_like()
    book, sid = site.book_id, "7714"
    with SplitSite(site) as split:
        paths = {f"/{book}/dir", f"/{book}/{sid}_1.html", f"/{book}/{sid}_1_2.html"}
        with HttpFetcher() as fetch:
            for path in sorted(paths):
                assert fetch.fetch(split.url(path)).body == site.paths[path], path
            marks = {p: b"(1/2)" in fetch.fetch(split.url(p)).body for p in sorted(paths)}
            assert marks[f"/{book}/{sid}_1.html"] is True, "the first piece does not say which piece it is"
            assert marks[f"/{book}/{sid}_1_2.html"] is False, "the last piece is not marked 1/2"
            # and a url the site never wrote is a failure, not a page somebody might stitch in
            asked = split.url(f"/{book}/{sid}_1_9.html")
            walked = collect_evidence(fetch, split.url(f"/{book}/dir"), extra=[asked], sleep=lambda _s: None)
            assert walked["pages"] == [], walked["pages"]
            assert [(f["status"], f["url"]) for f in walked["failures"]] == [(404, asked)]
        assert f"/{book}/{sid}_1_2.html" in split.paths_seen()
        # The wire is shape A's wire: one user agent, spelled once, and it is the box's own. A shape-C
        # adapter that declared a UA of its own would be visible here and nowhere else.
        assert [r["uas"] for r in split.requests] == [[DEFAULT_USER_AGENT]] * len(split.requests), split.requests


def test_serves_the_committed_fixture_verbatim(site):
    body = get(site, CHAPTER_URL)
    assert b'id="Content"' in body
    assert "作者有话要说".encode() in body and "第1章".encode() in body


def test_synopsis_is_at_1_html_and_chapter_1_at_2_html(site):
    assert "内容简介".encode() in get(site, f"/read/{BOOK_ID}/1.html")
    assert "第1章".encode() in get(site, CHAPTER_URL)
    chapter_two = chapter_titles(61, "shape-a|titles")[1].split(" ", 1)[1]
    assert chapter_two.encode() in get(site, f"/read/{BOOK_ID}/3.html")
    assert "第2章".encode() in get(site, f"/read/{BOOK_ID}/").decode().encode()


def test_index_lists_62_entries_in_the_sites_own_order(site):
    assert get(site, f"/read/{BOOK_ID}/").decode().count("<li>") == 62


def test_bulk_is_gb18030_crlf_and_is_the_file_the_generator_produced(site):
    raw = site.bulk_bytes()
    assert raw == pilot_like(book_id=BOOK_ID).paths[f"/download/{BOOK_ID}.txt"], (
        "the mock serves exactly what the seed produces - nothing reads a disk, so a clone cannot differ"
    )
    with pytest.raises(UnicodeDecodeError):
        raw.decode("utf-8"), "it really is GB18030, not UTF-8 dressed up"
    assert "例书".encode("gb18030") in raw


def test_bulk_truncation_fault_produces_the_paywall_shape(site):
    whole = site.bulk_bytes()
    site.faults["truncated_bulk"] = True
    cut = site.bulk_bytes()
    assert len(cut) < len(whole)
    assert "章节错误".encode("gb18030") in cut or len(cut) < len(whole) // 2


def test_download_needs_the_landing_page_referer_and_the_token(site):
    links = download_links(site)
    assert len(links) == 2 and all("pass=" in link for link in links)
    with pytest.raises(Blocked) as exc:
        fetch_url(site, links[0])
    assert exc.value.status == 403, "no Referer -> direct access denied"
    assert len(fetch_url(site, links[0], referer=site.url(LANDING)).body) > 100_000

    site.faults["require_pass"] = True
    stripped = links[0].split("?")[0] + "?e=1"
    with pytest.raises(Blocked):
        fetch_url(site, stripped, referer=site.url(LANDING))


def test_two_mirrors_are_discoverable_and_the_second_one_works(site):
    links = download_links(site)
    hosts = {link.split("/")[3] for link in links}
    assert hosts == set(DOWNLOAD_HOSTS), "each link still stands for its own original mirror"
    site.faults["first_mirror_down"] = True
    down, up = (links[0], links[1]) if DOWNLOAD_HOSTS[0] in links[0] else (links[1], links[0])
    assert fetch_url(site, down, referer=site.url(LANDING)).status == 503
    assert len(fetch_url(site, up, referer=site.url(LANDING)).body) > 100_000, "the other mirror serves it"


def test_landing_page_can_link_nothing(site):
    site.faults["no_bulk_link"] = True
    assert download_links(site) == []


def test_rate_limit_and_bot_wall_look_the_same_from_the_outside(site):
    site.faults["rate_limit"] = 1
    with pytest.raises(Blocked) as exc:
        get(site, CHAPTER_URL)
    assert exc.value.status == 429
    assert get(site, CHAPTER_URL), "the limit was for one request"
    site.faults["block_chapters"] = True
    with pytest.raises(Blocked) as exc:
        get(site, CHAPTER_URL)
    assert exc.value.status == 403


def test_watermark_injection_lands_inside_the_body(site):
    clean = get(site, CHAPTER_URL).decode()
    dirty = ""
    site.faults["watermark"] = True
    dirty = get(site, CHAPTER_URL).decode()
    assert "示例水印" in dirty and "示例水印" not in clean


def test_index_faults_move_the_list_not_the_content(site):
    site.faults["shuffle_index"] = True
    html = get(site, f"/read/{BOOK_ID}/").decode()
    assert html.index("第3章") < html.index("第2章")
    site.faults["shuffle_index"] = False
    site.faults["drop_chapter"] = 2
    assert "第2章".encode() not in get(site, f"/read/{BOOK_ID}/")


def test_novel_swap_replaces_the_identity(site):
    site.faults["swap_novel"] = True
    assert "另一本完全不一样的书" in get(site, f"/read/{BOOK_ID}/").decode()
    assert "例书" not in get(site, f"/read/{BOOK_ID}/").decode().split("<h1>")[1].split("</h1>")[0]


def test_requests_are_recorded_for_gates(site):
    get(site, LANDING)
    get(site, CHAPTER_URL, referer=site.url(f"/read/{BOOK_ID}/"))
    paths, recs = site.paths_seen(), site.requests
    assert any(LANDING in p for p in paths)
    assert recs[-1]["referer"].endswith("/") and "ua" in recs[-1]


def test_the_mock_is_generated_and_there_is_nothing_to_read_off_disk(site):
    """There is no `fixtures/` in this repository at all, which is the whole point."""
    assert not (Path(__file__).resolve().parents[2] / "fixtures").exists(), (
        "a fixtures/ directory reappearing means site bytes came back into the repository"
    )
    served = site.bulk_bytes()
    assert served == pilot_like(book_id=BOOK_ID).paths[f"/download/{BOOK_ID}.txt"]
    assert 300_000 < len(served) < 1_000_000, "the full 61-chapter structure, not a 3-chapter slice"
    assert site.bulk_doc().numbers == list(range(1, 62))


# --- mock router --------------------------------------------------------------


def call(router: MockRouter, system: str, user: str = "x", *, key: str = MOCK_KEY) -> httpx.Response:
    return httpx.post(
        f"{router.base_url}/chat/completions",
        headers={"authorization": f"Bearer {key}"},
        json={
            "model": router.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        },
        timeout=10,
    )


def test_router_is_openai_compatible_and_keyed(router):
    assert httpx.get(f"{router.base_url}/models").status_code == 401
    ok = httpx.get(f"{router.base_url}/models", headers={"authorization": f"Bearer {MOCK_KEY}"}, timeout=10)
    assert ok.status_code == 200 and ok.json()["data"][0]["id"] == router.model
    data = call(router, "Answer briefly.", "你好").json()
    assert data["choices"][0]["message"]["content"]
    assert data["usage"]["prompt_tokens"] > 0 and data["usage"]["completion_tokens"] > 0


def test_scripting_is_per_model_and_the_last_entry_repeats(router):
    """The mock scripts on the model, because that is all the wire says."""
    router.script(**{router.model: [{"answer": "ONE"}, {"answer": "TWO"}]})
    assert "ONE" in call(router, "q").json()["choices"][0]["message"]["content"]
    assert "TWO" in call(router, "q").json()["choices"][0]["message"]["content"]
    assert "TWO" in call(router, "q").json()["choices"][0]["message"]["content"]


def test_a_scripted_raw_body_is_sent_verbatim(router):
    """A test can put exact bytes on the wire, which is how a malformed answer is proved."""
    router.script(**{router.model: [{"raw": {"detail": "not-json"}, "status": 500}]})
    got = call(router, "q")
    assert got.status_code == 500 and got.json() == {"detail": "not-json"}


def test_reset_clears_scripts_and_the_log(router):
    router.script(**{router.model: ["scripted"]})
    call(router, "q")
    router.reset()
    assert router.requests() == []
    assert DEFAULT_ANSWER in call(router, "q").json()["choices"][0]["message"]["content"]


def test_faults_are_scoped_per_model(router):
    other = Provider.from_settings(
        {
            "base_url": router.base_url,
            "model": "other-model",
            "retries": 0,
        }
    )
    router.faults(status={"other-model": 503})
    assert call(router, "q").status_code == 200
    got = httpx.post(
        f"{router.base_url}/chat/completions",
        headers={"authorization": f"Bearer {MOCK_KEY}", "content-type": "application/json"},
        json={"model": other.model, "messages": [{"role": "user", "content": "x"}]},
        timeout=10,
    )
    assert got.status_code == 503, "the fault applied to the model it names and to no other"


# --- mock VM ------------------------------------------------------------------


def test_vm_requires_the_machine_token_on_every_endpoint(site, tmp_path):
    with MockVM(site=site, token="vm-token", state_dir=tmp_path) as vm:
        base = f"http://{vm.host}:{vm.port}"
        assert httpx.get(f"{base}/guest/healthz").status_code == 401
        assert vm.healthz()["ok"] is True
        bad = httpx.post(f"{base}/dispatch/probe", json={"url": site.url("/")}, timeout=10)
        assert bad.status_code == 401, "the probe endpoint is not public either"
        probed = httpx.post(f"{base}/guest/model_probe", json={"models_url": ""}, timeout=10)
        assert probed.status_code == 401, "the model probe answers with the box's key, so it is not public"


def test_the_vm_probes_the_router_with_its_own_key(tmp_path, site, router):
    models = f"{router.base_url}/models"
    with MockVM(site=site, state_dir=tmp_path, model_key=MOCK_KEY) as vm:
        dark = vm.model_probe(models)
        assert dark["ok"] is False and dark["status"] is None and dark["router_pushed"] is False, dark
        assert "no router exception" in dark["reason"] and dark["key_sha256"], dark

        vm.apply_router("router.example", ["203.0.113.7"], 443)
        ok = vm.model_probe(models)
        assert ok["ok"] is True and ok["status"] == 200 and ok["router_pushed"] is True, ok
        assert ok["models"] >= 1 and ok["key_sha256"], ok
        assert MOCK_KEY not in str(ok.values()), "the answer reports the key it used, never the key"
        assert ok["key_sha256"] == vm.healthz()["agents"]["key_sha256"], "health and probe agree"

    with MockVM(site=site, state_dir=tmp_path, model_key="rotated-away-last-month") as stale:
        stale.apply_router("router.example", ["203.0.113.7"], 443)
        refused = stale.model_probe(models)
        assert refused["ok"] is False and refused["status"] == 401, refused
        assert "rebuild" in refused["reason"], refused

    with MockVM(site=site, state_dir=tmp_path, model_key="") as keyless:
        keyless.apply_router("router.example", ["203.0.113.7"], 443)
        none = keyless.model_probe(models)
        assert none["ok"] is False and none["key"] is False and none["status"] is None, none
        assert "no model key" in none["reason"] and none["key_sha256"] == "", none

    with MockVM(site=site, state_dir=tmp_path, model_key=MOCK_KEY) as away:
        away.apply_router("router.example", ["203.0.113.7"], 443)
        unreachable = away.model_probe("http://127.0.0.1:9/v1/models")
        assert unreachable["ok"] is False and "could not reach" in unreachable["reason"], unreachable


def test_vm_healthz_reports_firewall_state_for_the_doctor(site, tmp_path):
    with MockVM(site=site, state_dir=tmp_path) as vm:
        info = vm.healthz()
        assert info["ok"] and info["firewall"]["active"] is True
        egress = info["firewall"]["egress"]
        assert egress["deny_private"] and egress["deny_direct_80_443"] and egress["proxy_only"]
        assert egress["router_exception"] == "none" and info["router"] == {"pushed": False, "exceptions": []}
        assert egress["app_exception"]

        vm.apply_router("router.example", ["203.0.113.7"], 443)
        info = vm.healthz()
        assert info["router"]["pushed"] is True
        assert info["router"]["exceptions"] == [
            {
                "host": "router.example",
                "addrs": ["203.0.113.7"],
                "port": 443,
                "pushed_utc": info["router"]["exceptions"][0]["pushed_utc"],
                "sha256": info["router"]["exceptions"][0]["sha256"],
            }
        ]
        assert info["firewall"]["egress"]["router_exception"] == "443 to 203.0.113.7 (router.example)"


def test_vm_healthz_reports_adapters_the_way_the_guest_does(site, tmp_path):
    """The doctor reads these keys; a list where the guest says dict would survive a len() and fail in production."""
    source = (Path(__file__).resolve().parents[2] / "adapters" / "examples" / "shape_a.py").read_text(encoding="utf-8")
    version = re.search(r'ADAPTER_VERSION = "([^"]+)"', source).group(1)
    with MockVM(site=site, state_dir=tmp_path) as vm:
        info = vm.healthz()
        assert info["adapters"] == {} and info["refused_adapters"] == {}, info

        vm.apply_adapter("shape_a", source)
        info = vm.healthz()
        assert info["adapters"] == {"shape_a": version}, info["adapters"]
        assert info["adapter_digests"].get("shape_a"), info["adapter_digests"]

        vm.refused_adapters["goodsite"] = ["adapter has no bulk_chapters()"]
        assert vm.healthz()["refused_adapters"] == {"goodsite": ["adapter has no bulk_chapters()"]}

        vm.refused_adapters["shape_a"] = ["boot refused"]
        vm.apply_adapter("shape_a", source)
        assert "shape_a" not in vm.healthz()["refused_adapters"], "a refusal clears when the adapter loads, as in the guest"


def test_the_mock_box_reports_its_live_runs_and_can_be_asked_to_kill_them(site, tmp_path):
    """The kill's contract on the box the offline suite runs against: a run that is live, a cancel
    that ends it, and nothing posted home for the run that was killed."""
    with MockVM(site=site, state_dir=tmp_path) as vm:
        vm.apply_router("router.example", ["203.0.113.7"], 443)
        vm.faults["agent_hang"] = True
        vm.agent_hang_s = 30.0
        payload = {
            "job_id": "b" * 64,
            "role": "translator",
            "tools": ["read", "write"],
            "files": {"chapter.md": "# 第一章\n"},
            "timeout_s": 60,
        }
        answers: list[tuple[int, dict]] = []
        thread = threading.Thread(target=lambda: answers.append(vm.translate(payload)), daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        while not vm.live_runs() and time.monotonic() < deadline:
            time.sleep(0.02)
        try:
            assert [r["job_id"] for r in vm.live_runs()] == ["b" * 12]
            assert vm.healthz()["agents"]["live"][0]["role"] == "translator"
            said = httpx.post(
                f"http://{vm.host}:{vm.port}/guest/cancel",
                json={"all": True},
                headers={"Authorization": "Bearer vm-token"},
                timeout=10,
            ).json()
            assert said["cancelled"] == ["b" * 12], said
        finally:
            thread.join(20)
        assert not thread.is_alive(), "the run outlived its cancel"
        assert vm.live_runs() == [], "a run that ended is still reported as live"
        status, out = answers[0]
        assert status == 202 and out["state"] == "cancelled" and out["submitted"] is False, out
        assert vm.agent_results == [], "a run the app killed posted its draft home anyway"


def test_the_vm_probes_with_its_one_key(tmp_path, site, router):
    models = f"{router.base_url}/models"
    with MockVM(site=site, state_dir=tmp_path, model_key=MOCK_KEY) as vm:
        vm.apply_router("router.example", ["203.0.113.7"], 443)
        good = vm.model_probe(models)
        assert good["ok"] is True, good
        assert good["key_sha256"] == scrape_contract.key_sha256(MOCK_KEY), good
        vm.model_key = "a-key-the-router-has-not-been-told-about-yet"
        bad = vm.model_probe(models)
        assert bad["ok"] is False and bad["status"] == 401, bad
