"""The browser tier: what the fetcher asks a renderer for, and what a renderer has to survive."""

from __future__ import annotations

import subprocess
import threading

import pytest

from adapters.base import Blocked, Fetched, FetchError
from app.fetch import HttpFetcher
from app.guest import browser as B
from app.scrape_contract import collect_evidence
from test.mocks.site_server import MockSite

HTML = b"<html><body><p>chapter text</p></body></html>"
PROXY = "http://127.0.0.1:8888"


class FakeBrowser:
    """Records what it was asked to render, and hands back a DOM."""

    def __init__(self, body: bytes = HTML) -> None:
        self.body = body
        self.asked: list[dict] = []

    def render(self, url: str, *, site: str = "", user_agent: str = "") -> bytes:
        self.asked.append({"url": url, "site": site, "user_agent": user_agent})
        return self.body


# --- what the fetcher asks for ----------------------------------------------


def test_a_site_that_needs_a_browser_is_rendered_without_the_adapter_asking():
    box = FakeBrowser()
    with HttpFetcher(browser=box, needs_browser=True, site="js_site", user_agent="UA/1") as f:
        out = f.fetch("https://js.example/read/1.html")
    assert out.via == "browser" and out.body == HTML
    assert box.asked == [{"url": "https://js.example/read/1.html", "site": "js_site", "user_agent": "UA/1"}]


def test_a_bulk_file_is_bytes_even_on_a_site_that_needs_a_browser(site: MockSite):
    box = FakeBrowser()
    with HttpFetcher(browser=box, needs_browser=True, site="shape_a") as f:
        assert f.bytes_only().fetch(site.url("/read/27965/bulk.txt")).via == "http"
    assert box.asked == []


def test_one_call_can_insist_on_either_tier(site: MockSite):
    box = FakeBrowser()
    with HttpFetcher(browser=box, needs_browser=False) as f:
        assert f.fetch(site.url("/read/27965/2.html"), browser=True).via == "browser"
        assert f.fetch(site.url("/read/27965/2.html"), browser=False).via == "http"
    assert [a["url"] for a in box.asked] == [site.url("/read/27965/2.html")]


def test_a_box_that_cannot_render_says_so_by_name():
    with HttpFetcher(needs_browser=True) as f, pytest.raises(FetchError) as exc:
        f.fetch("https://a.example/x")
    assert "no browser driver" in str(exc.value)


def test_a_render_that_brought_no_dom_says_what_the_browser_said():
    """A load failure exits 0 with an empty DOM; the reason lives on stderr, so it has to travel."""

    class Loud:
        def render(self, url, *, site="", user_agent=""):
            raise FetchError(url, None, "chromium returned no DOM for the page: net::ERR_NAME_NOT_RESOLVED")

    with HttpFetcher(browser=Loud(), needs_browser=True) as f, pytest.raises(FetchError) as exc:
        f.fetch("https://a.example/x")
    assert "ERR_NAME_NOT_RESOLVED" in str(exc.value)


def test_the_browser_tier_carries_a_user_agent_and_drops_the_rest(site: MockSite):
    """Every adapter in this repo fetches with headers, so a rendered page takes the one header it
    can mean and lets chrome set the rest for itself."""
    box = FakeBrowser()
    with HttpFetcher(browser=box, needs_browser=True, user_agent="UA/2") as f:
        out = f.fetch(site.url("/read/27965/2.html"), headers={"user-agent": "UA/1", "referer": "https://a.example/"})
    assert out.via == "browser"
    assert box.asked[0]["user_agent"] == "UA/1"


def test_the_adapter_s_user_agent_reaches_the_renderer_without_an_adapter_asking():
    box = FakeBrowser()
    with HttpFetcher(browser=box, needs_browser=True, user_agent="UA/2") as f:
        f.fetch("https://a.example/x", headers={"accept": "text/html"})
    assert box.asked[0]["user_agent"] == "UA/2"


# --- the evidence pass can bootstrap a site no adapter can read yet ----------


