"""The mocks themselves are tested.

A mock that lies is worse than no mock: these tests pin the contract the adapter, the
doctor and the pipeline depend on, so a green suite can never mean "the mock agreed".
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from app.fetch import Blocked, HttpFetcher
from app.llm import Provider
from test.mocks.llm_server import DEFAULT_ANSWER, MOCK_KEY, MockRouter
from test.mocks.site_server import BOOK_ID, DOWNLOAD_HOSTS, MockSite
from test.mocks.synthetic_site import chapter_titles, pilot_like
from test.mocks.vm_stub import MockVM

CHAPTER_URL = f"/read/{BOOK_ID}/2.html"
LANDING = f"/txt/dl-{BOOK_ID}.html"


def get(site: MockSite, path: str, *, referer: str | None = None, allow=("127.0.0.1",)) -> bytes:
    headers = {"referer": referer} if referer else None
    with HttpFetcher(allowlist=allow) as fetch:
        return fetch.fetch(site.url(path), headers=headers).body


def download_links(site: MockSite) -> list[str]:
    """The absolute URLs as the landing page actually prints them — discovered, never built."""
    html = get(site, LANDING).decode("utf-8", "replace")
    return [m for m in html.split('"') if "doaction.php" in m and m.startswith("http")]


def fetch_url(site: MockSite, url: str, *, referer: str | None = None):
    headers = {"referer": referer} if referer else None
    with HttpFetcher(allowlist=("127.0.0.1",)) as fetch:
        return fetch.fetch(url, headers=headers)


# --- mock site ---------------------------------------------------------------


def test_serves_the_committed_fixture_verbatim(site):
    body = get(site, CHAPTER_URL)
    assert b'id="Content"' in body
    assert "作者有话要说".encode() in body and "第1章".encode() in body


def test_synopsis_is_at_1_html_and_chapter_1_at_2_html(site):
    assert "内容简介".encode() in get(site, f"/read/{BOOK_ID}/1.html")
    assert "第1章".encode() in get(site, CHAPTER_URL)
    # synthesised from the bulk text: the title, at URL number = chapter number + 1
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
    """There is no `fixtures/` in this repository at all, which is the whole point.

    A committed fixture is somebody's novel, and a mock that falls back to a capture on disk serves
    different bytes on the machine that captured them than on a fresh clone - the tests that hold two
    adapter paths against each other then pass in one place and fail in the other, which is the worst
    shape because the suite looks green from where you sit.
    """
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
    """The mock scripts on the model, because that is all the wire says.

    It used to sniff the role out of the system prompt (`"Reviewer — task contract" in system`) and
    answer in the JSON shape that role's deleted prompt demanded. A real OpenAI router cannot tell
    those apart, so the mock was testing an interface that does not exist — and it broke the moment
    the prompt files it read were deleted, which is the tell: a mock whose behaviour depends on the
    wording of a prompt is a mock of the prompt, not of the router.
    """
    router.script(**{router.model: [{"answer": "ONE"}, {"answer": "TWO"}]})
    assert "ONE" in call(router, "q").json()["choices"][0]["message"]["content"]
    assert "TWO" in call(router, "q").json()["choices"][0]["message"]["content"]
    # the queue is exhausted, so the last entry repeats rather than the mock going silent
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
            "api_key_env": "ARMARIUM_LLM_API_KEY",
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
    """`/guest/model_probe` exists for one fact no other check can produce: whether the router accepts
    the key *this box* was built with. So the mock has to make the request, not grade it.

    The mock router enforces keys for real, so this proves each answer the doctor reads — and proves the
    mock does not answer "fine" to everything, which is the failure rule 44 already found in this file
    once (a mock that forgives the behaviour under test makes every test above it worthless).
    """
    models = f"{router.base_url}/models"
    with MockVM(site=site, state_dir=tmp_path, model_key=MOCK_KEY) as vm:
        # Nothing pushed since this boot: the box's egress is output-policy-drop, so it says so instead of
        # spending the probe's 30 s learning what it already knows. The key facts still come back, because
        # comparing a key against another key needs no network.
        dark = vm.model_probe(models)
        assert dark["ok"] is False and dark["status"] is None and dark["router_pushed"] is False, dark
        assert "no router exception" in dark["reason"] and dark["key_sha256"], dark

        # egress opened, which is what the app does on its own pass before it asks the box for anything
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


def test_vm_writes_the_proxy_config_and_a_journal_line_per_change(site, tmp_path):
    with MockVM(site=site, state_dir=tmp_path, allowlist=()) as vm:
        out = vm.apply_allowlist(["SHAPE-A.EXAMPLE", "dl-one.example"], note="ui add")
        assert out["applied"] == ["dl-one.example", "shape-a.example"], "normalised, sorted"
        assert "shape-a.example" in vm.proxy_conf.read_text()
        assert vm.journal[-1]["unit"] == "armarium-proxy"
        assert "ui add" in vm.journal[-1]["message"]
        assert vm.journal[-1]["sha256"] == vm.allowlist_sha256


def test_vm_refuses_to_fetch_what_is_not_allowlisted(site, tmp_path):
    with MockVM(site=site, state_dir=tmp_path, allowlist=("example.com",)) as vm:
        with pytest.raises(Exception) as exc:
            vm.scrape({"novel_id": 1, "url": site.url(CHAPTER_URL), "mode": "chapter"})
        assert "allow" in str(exc.value).lower() or "not allowed" in str(exc.value).lower()


def test_an_empty_allowlist_denies_everything_rather_than_permitting_it(site, tmp_path):
    """The state every deployment actually starts in, and the one the mock used to paper over.

    The real box seeds `/var/lib/armarium/proxy-allowlist.json` empty at build time and its proxy reads
    an empty list as deny. The mock used to read the same emptiness as "no restriction" - and then
    rewrite its own allowlist to include the origin it was asked for - so every offline scrape ran
    against a box that would have refused nothing, while the real guest refuses everything.
    """
    with MockVM(site=site, state_dir=tmp_path, allowlist=()) as vm:
        assert vm.allowlist == []
        with pytest.raises(Exception) as exc:
            vm.scrape({"novel_id": 1, "url": site.url(CHAPTER_URL), "mode": "chapter"})
        assert "no site allowlist" in str(exc.value), str(exc.value)
        # and the refusal did not quietly invent a policy for itself
        assert vm.allowlist == []


def test_vm_healthz_reports_firewall_state_for_the_doctor(site, tmp_path):
    with MockVM(site=site, state_dir=tmp_path) as vm:
        info = vm.healthz()
        assert info["ok"] and info["firewall"]["active"] is True
        egress = info["firewall"]["egress"]
        assert egress["deny_private"] and egress["deny_direct_80_443"] and egress["proxy_only"]
        # "none" until somebody pushes one. A mock that always claimed a router exception
        # could never show the drift the doctor's vm_agent_router exists to catch.
        assert egress["router_exception"] == "none" and info["router"] == {"pushed": False}
        assert egress["app_exception"]
        assert info["allowlist_sha256"] == vm.allowlist_sha256

        vm.apply_router("router.example", ["203.0.113.7"], 443)
        info = vm.healthz()
        assert info["router"] == {
            "pushed": True,
            "host": "router.example",
            "addrs": ["203.0.113.7"],
            "port": 443,
            "pushed_utc": info["router"]["pushed_utc"],
        }
        assert info["firewall"]["egress"]["router_exception"] == "443 to 203.0.113.7 (router.example)"


def test_reasoning_eats_fault_answers_like_a_real_reasoning_model(router):
    """The fault has to produce the shape the real router produces on budget exhaustion:
    200, no content, finish_reason length, all output tokens counted as reasoning."""
    status, payload = router.handle_completions(
        {"model": "radiance", "max_tokens": 128, "messages": [{"role": "user", "content": "TRANSLATE: x"}]},
        {"authorization": f"Bearer {router.key}"},
    )
    assert payload["choices"][0]["finish_reason"] == "stop" and payload["choices"][0]["message"]["content"]

    router.faults(reasoning_eats=1)
    status, payload = router.handle_completions(
        {"model": "radiance", "max_tokens": 128, "messages": [{"role": "user", "content": "TRANSLATE: x"}]},
        {"authorization": f"Bearer {router.key}"},
    )
    assert status == 200
    assert payload["choices"][0]["message"]["content"] == ""
    assert payload["choices"][0]["finish_reason"] == "length"
    assert payload["usage"]["completion_tokens"] == 128
    assert payload["usage"]["completion_tokens_details"]["reasoning_tokens"] == 128
