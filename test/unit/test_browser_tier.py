"""The browser tier: what the fetcher asks a renderer for, and what a renderer has to survive."""

from __future__ import annotations

import subprocess
import threading

import pytest

from adapters.base import Blocked, Fetched, FetchError
from app.fetch import DEFAULT_USER_AGENT, HttpFetcher
from app.guest import browser as B
from app.scrape_contract import collect_evidence
from test.mocks.site_server import MockSite

HTML = b"<html><body><p>chapter text</p></body></html>"
PROXY = "http://127.0.0.1:8888"


class _FakeProc:
    """A browser process that is there, and is killed when the render is over."""

    pid = 4242
    stderr = None

    def __init__(self, argv=None, **_kw):
        self.argv = argv

    def poll(self):
        return None

    def terminate(self):
        pass

    def wait(self, timeout=None):
        return 0

    def kill(self):
        pass


class FakeBrowser:
    """Records what it was asked to render, and hands back a DOM."""

    #: what this "browser" reports as its own user agent, for the http tier to wear
    NATURAL_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"

    def __init__(self, body: bytes = HTML) -> None:
        self.body = body
        self.asked: list[dict] = []

    def render(self, url: str, *, site: str = "") -> bytes:
        self.asked.append({"url": url, "site": site})
        return self.body

    def user_agent(self) -> str:
        return self.NATURAL_UA


# --- what the fetcher asks for ----------------------------------------------


def test_a_site_that_needs_a_browser_is_rendered_without_the_adapter_asking():
    box = FakeBrowser()
    with HttpFetcher(browser=box, needs_browser=True, site="js_site") as f:
        out = f.fetch("https://js.example/read/1.html")
    assert out.via == "browser" and out.body == HTML
    assert box.asked == [{"url": "https://js.example/read/1.html", "site": "js_site"}]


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
        def render(self, url, *, site=""):
            raise FetchError(url, None, "chromium returned no DOM for the page: net::ERR_NAME_NOT_RESOLVED")

    with HttpFetcher(browser=Loud(), needs_browser=True) as f, pytest.raises(FetchError) as exc:
        f.fetch("https://a.example/x")
    assert "ERR_NAME_NOT_RESOLVED" in str(exc.value)


def test_a_fetch_with_nothing_to_say_does_not_announce_a_client_library(site: MockSite):
    """httpx's own default is the fingerprint of a script, and the wall in front of a novel site is
    very often keyed on it: the evidence pass runs with no adapter, so it has no adapter's UA either.
    """
    with HttpFetcher() as f:
        f.fetch(site.url("/read/27965/"))
    ua = site.requests[-1]["ua"]
    assert ua and "httpx" not in ua.lower(), f"the request said {ua!r}"
    assert ua.startswith("Mozilla/"), ua


def test_the_http_path_wears_the_browser_s_own_user_agent(site: MockSite):
    """The http tier cannot send a browser's UA on its own, so it asks the browser on this box: the
    same real, current UA the browser tier sends, instead of a pinned constant that ages.
    """
    with HttpFetcher(browser=FakeBrowser()) as f:
        f.fetch(site.url("/read/27965/"))
    assert site.requests[-1]["ua"] == FakeBrowser.NATURAL_UA
    assert site.requests[-1]["uas"] == [FakeBrowser.NATURAL_UA], site.requests[-1]["uas"]


def test_no_user_agent_this_ships_names_this_system():
    """The point of a UA is to be an ordinary reader, and a product token in one is the loudest thing a
    wall in front of a novel site can be keyed on. The one string this system sends on its own behalf —
    the floor for a box with no browser to ask — is checked here; the browser tier wears the browser's
    own version, which is current by construction.
    """
    for token in ("AppleWebKit/", "KHTML, like Gecko)", "Chrome/", "Safari/"):
        assert token in DEFAULT_USER_AGENT, f"the floor UA is missing {token!r}: {DEFAULT_USER_AGENT!r}"
    assert "Armarium" not in DEFAULT_USER_AGENT, "the floor UA names this system"
    assert "httpx" not in DEFAULT_USER_AGENT.lower(), "the floor UA names a client library"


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

        def render(self, url, *, site=""):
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

        def render(self, url, *, site=""):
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


