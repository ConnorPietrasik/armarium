"""Chrome DevTools Protocol: the browser's own door, over a loopback websocket.

Only what the render tier needs — point a tab at a URL, let the page's own JavaScript finish, run one
script in it, take the answer — because everything past that is a way of keeping a browser alive that
nobody is watching. Starting the browser, and the screen it draws on, is `app.guest.browser`'s
business: by the time this is called the browser is already listening.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import urllib.request

CDP_TIMEOUT_S = 600.0


class CdpError(RuntimeError):
    """The browser would not answer, or answered with something this could not use."""


def tabs(port: int, *, timeout_s: float = 60.0) -> list[dict]:
    """The browser's own list of tabs, over its HTTP endpoint."""
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=timeout_s) as r:
        value = json.loads(r.read().decode("utf-8", "replace"))
    return value if isinstance(value, list) else []


class Connection:
    """One websocket to one browser: commands answered by id, everything else is an event."""

    def __init__(self, ws) -> None:
        self.ws = ws
        self.events: asyncio.Queue[dict] = asyncio.Queue()
        self._pending: dict[int, asyncio.Future] = {}
        self._nid = 0
        self._pump = asyncio.create_task(self._read())

    async def _read(self) -> None:
        try:
            async for raw in self.ws:
                msg = json.loads(raw)
                fut = self._pending.pop(msg.get("id"), None) if "id" in msg else None
                if fut is not None and not fut.done():
                    fut.set_result(msg)
                else:
                    await self.events.put(msg)
        except Exception as e:  # a dead socket must not leave a caller waiting on a future
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(CdpError(f"the browser's door closed: {e}"))
            self._pending.clear()

    async def call(self, method: str, *, timeout_s: float = CDP_TIMEOUT_S, **params) -> dict:
        self._nid += 1
        mine = self._nid
        fut = asyncio.get_running_loop().create_future()
        self._pending[mine] = fut
        await self.ws.send(json.dumps({"id": mine, "method": method, "params": params}))
        try:
            msg = await asyncio.wait_for(fut, timeout_s)
        except TimeoutError as e:
            raise CdpError(f"{method} did not answer in {timeout_s:.0f}s") from e
        finally:
            self._pending.pop(mine, None)
        if "error" in msg:
            raise CdpError(f"{method}: {msg['error']}")
        return msg.get("result") or {}

    async def evaluate(self, expression: str, *, timeout_s: float = CDP_TIMEOUT_S) -> object:
        result = await self.call("Runtime.evaluate", expression=expression, returnByValue=True, awaitPromise=True, timeout_s=timeout_s)
        if result.get("exceptionDetails"):
            raise CdpError(f"the page refused the script: {result['exceptionDetails']}")
        return (result.get("result") or {}).get("value")

    async def settled(self, *, idle_ms: int = 700, max_s: float = 30.0, origin: str = "") -> None:
        """Wait until the page a reader would see has stopped moving.

        The commit comes first: until the browser has left the document we replaced, every reading
        of the page — `complete` included — is the *old* document's. Then the network goes quiet:
        counted, not timed, because a page still fetching the pieces of a chapter is a page still
        arranging itself, and a fixed sleep is either too short for that or a dead wait on a page
        that finished in 200ms.
        """
        await self.call("Network.enable")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max_s
        idle = idle_ms / 1000.0
        if origin:
            while loop.time() < deadline:
                href = await self.evaluate("location.href")
                if not href or str(href) != origin:
                    break
                await asyncio.sleep(0.05)
        inflight: set[str] = set()
        last_change = loop.time()
        while loop.time() < deadline:
            while True:
                try:
                    msg = self.events.get_nowait()
                except asyncio.QueueEmpty:
                    break
                kind = str(msg.get("method") or "")
                req = str((msg.get("params") or {}).get("requestId") or "")
                if not req:
                    continue
                if kind == "Network.requestWillBeSent":
                    inflight.add(req)
                elif kind in ("Network.loadingFinished", "Network.loadingFailed"):
                    inflight.discard(req)
                else:
                    continue
                last_change = loop.time()
            state = await self.evaluate("document.readyState")
            if state == "complete" and not inflight and loop.time() - last_change >= idle:
                return
            await asyncio.sleep(0.05)

    async def close(self) -> None:
        self._pump.cancel()
        with contextlib.suppress(Exception):
            await self.ws.close()


async def render(
    url: str, *, port: int, script: str, idle_ms: int = 700, settle_max_s: float = 30.0, timeout_s: float = CDP_TIMEOUT_S
) -> str:
    """One page through a browser already listening on `port`.

    Navigate, let the page's own JavaScript finish, run `script` in the page, hand back what it
    returned. The wait is the point: a site that reorders its page after load answers a dump taken at
    `load` with the page it serves before it has finished arranging itself, which is a different page
    from the one a reader gets — and from the bytes, which is worse.
    """
    import websockets

    try:
        tab = next((t for t in await asyncio.to_thread(tabs, port) if t.get("type") == "page" and t.get("webSocketDebuggerUrl")), None)
        if tab is None:
            raise CdpError(f"the browser on {port} has no page to drive")
        async with websockets.connect(str(tab["webSocketDebuggerUrl"]), max_size=256 * 1024 * 1024, open_timeout=120.0) as ws:
            conn = Connection(ws)
            try:
                await conn.call("Page.enable", timeout_s=timeout_s)
                origin = str(await conn.evaluate("location.href", timeout_s=timeout_s) or "")
                nav = await conn.call("Page.navigate", url=url, timeout_s=timeout_s)
                if str(nav.get("errorText") or ""):
                    raise CdpError(f"{url} did not load: {nav['errorText']}")
                await conn.settled(idle_ms=idle_ms, max_s=settle_max_s, origin=origin)
                where = str(await conn.evaluate("location.href", timeout_s=timeout_s) or "")
                if where.startswith("chrome-error"):
                    # A load that failed leaves the tab on the browser's own error page; handing
                    # that back as the page would grade an adapter against the browser, not the site.
                    raise CdpError(f"{url} did not load: the browser landed on {where}")
                if origin and where == origin:
                    raise CdpError(f"{url} never loaded: the browser is still on the page it started from")
                value = await conn.evaluate(script, timeout_s=timeout_s)
                if value is None:
                    raise CdpError(f"the script returned nothing for {url}")
                return str(value)
            finally:
                await conn.close()
    except CdpError:
        raise
    except Exception as e:
        raise CdpError(f"the browser on {port} would not drive {url}: {type(e).__name__}: {e}") from e