def test_an_empty_page_is_rendered_once_and_only_when_there_is_a_browser():
    """A JS shell is markup with no words in it; that emptiness is the only evidence a draft can get.
    Inline JS is not words: a shell with a line of bootstrap code in it is still a shell."""
    rendered: list[str] = []
    shell = (
        b"<html><head><script>window.boot = function(){ return fetch('/api/chapters'); };</script>"
        b"<style>.app{display:none}</style></head><body><div id='content'></div></body></html>"
    )

    class Shell:
        browser = None

        def fetch(self, url, *, headers=None, browser=None):
            if browser:
                rendered.append(url)
                return Fetched(url=url, status=200, body="<html><body><p>第一章 青云宗前</p></body></html>".encode())
            return Fetched(url=url, status=200, body=shell)

    bare = Shell()
    collect_evidence(bare, "https://a.example/read/1.html", limit=1, sleep=lambda _s: None)
    assert rendered == [], "a box with no browser must not be asked to render"

    rendered_box = Shell()
    rendered_box.browser = FakeBrowser()
    out = collect_evidence(rendered_box, "https://a.example/read/1.html", limit=1, sleep=lambda _s: None)
    assert rendered == ["https://a.example/read/1.html"]
    assert "\u9752\u4e91\u5b97" in out["pages"][0]["text"], "the rendered page is the evidence"


def test_a_box_whose_chromium_is_missing_is_not_asked_to_render():
    """The guest always carries the browser object; `installed` is the fact that decides, not its presence."""

    class NotInstalled:
        installed = False

        def render(self, url, *, site="", user_agent=""):
            raise AssertionError("must not render")

    asked: list[bool] = []
    shell = b"<html><head><script src='/app.js'></script></head><body><div id='content'></div></body></html>"

    class Fetcher:
        browser = NotInstalled()

        def fetch(self, url, *, headers=None, browser=None):
            asked.append(bool(browser))
            return Fetched(url=url, status=200, body=shell)

    collect_evidence(Fetcher(), "https://a.example/read/1.html", limit=1, sleep=lambda _s: None)
    assert asked == [False], "a box whose binary is missing must keep what plain HTTP gave it"


def test_a_render_that_dies_during_evidence_travels_as_its_own_error():
    """A box that cannot render is not a site that refused: the error has to keep its own name all
    the way to the listener, or the operator chases the wrong end of the wire."""

    class Dies:
        installed = True

        def render(self, url, *, site="", user_agent=""):
            raise B.NoBrowser("chromium exited 139")

    shell = b"<html><body><div id='c'></div></body></html>"

    class Fetcher:
        browser = Dies()

        def fetch(self, url, *, headers=None, browser=None):
            if browser:
                return self.browser.render(url)
            return Fetched(url=url, status=200, body=shell)

    with pytest.raises(B.NoBrowser):
        collect_evidence(Fetcher(), "https://a.example/read/1.html", limit=1, sleep=lambda _s: None)


# --- the renderer itself -----------------------------------------------------


def test_the_argv_goes_through_the_proxy_and_keeps_one_profile_per_site(tmp_path):
    box = B.Chromium(bin="chromium", proxy="http://127.0.0.1:8888", profiles=tmp_path / "profiles")
    argv = box.argv("https://a.example/read/1.html", site="a_example", user_agent="UA/1")
    assert argv[0] == "chromium" and argv[-1] == "https://a.example/read/1.html"
    assert "--proxy-server=http://127.0.0.1:8888" in argv, "egress is the proxy's gate, not chrome's"
    assert f"--user-data-dir={tmp_path / 'profiles' / 'a_example'}" in argv
    assert "--user-agent=UA/1" in argv and "--dump-dom" in argv
    assert any(a.startswith("--virtual-time-budget=") for a in argv), "JS needs time to run"
    assert "--no-sandbox" in argv, "the agent unit has no capabilities to sandbox with"


def test_a_profile_name_that_is_not_a_path_cannot_escape_the_profiles_dir(tmp_path):
    box = B.Chromium(profiles=tmp_path / "profiles")
    argued = next(a for a in box.argv("https://a/x", site="../../etc/passwd") if a.startswith("--user-data-dir="))
    assert argued == f"--user-data-dir={tmp_path / 'profiles' / 'etc-passwd'}"


def test_a_missing_binary_is_a_named_refusal_and_never_a_spawn(tmp_path):
    box = B.Chromium(bin="no-such-chromium-here", profiles=tmp_path / "p")
    assert box.installed is False
    with pytest.raises(B.NoBrowser) as exc:
        box.render("https://a.example/x")
    assert "no-such-chromium-here" in str(exc.value)


