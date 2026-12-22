"""The box's own egress list: what armarium-proxy refuses, and what it must never refuse."""

from __future__ import annotations

import importlib.util
import json
import socket
import threading
from functools import partial
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
PROXY = REPO / "deploy/guest/guest/armarium-proxy.py"
LIST = REPO / "deploy/guest/guest/blocklist.json"


def load_proxy():
    spec = importlib.util.spec_from_file_location("armarium_proxy", PROXY)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def proxy():
    return load_proxy()


def test_the_shipped_list_is_readable_and_has_hosts_in_it():
    data = json.loads(LIST.read_text(encoding="utf-8"))
    assert isinstance(data["hosts"], list) and data["hosts"]
    assert all(isinstance(h, str) and h == h.lower() for h in data["hosts"])


def test_nothing_a_reader_needs_is_on_the_list():
    """A refused host is a page that never loads. These are the shapes a novel site arrives in: the
    book itself, a download host, a CDN carrying its scripts, and the two hosts this box needs."""
    hosts = set(json.loads(LIST.read_text(encoding="utf-8"))["hosts"])
    for wrong in ("bookhost.example", "downhost.example", "baidu.com", "google.com", "pietrasik.top", "tp2.pietrasik.top", "localhost"):
        assert wrong not in hosts, f"{wrong} is a host this box has to reach"
    for host in hosts:
        assert "." in host, f"{host} is not a host"


def test_a_host_and_its_subdomains_are_refused_and_a_lookalike_is_not(proxy):
    names = ("doubleclick.net",)
    assert proxy.blocked("doubleclick.net", names)
    assert proxy.blocked("stats.doubleclick.net", names)
    assert proxy.blocked("DOUBLECLICK.NET", names)
    assert not proxy.blocked("notdoubleclick.net", names), "a suffix match must not eat a lookalike"
    assert not proxy.blocked("", names)


def test_an_unreadable_list_refuses_nothing(proxy, tmp_path):
    """A proxy that will not start because a list is malformed takes the box offline to protect it
    from adverts. The journal is the record of refusals, not a reason to stop carrying traffic."""
    missing = tmp_path / "nope.json"
    assert proxy.load_blocklist(str(missing)) == ()
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert proxy.load_blocklist(str(bad)) == ()
    wrong = tmp_path / "wrong.json"
    wrong.write_text(json.dumps({"hosts": "doubleclick.net"}), encoding="utf-8")
    assert proxy.load_blocklist(str(wrong)) == ()
    good = tmp_path / "good.json"
    good.write_text(json.dumps({"hosts": [" DoubleClick.NET ", "umeng.com"]}), encoding="utf-8")
    assert proxy.load_blocklist(str(good)) == ("doubleclick.net", "umeng.com")


def _serve(proxy, blocklist):
    """The proxy on a loopback port with *blocklist* loaded, and the bytes it sent back."""
    proxy.Proxy.blocklist = blocklist
    srv = proxy.Server(("127.0.0.1", 0), proxy.Proxy)
    threading.Thread(target=partial(srv.serve_forever, poll_interval=0.01), daemon=True).start()
    return srv


def test_a_refused_host_never_reaches_the_internet(proxy):
    srv = _serve(proxy, ("doubleclick.net",))
    host, port = srv.server_address
    try:
        with socket.create_connection((host, port), timeout=5) as s:
            s.sendall(b"CONNECT doubleclick.net:443 HTTP/1.1\r\nHost: doubleclick.net:443\r\n\r\n")
            got = s.recv(4096).decode("latin-1")
        assert got.startswith("HTTP/1.1 403"), got
        assert "doubleclick.net" in got
    finally:
        srv.shutdown()
        srv.server_close()


def test_a_host_off_the_list_is_still_carried(proxy):
    """The list is a list, not a default-deny: an unlisted CONNECT is proxied exactly as before."""
    srv = _serve(proxy, ("doubleclick.net",))
    host, port = srv.server_address
    try:
        with socket.create_connection((host, port), timeout=5) as s:
            s.sendall(b"CONNECT 127.0.0.1:%d HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n" % port)
            got = s.recv(4096).decode("latin-1")
        assert got.startswith("HTTP/1.1 200"), got
    finally:
        srv.shutdown()
        srv.server_close()


def test_the_agent_still_says_what_it_can_render(tmp_path, monkeypatch):
    from app.guest import browser as B
    from app.guest.agent import Guest

    guest = Guest(token="t", state_dir=tmp_path / "g", browser=B.Chromium(bin="no-such-chromium", profiles=tmp_path / "p"))
    health = guest.healthz()["agents"]
    assert health["browser"] == "not installed"
    assert health["screen"] in ("yes", "no Xvfb")
    assert health["blocklist"].endswith("blocklist.json")


# --- growing the list from what the box has met --------------------------------