def test_the_argv_is_a_real_browser_and_goes_through_the_proxy(tmp_path):
    box = B.Chromium(bin="chromium", proxy="http://127.0.0.1:8888", profiles=tmp_path / "profiles")
    argv = box.argv(9333, site="a_example")
    assert argv[0] == "chromium" and argv[-1] == "about:blank", "the tier navigates itself, over CDP"
    assert "--proxy-server=http://127.0.0.1:8888" in argv, "egress is the proxy's gate, not chrome's"
    assert f"--user-data-dir={tmp_path / 'profiles' / 'a_example'}" in argv
    assert not any(a.startswith("--user-agent") for a in argv), "the browser announces its own version; nothing overrides it"
    assert "--remote-debugging-port=9333" in argv and "--remote-debugging-address=127.0.0.1" in argv
    assert "--disable-blink-features=AutomationControlled" in argv, "attaching must not set navigator.webdriver"


def test_the_argv_carries_no_tell_a_page_can_read(tmp_path):
    """A site that will not answer plain HTTP is usually checking whether it is being read. --headless
    says so in the user agent before a byte of content is fetched, and attaching without the blink flag
    sets navigator.webdriver. Those are the tells; the rest of the launch line is not visible to a
    page at all, --no-sandbox included."""
    box = B.Chromium(bin="chromium", proxy=PROXY, profiles=tmp_path / "profiles")
    argv = " ".join(box.argv(9333, site="a_example"))
    for tell in ("--headless", "--disable-gpu", "--dump-dom", "--virtual-time-budget"):
        assert tell not in argv, f"{tell} announces the tier to every site this box visits"
    assert "--disable-blink-features=AutomationControlled" in argv, "and attaching must not set navigator.webdriver"


def test_a_profile_name_that_is_not_a_path_cannot_escape_the_profiles_dir(tmp_path):
    box = B.Chromium(profiles=tmp_path / "profiles")
    argued = next(a for a in box.argv(9333, site="../../etc/passwd") if a.startswith("--user-data-dir="))
    assert argued == f"--user-data-dir={tmp_path / 'profiles' / 'etc-passwd'}"