def test_a_box_already_rendering_says_busy_and_not_missing(tmp_path, monkeypatch):
    """Contention is a wait, not an incapacity: the two must not arrive wearing the same name."""
    monkeypatch.setattr(B.shutil, "which", lambda _n: "/usr/bin/chromium")
    box = B.Chromium(proxy=PROXY, profiles=tmp_path / "p", timeout_s=0.3)
    box._one_at_a_time.acquire()
    try:
        with pytest.raises(B.BrowserBusy):
            box.render("https://a.example/x")
    finally:
        box._one_at_a_time.release()


def test_a_render_with_no_proxy_is_refused_instead_of_hanging(tmp_path, monkeypatch):
    """Nothing in this box reaches a site directly, so an unproxied render would sit in the
    firewall's drop counter for its whole timeout instead of saying what is wrong."""
    monkeypatch.setattr(B.shutil, "which", lambda _n: "/usr/bin/chromium")
    box = B.Chromium(profiles=tmp_path / "p", timeout_s=30.0)
    with pytest.raises(FetchError) as exc:
        box.render("https://a.example/x")
    assert "ARMARIUM_GUEST_PROXY" in str(exc.value)


def test_a_renderer_that_exits_non_zero_says_what_it_said(tmp_path, monkeypatch):
    def run(argv, **_kw):
        return subprocess.CompletedProcess(argv, 1, b"", b"chromium: error while loading shared libraries")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(B.shutil, "which", lambda _n: "/usr/bin/chromium")
    with pytest.raises(B.NoBrowser) as exc:
        B.Chromium(proxy=PROXY, profiles=tmp_path / "p").render("https://a.example/x")
    assert "shared libraries" in str(exc.value)


def test_one_render_at_a_time_because_the_box_has_one_memory_ceiling(tmp_path, monkeypatch):
    started = threading.Event()
    release = threading.Event()

    def run(argv, **_kw):
        started.set()
        release.wait(5)
        return subprocess.CompletedProcess(argv, 0, HTML, b"")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(B.shutil, "which", lambda _n: "/usr/bin/chromium")
    box = B.Chromium(proxy=PROXY, profiles=tmp_path / "p", timeout_s=0.3)
    threading.Thread(target=lambda: box.render("https://a/1"), daemon=True).start()
    assert started.wait(5)
    with pytest.raises(B.BrowserBusy) as exc:
        box.render("https://a/2")
    assert "already rendering" in str(exc.value)
    release.set()


def test_a_missing_dom_is_a_site_that_never_answered(tmp_path, monkeypatch):
    """A load failure is the same fact the http tier raises `Blocked` for, so the app parks the
    novel instead of retrying a page that is not there."""

    def run(argv, **_kw):
        return subprocess.CompletedProcess(argv, 0, b"", b"ERROR: Page load failed: net::ERR_NAME_NOT_RESOLVED")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(B.shutil, "which", lambda _n: "/usr/bin/chromium")
    with pytest.raises(Blocked) as exc:
        B.Chromium(proxy=PROXY, profiles=tmp_path / "p").render("https://a.example/x")
    assert "returned no DOM" in str(exc.value) and "ERR_NAME_NOT_RESOLVED" in str(exc.value)


def test_the_agent_reports_whether_it_can_render(tmp_path, monkeypatch):
    from app.guest.agent import Guest

    guest = Guest(token="t", state_dir=tmp_path / "g", browser=B.Chromium(bin="no-such-chromium", profiles=tmp_path / "p"))
    assert guest.healthz()["agents"]["browser"] == "not installed"
    monkeypatch.setattr(B.shutil, "which", lambda _n: "/usr/bin/chromium")
    assert guest.healthz()["agents"]["browser"] == "/usr/bin/chromium"


def test_the_guest_hands_the_adapter_s_identity_to_the_renderer(tmp_path):
    from app.guest.agent import Guest

    class Adapter:
        site_id = "js_site"
        user_agent = "UA/9"
        needs_browser = True

    guest = Guest(token="t", state_dir=tmp_path / "g", browser=FakeBrowser())
    with guest.fetcher(Adapter()) as f:
        assert (f.needs_browser, f.site, f.user_agent) == (True, "js_site", "UA/9")
        assert f.fetch("https://a.example/x").via == "browser"
    with guest.fetcher(None) as f:
        assert f.needs_browser is False and f.site == ""
    assert guest.fetcher(site="a.example").site == "a.example", "the evidence pass has no adapter: the site names the profile"