def load_tool():
    path = REPO / "deploy/guest/blocklist.py"
    spec = importlib.util.spec_from_file_location("armarium_blocklist", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def journal(lines: list[tuple[int, str]]) -> str:
    """A proxy journal: one request per (seconds in, request line).

    Shaped the way journald actually writes it on the box, where the unit is named by what runs it
    (`python[9]`) and the proxy's own prefix is inside the message.
    """
    from datetime import UTC, datetime, timedelta

    base = datetime(2026, 12, 16, tzinfo=UTC)
    return "\n".join(f"{(base + timedelta(seconds=at)).isoformat()} armarium-guest python[9]: armarium-proxy: {line}" for at, line in lines)


def test_a_tracker_on_every_page_is_proposed_and_nothing_else_is():
    """The shape that tells an ad network from a book: the same host on every page, and every page
    its own host plus its own CDN."""
    tool = load_tool()
    sites = ["a.example", "b.example", "c.example"]
    lines: list[tuple[int, str]] = []
    for i, site in enumerate(sites):
        at = i * 100
        lines.append((at, f'"CONNECT {site}:443 HTTP/1.1" 200 -'))
        lines.append((at + 1, '"CONNECT hmm.baidu.com:443 HTTP/1.1" 200 -'))
        lines.append((at + 2, f'"CONNECT cdn.{site}:443 HTTP/1.1" 200 -'))
    rows = tool.census(tool.read_journal(journal(lines)))
    found = tool.proposals(rows, listed=set())
    assert [r["host"] for r in found] == ["hmm.baidu.com"], found
    assert found[0]["sites"] == 3 and found[0]["pages"] == 3


def test_a_host_that_was_ever_a_page_is_never_a_candidate():
    """The rule that keeps this tool from proposing to break the library it reads: a host that was
    ever the first thing asked for is the page, however many pages it turned up on."""
    tool = load_tool()
    lines: list[tuple[int, str]] = []
    for i, site in enumerate(["a.example", "b.example", "c.example"]):
        at = i * 100
        first = "shared.example" if i == 2 else site  # one burst starts on the shared host
        lines.append((at, f'"CONNECT {first}:443 HTTP/1.1" 200 -'))
        for other in (site, "shared.example", "x1.example", "x2.example"):
            if other != first:
                lines.append((at + 1, f'"CONNECT {other}:443 HTTP/1.1" 200 -'))
    rows = tool.census(tool.read_journal(journal(lines)))
    assert rows["shared.example"]["primaries"] == 1
    assert len(rows["shared.example"]["beside"]) >= 2, "it looks exactly like an ad network, by count"
    found = [r["host"] for r in tool.proposals(rows, listed=set())]
    assert "shared.example" not in found, found
    assert sorted(found) == ["x1.example", "x2.example"], found


def test_a_host_under_the_pages_own_name_belongs_to_the_page():
    """cdn.example.com arrived with example.com. It is not an ad network, and refusing it would take
    the page's own images with it."""
    tool = load_tool()
    lines = []
    for i, site in enumerate(["a.example", "b.example", "c.example"]):
        at = i * 100
        lines.append((at, f'"CONNECT {site}:443 HTTP/1.1" 200 -'))
        lines.append((at + 1, f'"CONNECT cdn.{site}:443 HTTP/1.1" 200 -'))
        lines.append((at + 2, '"CONNECT shared-cdn.example:443 HTTP/1.1" 200 -'))
    rows = tool.census(tool.read_journal(journal(lines)))
    assert rows["cdn.a.example"]["own"] == 1
    found = [r["host"] for r in tool.proposals(rows, listed=set())]
    assert found == ["shared-cdn.example"], "a shared CDN is infrastructure and is for a person to judge"
    assert "cdn.a.example" not in found


def test_a_host_already_refused_is_not_proposed_again():
    tool = load_tool()
    lines = []
    for i, site in enumerate(["a.example", "b.example", "c.example"]):
        at = i * 100
        lines.append((at, f'"CONNECT {site}:443 HTTP/1.1" 200 -'))
        lines.append((at + 1, '"CONNECT pic.cnzz.com:443 HTTP/1.1" 200 -'))
    rows = tool.census(tool.read_journal(journal(lines)))
    assert tool.proposals(rows, listed={"pic.cnzz.com"}) == []


def test_one_page_alone_proposes_nothing():
    """A host met once, on one site, is that site's business. The floor is what keeps a first
    evidence pass from turning into a list of the book's own neighbours."""
    tool = load_tool()
    rows = tool.census(
        tool.read_journal(journal([(0, '"CONNECT a.example:443 HTTP/1.1" 200 -'), (1, '"CONNECT x.example:443 HTTP/1.1" 200 -')]))
    )
    assert tool.proposals(rows, listed=set()) == []


def test_a_refusal_counts_once_and_is_not_a_carried_request():
    """send_error logs the 403's request line too; the request never left the box, so only the refusal counts."""
    tool = load_tool()
    lines: list[tuple[int, str]] = [
        (0, '"CONNECT a.example:443 HTTP/1.1" 200 -'),
        (1, "refused stats.example.com (on the box's list)"),
        (1, '"CONNECT stats.example.com:443 HTTP/1.1" 403 -'),
    ]
    rows = tool.census(tool.read_journal(journal(lines)))
    assert rows["stats.example.com"]["requests"] == 1 and rows["stats.example.com"]["refused"] == 1


def test_a_later_refusal_does_not_erase_the_requests_a_host_was_carried_for():
    """The list grows between proxy runs: a host carried for one site and refused for the next keeps
    both facts, because only the 403 line that pairs with the refusal is a duplicate."""
    tool = load_tool()
    lines: list[tuple[int, str]] = [
        (0, '"CONNECT a.example:443 HTTP/1.1" 200 -'),
        (50, '"CONNECT pic.cnzz.com:443 HTTP/1.1" 200 -'),
        (100, "refused pic.cnzz.com (on the box's list)"),
        (100, '"CONNECT pic.cnzz.com:443 HTTP/1.1" 403 -'),
    ]
    rows = tool.census(tool.read_journal(journal(lines)))
    assert rows["pic.cnzz.com"]["requests"] == 2 and rows["pic.cnzz.com"]["refused"] == 1


def test_a_journal_with_nothing_in_it_says_so(tmp_path, capsys):
    tool = load_tool()
    empty = tmp_path / "empty.log"
    empty.write_text("", encoding="utf-8")
    assert tool.main(["--journal", str(empty), "--list", str(LIST)]) == 0
    assert "nothing in that journal yet" in capsys.readouterr().out