def test_the_render_env_names_a_screen_and_a_place_for_the_browser_to_put_its_files(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    box = B.Chromium(profiles=tmp_path / "p")
    box.screen.display = ":97"
    env = box.env()
    assert env["DISPLAY"] == ":97" and env["HOME"] == str(tmp_path / "p")
    assert env["XDG_RUNTIME_DIR"] == str(tmp_path / "p" / "runtime"), "no runtime dir and chromium complains on every start"


def test_a_screen_is_the_box_s_own_and_never_a_caller_s(tmp_path):
    """A caller that could name the display could draw on another render's screen."""
    box = B.Chromium(profiles=tmp_path / "p", screen=B.Screen(bin="no-such-Xvfb", sockets=tmp_path))
    assert box.installed is False, "no browser and no screen: this box cannot render"
    with pytest.raises(B.NoBrowser) as exc:
        box.screen.start()
    assert "no-such-Xvfb" in str(exc.value)


def test_a_display_that_will_not_take_is_tried_again_on_the_next_number(tmp_path, monkeypatch):
    """A stale socket from a server that died, or a number something else is on, is a reason to try
    the next display — not to tell the operator this box cannot render."""
    import subprocess as sp

    (tmp_path / "X90").touch()  # a socket nobody serves: stale, not taken
    tried: list[str] = []

    class Dead:
        """A server that exits at once, saying why — the only place the why exists."""

        returncode = 1

        def __init__(self, argv, **_kw):
            tried.append(argv[1])
            err = _kw.get("stderr")
            if err is not None:
                err.write(b"xvfb: Server already active for display 0\n")

        def poll(self):
            return 1

        def wait(self, timeout=None):
            return 1

    class Up:
        def __init__(self, argv, **_kw):
            tried.append(argv[1])
            (tmp_path / f"X{argv[1].lstrip(':')}").touch()
            self.stderr = None

        def poll(self):
            return None

        def wait(self, timeout=None):
            return None

        def send_signal(self, sig):
            pass

    calls = {"n": 0}

    def popen(argv, **_kw):
        calls["n"] += 1
        return Up(argv) if calls["n"] > 1 else Dead(argv, **_kw)

    monkeypatch.setattr(sp, "Popen", popen)
    monkeypatch.setattr(B.shutil, "which", lambda _n: "/usr/bin/Xvfb")
    screen = B.Screen(bin="Xvfb", sockets=tmp_path)
    assert screen.start() == ":91"
    assert tried == [":90", ":91"], "a display with a stale socket is tried, then abandoned"

    calls["n"] = 0
    monkeypatch.setattr(sp, "Popen", lambda argv, **_kw: Dead(argv, **_kw))
    alone = B.Screen(bin="Xvfb", sockets=tmp_path)
    with pytest.raises(B.NoBrowser) as exc:
        alone.start()
    assert "Server already active" in str(exc.value), "Xvfb's own words, or the operator is guessing"


def test_the_strip_removes_what_a_reader_cannot_see():
    """The bytes are the chapter and a hundred decoys; the page a reader sees is the chapter. A
    renderer that hands back the first one hands an adapter a permutation to write against."""
    script = B.VISIBLE_DOM
    assert "checkVisibility" in script, "the browser's own answer is the only honest test of 'can a reader see this'"
    assert "visibilityProperty" in script and "opacityProperty" in script, (
        "…and it has to be asked about the ways CSS hides: a default call keeps `visibility:hidden` and `opacity:0`"
    )
    assert "outerHTML" in script and "remove" in script
    assert 'closest("head")' in script, "the head is metadata, not furniture: title and og:novel:* must survive"


def test_a_missing_binary_is_a_named_refusal_and_never_a_spawn(tmp_path):
    box = B.Chromium(bin="no-such-chromium-here", profiles=tmp_path / "p")
    assert box.installed is False
    with pytest.raises(B.NoBrowser) as exc:
        box.render("https://a.example/x")
    assert "no-such-chromium-here" in str(exc.value)


def _rendering_box(tmp_path):
    """A box that can render: the binary, the screen and the door are all stubbed out."""
    box = B.Chromium(proxy=PROXY, profiles=tmp_path / "p")
    box.screen = B.Screen(bin="sh", sockets=tmp_path)
    box.screen.display = ":97"
    box.screen.proc = _FakeProc()  # a screen that is already up: nothing to start, nothing to wait for
    return box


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


def test_a_browser_that_never_opens_its_door_says_what_it_said(tmp_path, monkeypatch):
    class Dead(_FakeProc):
        def poll(self):
            return 1

    monkeypatch.setattr(B.shutil, "which", lambda _n: "/usr/bin/chromium")
    monkeypatch.setattr(B, "_free_port", lambda: 1)
    monkeypatch.setattr(subprocess, "Popen", lambda argv, **_kw: Dead())
    monkeypatch.setattr(B.Chromium, "_listening", lambda self, port, deadline: False)
    with pytest.raises(B.NoBrowser) as exc:
        _rendering_box(tmp_path).render("https://a.example/x")
    assert "browser door" in str(exc.value)


def test_the_browser_reports_the_user_agent_its_version_implies(tmp_path, monkeypatch):
    """The http tier wears the box's real browser UA, read from the version the binary reports —
    current by construction, and with no browser start spent just being asked.
    """
    monkeypatch.setattr(B.shutil, "which", lambda _n: "/usr/bin/chromium")
    monkeypatch.setattr(B.subprocess, "run", lambda *a, **_k: subprocess.CompletedProcess(a[0], 0, b"Chromium 120.0.6099.109", b""))
    box = B.Chromium(profiles=tmp_path / "p")
    assert box.user_agent() == "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"


def test_the_worn_user_agent_is_the_shape_a_real_browser_sends(tmp_path, monkeypatch):
    """`--version` prints the build number and the UA has not carried one since Chrome 101: the major
    and `.0.0.0`, the rest being a client hint. Copying the banner whole puts a four-part version in
    a UA header, which is the thing a wall reads as a script — the opposite of wearing the browser's
    own — and it stops the two tiers telling a site the same story.
    """
    monkeypatch.setattr(B.shutil, "which", lambda _n: "/usr/bin/chromium")
    monkeypatch.setattr(B.subprocess, "run", lambda *a, **_k: subprocess.CompletedProcess(a[0], 0, b"Chromium 142.0.7123.52", b""))
    worn = B.Chromium(profiles=tmp_path / "p").user_agent()
    assert "Chrome/142.0.0.0" in worn, worn
    assert "7123" not in worn, f"the build number reached the UA: {worn}"
    # the same template the floor uses, so the two tiers differ only in the version
    assert worn.replace("Chrome/142.0.0.0", "") == DEFAULT_USER_AGENT.replace("Chrome/142.0.0.0", ""), (worn, DEFAULT_USER_AGENT)


def test_a_box_with_no_browser_has_no_browser_user_agent(tmp_path, monkeypatch):
    """No browser to read: the http tier falls back to its own floor rather than guessing one."""
    monkeypatch.setattr(B.shutil, "which", lambda _n: "")
    box = B.Chromium(profiles=tmp_path / "p")
    assert box.user_agent() == ""


def test_a_browser_installed_after_the_first_ask_is_still_worn(tmp_path, monkeypatch):
    """An empty answer is the moment, not the box: it is asked again, so a browser that arrives
    after the first ask stops the http tier wearing the floor.
    """
    present = {"bin": ""}
    monkeypatch.setattr(B.shutil, "which", lambda _n: present["bin"])
    box = B.Chromium(profiles=tmp_path / "p")
    assert box.user_agent() == ""
    present["bin"] = "/usr/bin/chromium"
    monkeypatch.setattr(B.subprocess, "run", lambda *a, **_k: subprocess.CompletedProcess(a[0], 0, b"Chromium 120.0.6099.109", b""))
    assert box.user_agent() == "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"


def test_one_render_at_a_time_because_the_box_has_one_memory_ceiling(tmp_path, monkeypatch):
    started = threading.Event()
    release = threading.Event()

    def render(self, url, **_kw):
        started.set()
        release.wait(5)
        return HTML

    monkeypatch.setattr(B.Chromium, "_render", render)
    monkeypatch.setattr(B.shutil, "which", lambda _n: "/usr/bin/chromium")
    box = B.Chromium(proxy=PROXY, profiles=tmp_path / "p", timeout_s=0.3)
    threading.Thread(target=lambda: box.render("https://a/1"), daemon=True).start()
    assert started.wait(5)
    with pytest.raises(B.BrowserBusy) as exc:
        box.render("https://a/2")
    assert "already rendering" in str(exc.value)
    release.set()


def test_a_page_the_browser_could_not_be_driven_on_is_the_site_answering(tmp_path, monkeypatch):
    """A door that will not open is the site's answer, not the box's: the novel is parked, not
    retried — the same fact the http tier raises `Blocked` for."""
    from app.guest import cdp

    async def refuse(url, **_kw):
        raise cdp.CdpError("the browser on 1 has no page to drive")

    monkeypatch.setattr(B.shutil, "which", lambda _n: "/usr/bin/chromium")
    monkeypatch.setattr(B, "_free_port", lambda: 1)
    monkeypatch.setattr(subprocess, "Popen", lambda argv, **_kw: _FakeProc())
    monkeypatch.setattr(B.Chromium, "_listening", lambda self, port, deadline: True)
    monkeypatch.setattr(cdp, "render", refuse)
    with pytest.raises(Blocked) as exc:
        _rendering_box(tmp_path).render("https://a.example/x")
    assert "no page to drive" in str(exc.value)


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
        needs_browser = True

    guest = Guest(token="t", state_dir=tmp_path / "g", browser=FakeBrowser())
    with guest.fetcher(Adapter()) as f:
        assert (f.needs_browser, f.site) == (True, "js_site")
        assert f.fetch("https://a.example/x").via == "browser"
    with guest.fetcher(None) as f:
        assert f.needs_browser is False and f.site == ""
    assert guest.fetcher(site="a.example").site == "a.example", "the evidence pass has no adapter: the site names the profile"


# --- the render pass: the bytes and the DOM, side by side ---------------------


class Pages:
    """A fetcher over one page, with an optional browser, that records what it was asked for."""

    def __init__(self, body: bytes = HTML, *, browser=None, dom: bytes = b"") -> None:
        self.body = body
        self.dom = dom or body
        self.browser = browser
        self.loads: list[bool] = []

    def fetch(self, url, *, headers=None, browser=None):
        self.loads.append(bool(browser))
        return Fetched(url=url, status=200, body=self.dom if browser else self.body)

    def bytes_only(self):
        return self


def test_a_render_pass_keeps_the_bytes_and_puts_the_dom_beside_them(site):
    """A site that answers the same url twice has two copies of the page, and the evidence keeps both."""
    import base64

    from app.pacing import Pacer

    fetch = Pages(
        "<html><body><p>第一章</p></body></html>".encode(),
        browser=FakeBrowser(),
        dom="<html><body><p>第一章</p><p>广告</p></body></html>".encode(),
    )
    pace = Pacer()
    out = collect_evidence(fetch, site.url("/read/27965/2.html"), limit=1, pacer=pace, sleep=lambda _s: None, render=True)
    page = out["pages"][0]
    assert page["rendered"] and page["raw_b64"] != page["rendered_b64"], "one copy is not two"
    assert base64.b64decode(page["raw_b64"]) == "<html><body><p>第一章</p></body></html>".encode()
    assert "广告" in base64.b64decode(page["rendered_b64"]).decode()
    assert fetch.loads == [False, True], "the bytes first, then the render"
    assert int((pace.to_dict().get("127.0.0.1") or {}).get("requests") or 0) >= 2, "a render is an ask, and it is counted"


def test_rendering_is_not_the_default(site):
    fetch = Pages(browser=FakeBrowser())
    out = collect_evidence(fetch, site.url("/read/27965/2.html"), limit=1, sleep=lambda _s: None)
    assert not out["pages"][0].get("rendered_b64"), "a page nobody asked to render has one copy"
    assert fetch.loads == [False]


def test_a_box_that_cannot_render_is_not_asked_even_when_a_round_does(site):
    fetch = Pages()
    out = collect_evidence(fetch, site.url("/read/27965/2.html"), limit=1, sleep=lambda _s: None, render=True)
    assert out["pages"], "no browser is not a failed gather"
    assert not out["pages"][0].get("rendered_b64")
    assert fetch.loads == [False]


# --- and the check reads the copy the draft says it reads ---------------------


def test_the_replay_serves_the_tier_the_adapter_declared():
    import base64

    from app.scrape_contract import ReplayFetcher

    raw = b"<html><body><p>bytes</p></body></html>"
    dom = b"<html><body><p>dom</p></body></html>"
    pages = [{"url": "https://a.example/1", "raw_b64": base64.b64encode(raw).decode(), "rendered_b64": base64.b64encode(dom).decode()}]

    assert ReplayFetcher(pages).fetch("https://a.example/1").body == raw
    assert ReplayFetcher(pages, browser=True).fetch("https://a.example/1").body == dom

    only_bytes = [{"url": "https://a.example/1", "raw_b64": base64.b64encode(raw).decode()}]
    with pytest.raises(FetchError) as exc:
        ReplayFetcher(only_bytes, browser=True).fetch("https://a.example/1")
    assert "not rendered" in str(exc.value), "silently handing over the bytes would grade the wrong copy"


def test_the_coverage_guard_asks_the_pool_the_tier_serves():
    """A browser-tier draft is graded against the DOM, so a page with no rendered copy is one it cannot read."""
    import base64

    from app.scrape_contract import ReplayFetcher

    raw = base64.b64encode(b"<html><body><p>bytes</p></body></html>").decode()
    dom = base64.b64encode(b"<html><body><p>dom</p></body></html>").decode()
    both = [{"url": "https://a.example/1", "raw_b64": raw, "rendered_b64": dom}]
    unrendered = [{"url": "https://a.example/1", "raw_b64": raw}]
    assert ReplayFetcher(both, browser=True).has("https://a.example/1")
    assert not ReplayFetcher(unrendered, browser=True).has("https://a.example/1"), "the DOM is the only copy this tier reads"
    assert ReplayFetcher(unrendered).has("https://a.example/1")


# --- what the renderer does not carry ----------------------------------------


def test_the_renderer_loads_no_extension(tmp_path):
    """`--load-extension` stops a headed chromium from opening its browser door at all: measured on
    this image, and the door is the whole render tier. The box's list of hosts is armarium-proxy's
    now, which is where egress is decided — see test_blocklist.py."""
    from app.guest import browser as BR

    argv = " ".join(BR.Chromium(profiles=tmp_path / "p").argv(9333, site="a"))
    assert "load-extension" not in argv and "disable-extensions" not in argv


def test_the_browsers_own_words_are_what_get_reported(tmp_path):
    """A box with no desktop makes every browser complain about dbus and crashpad. Those lines are
    true and useless; the line that says why the render failed is the one after them."""
    from app.guest.browser import _tail

    noisy = tmp_path / "noisy.log"
    noisy.write_bytes(
        b"[1:1:ERROR:bus.cc:405] Failed to connect to the bus\n"
        b"[2:2:ERROR:crashpad/util/file_io_posix.cc:146] open /sys/.../cpufreq: No such file\n"
        b"[3:3:ERROR:zygote_linux.cc:662] write: Broken pipe (32)\n"
    )
    assert "Broken pipe" in _tail(noisy)
    assert "dbus" not in _tail(noisy) and "crashpad" not in _tail(noisy)
    assert _tail(tmp_path / "nothing.log") == "no output"
    bare = tmp_path / "bare.log"
    bare.write_bytes(b"[1:1:ERROR:bus.cc:405] nothing else was said\n")
    assert "bus.cc" in _tail(bare), "with nothing else, the noise is still the only answer there is"


def test_a_lowercase_user_agent_does_not_put_two_on_the_wire(site: MockSite):
    """httpx keeps every spelling of a header as its own line, so a request that carries a `user-agent`
    beside the resolved one would send the header twice. Any UA the caller named is dropped here — the
    box's own goes out, exactly once, and a duplicated `User-Agent` is its own fingerprint.
    """
    with HttpFetcher() as f:
        f.fetch(site.url("/read/27965/"), headers={"user-agent": "UA/1", "Referer": "https://a.example/"})
    assert site.requests[-1]["ua"] == DEFAULT_USER_AGENT, "the caller's UA is dropped for the box's own"
    assert site.requests[-1]["uas"] == [DEFAULT_USER_AGENT], site.requests[-1]["uas"]


# --- a top-up asks the book's own site, not wherever a URL pointed ------------


def test_a_top_up_stays_on_the_book_s_own_host():
    """The pages a top-up fetches are named by a draft, and a draft guesses. A typo that points at
    another host is not an answer to be fetched: the guest is the one box that can reach the internet.
    """
    asked: list[str] = []

    class Fetcher:
        browser = None

        def fetch(self, url, *, headers=None, browser=None):
            asked.append(url)
            if "a.example" not in url:
                raise AssertionError(f"asked {url}")
            body = "<html><body><p>第二章 青云宗后山</p></body></html>".encode()
            return Fetched(url=url, status=200, body=body, headers={"content-type": "text/html"})

    out = collect_evidence(
        Fetcher(),
        "https://a.example/read/27965/2.html",
        sleep=lambda _s: None,
        extra=["https://a.example/read/27965/2_2.html", "https://elsewhere.example/2_2.html"],
    )
    assert asked == ["https://a.example/read/27965/2_2.html"], asked
    assert [p["url"] for p in out["pages"]] == ["https://a.example/read/27965/2_2.html"]
    refused = [f for f in out["failures"] if "elsewhere.example" in str(f["url"])]
    assert refused and "own host" in refused[0]["error"], out["failures"]
    assert refused[0]["outside"] is True, "and it is labelled, not swallowed"
