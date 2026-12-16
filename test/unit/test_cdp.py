"""The browser's door: what the render tier asks of a page, and what it does with the answer.

Against a browser that is not there. Everything here is the protocol — navigate, wait for the page
to stop asking the network for things, evaluate, take the answer — and a fake tab is enough to prove
it, which matters because the alternative is a test that needs chromium and a screen.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time

import pytest
import websockets

from app.guest import cdp

DOM = "<!doctype html><html><body><p>the chapter, in order</p></body></html>"


class FakeTab:
    """A page that loads slowly on purpose: two requests in flight, then the DOM."""

    def __init__(self, *, slow: bool = True) -> None:
        self.slow = slow
        self.navigated: list[str] = []
        self.evaluated: list[str] = []
        self.location = "about:blank"
        self.started = time.monotonic()
        self.enabled: list[str] = []

    async def handle(self, ws) -> None:
        load = asyncio.create_task(self._load(ws))
        try:
            async for raw in ws:
                msg = json.loads(raw)
                method, mid = msg.get("method"), msg.get("id")
                if method is None:
                    continue
                self.enabled.append(method)
                if method == "Page.navigate":
                    self.navigated.append(msg["params"]["url"])
                    self.location = msg["params"]["url"]
                    await self._reply(ws, mid, {})
                elif method == "Runtime.evaluate":
                    expr = msg["params"]["expression"]
                    self.evaluated.append(expr)
                    if "readyState" in expr:
                        value = "complete"
                    elif "location.href" in expr:
                        value = self.location
                    else:
                        value = DOM
                    await self._reply(ws, mid, {"result": {"value": value}})
                else:
                    await self._reply(ws, mid, {})
        finally:
            with contextlib.suppress(Exception):
                await load

    async def _load(self, ws) -> None:
        if self.slow:
            await ws.send(json.dumps({"method": "Network.requestWillBeSent", "params": {"requestId": "1"}}))
            await asyncio.sleep(0.4)
            await ws.send(json.dumps({"method": "Network.loadingFinished", "params": {"requestId": "1"}}))

    async def _reply(self, ws, mid, result) -> None:
        await ws.send(json.dumps({"id": mid, "result": result}))


@pytest.fixture
async def tab():
    t = FakeTab()
    async with websockets.serve(t.handle, "127.0.0.1", 0, max_size=256 * 1024 * 1024) as server:
        t.url = next(iter(server.sockets)).getsockname()
        yield t


def _point_at(tab) -> None:
    def tabs(port, **_kw):
        return [{"type": "page", "webSocketDebuggerUrl": f"ws://{tab.url[0]}:{tab.url[1]}"}]

    return tabs


def _point_at_server(server):
    port = next(iter(server.sockets)).getsockname()[1]
    return lambda _port, **_kw: [{"type": "page", "webSocketDebuggerUrl": f"ws://127.0.0.1:{port}"}]


async def test_a_render_waits_for_the_page_to_stop_moving_before_it_reads(tab, monkeypatch):
    monkeypatch.setattr(cdp, "tabs", _point_at(tab))
    out = await cdp.render("https://a.example/read/1.html", port=1, script="DOM")
    assert out == DOM
    assert tab.navigated == ["https://a.example/read/1.html"]
    assert "Page.enable" in tab.enabled and "Network.enable" in tab.enabled
    waited = time.monotonic() - tab.started
    assert waited >= 0.35, f"the page was read while it was still fetching: {waited:.2f}s"


async def test_a_page_that_is_already_settled_is_not_made_to_wait(tab, monkeypatch):
    tab.slow = False
    monkeypatch.setattr(cdp, "tabs", _point_at(tab))
    started = time.monotonic()
    out = await cdp.render("https://a.example/read/2.html", port=1, script="DOM", idle_ms=150, settle_max_s=5.0)
    assert out == DOM
    assert time.monotonic() - started < 3.0, "a settled page should not eat the settle budget"


async def test_a_browser_with_no_tab_says_so_rather_than_hanging(monkeypatch):
    monkeypatch.setattr(cdp, "tabs", lambda port, **_kw: [{"type": "service_worker", "url": "x"}])
    with pytest.raises(cdp.CdpError) as exc:
        await cdp.render("https://a.example/x", port=1, script="DOM")
    assert "no page to drive" in str(exc.value)


async def test_a_page_that_refuses_the_script_says_what_it_said(monkeypatch):
    class Rude(FakeTab):
        async def handle(self, ws):
            async for raw in ws:
                msg = json.loads(raw)
                expr = (msg.get("params") or {}).get("expression") or ""
                if msg.get("method") == "Runtime.evaluate" and "readyState" not in expr:
                    await ws.send(
                        json.dumps({"id": msg["id"], "result": {"exceptionDetails": {"text": "checkVisibility is not a function"}}})
                    )
                elif msg.get("id") is not None:
                    expr = (msg.get("params") or {}).get("expression") or ""
                    value = "complete" if "readyState" in expr else None
                    await self._reply(ws, msg["id"], {"result": {"value": value}})
                else:
                    await self._reply(ws, msg["id"], {})

    t = Rude()
    async with websockets.serve(t.handle, "127.0.0.1", 0) as server:
        monkeypatch.setattr(
            cdp,
            "tabs",
            lambda port, **_kw: [{"type": "page", "webSocketDebuggerUrl": f"ws://127.0.0.1:{next(iter(server.sockets)).getsockname()[1]}"}],
        )
        with pytest.raises(cdp.CdpError) as exc:
            await cdp.render("https://a.example/x", port=1, script="DOM", idle_ms=50)
    assert "checkVisibility is not a function" in str(exc.value)


async def test_a_navigation_that_reports_an_error_says_what_it_said(monkeypatch):
    class Refused(FakeTab):
        async def handle(self, ws):
            async for raw in ws:
                msg = json.loads(raw)
                if msg.get("method") is None:
                    continue
                if msg["method"] == "Page.navigate":
                    await self._reply(ws, msg["id"], {"errorText": "net::ERR_NAME_NOT_RESOLVED"})
                elif msg["method"] == "Runtime.evaluate":
                    expr = msg["params"]["expression"]
                    value = "complete" if "readyState" in expr else self.location
                    await self._reply(ws, msg["id"], {"result": {"value": value}})
                else:
                    await self._reply(ws, msg["id"], {})

    t = Refused()
    async with websockets.serve(t.handle, "127.0.0.1", 0) as server:
        monkeypatch.setattr(cdp, "tabs", _point_at_server(server))
        with pytest.raises(cdp.CdpError) as exc:
            await cdp.render("https://a.example/x", port=1, script="DOM")
    assert "net::ERR_NAME_NOT_RESOLVED" in str(exc.value)


async def test_a_load_that_landed_on_the_browsers_error_page_is_not_a_page(monkeypatch):
    class Landed(FakeTab):
        async def handle(self, ws):
            async for raw in ws:
                msg = json.loads(raw)
                if msg.get("method") is None:
                    continue
                if msg["method"] == "Page.navigate":
                    self.location = "chrome-error://chromeweberror/"
                    await self._reply(ws, msg["id"], {})
                elif msg["method"] == "Runtime.evaluate":
                    expr = msg["params"]["expression"]
                    value = "complete" if "readyState" in expr else self.location
                    await self._reply(ws, msg["id"], {"result": {"value": value}})
                else:
                    await self._reply(ws, msg["id"], {})

    t = Landed()
    async with websockets.serve(t.handle, "127.0.0.1", 0) as server:
        monkeypatch.setattr(cdp, "tabs", _point_at_server(server))
        with pytest.raises(cdp.CdpError) as exc:
            await cdp.render("https://a.example/x", port=1, script="DOM", idle_ms=50)
    assert "did not load" in str(exc.value) and "chrome-error" in str(exc.value)


async def test_a_page_that_never_committed_is_not_read_off_the_old_document(monkeypatch):
    """Until the browser commits, every reading of the page is the replaced document's — and the
    replaced document is always `complete`, which is how a failed load used to read as a page."""

    class Stuck(FakeTab):
        async def handle(self, ws):
            async for raw in ws:
                msg = json.loads(raw)
                if msg.get("method") is None:
                    continue
                if msg["method"] == "Runtime.evaluate":
                    expr = msg["params"]["expression"]
                    value = "complete" if "readyState" in expr else self.location  # never leaves about:blank
                    await self._reply(ws, msg["id"], {"result": {"value": value}})
                else:
                    await self._reply(ws, msg["id"], {})

    t = Stuck()
    async with websockets.serve(t.handle, "127.0.0.1", 0) as server:
        monkeypatch.setattr(cdp, "tabs", _point_at_server(server))
        with pytest.raises(cdp.CdpError) as exc:
            await cdp.render("https://a.example/x", port=1, script="DOM", settle_max_s=0.3, idle_ms=50)
    assert "never loaded" in str(exc.value)


async def test_a_door_that_closes_does_not_leave_the_caller_waiting(monkeypatch):
    async def vanish(ws):
        await ws.close()

    async with websockets.serve(vanish, "127.0.0.1", 0) as server:
        port_url = f"ws://127.0.0.1:{next(iter(server.sockets)).getsockname()[1]}"
        monkeypatch.setattr(cdp, "tabs", lambda port, **_kw: [{"type": "page", "webSocketDebuggerUrl": port_url}])
        with pytest.raises((cdp.CdpError, websockets.exceptions.ConnectionClosed)):
            await asyncio.wait_for(cdp.render("https://a.example/x", port=1, script="DOM", timeout_s=5.0), 10)
