"""Plain-HTTP Fetcher (the "plain python http" tier of the adapter contract).

Runs in the scraper VM. The guest proxy is what actually confines egress; the
allowlist check here is defence in depth so a bug in the proxy config shows up as a
clean error rather than a successful fetch. `browser=True` is the second tier and is
only satisfied by an injected browser driver (the VM's per-site chromium profile).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Protocol
from urllib.parse import urlparse

import httpx

from adapters.base import Blocked, Fetched, FetchError

DEFAULT_TIMEOUT = 25.0
RETRY_STATUSES = (429, 500, 502, 503)


class BrowserDriver(Protocol):
    def render(
        self, url: str, *, profile: str, wait_for: str | None = None
    ) -> tuple[int, str, dict[str, str]]: ...


def host_of(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


@dataclass
class HttpFetcher:
    # An empty allowlist means two different things depending on who is asking, and the difference is
    # the whole gate. The proxy (`deploy/guest/guest/armarium-proxy.py`) treats an empty list as *deny
    # everything*, which is the only safe reading: the file it reads is seeded empty by the build and
    # lives on tmpfs, so "empty" is the state of a box that has been told nothing — a rebuild, a reboot,
    # a failed push. A Python layer that read the same bytes as "no restriction" therefore opened
    # exactly when the layer beneath it was closed. `enforce` is that reading, and the guest sets it;
    # `False` remains the default so the unit tests that fetch a loopback mock site need no allowlist.
    allowlist: tuple[str, ...] = ()
    enforce: bool = False  # True: an empty allowlist denies every host (the proxy's semantics)
    timeout: float = DEFAULT_TIMEOUT
    proxy: str | None = None
    browser: BrowserDriver | None = None
    max_redirects: int = 5
    recorded: list[dict] = field(default_factory=list)

    def __post_init__(self) -> None:
        client_kwargs: dict = {"timeout": self.timeout, "follow_redirects": self.max_redirects}
        if self.proxy:
            client_kwargs["proxy"] = self.proxy
        self._client = httpx.Client(**client_kwargs)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> HttpFetcher:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _check(self, url: str) -> None:
        host = host_of(url)
        if not host:
            raise FetchError(url, None, "no host in url")
        if not (self.enforce or self.allowlist):
            return  # unchecked: dev/tests against the mock site
        if not any(host == a or host.endswith("." + a.lstrip(".")) for a in self.allowlist):
            named = "not on the site allowlist" if self.allowlist else "refused: no site allowlist is applied"
            raise FetchError(url, None, f"host {host} {named}")

    def fetch(self, url: str, *, headers: dict[str, str] | None = None, browser: bool = False) -> Fetched:
        self._check(url)
        if browser:
            return self._fetch_browser(url, headers or {})
        t0 = time.monotonic()
        try:
            r = self._client.get(url, headers=headers)
        except httpx.HTTPError as e:
            # A timeout is a politeness signal (the site is slow for *us*), not a crash.
            raise Blocked(url, None, f"{type(e).__name__}: {e}") from e
        self.recorded.append({"url": url, "status": r.status_code, "ms": int((time.monotonic() - t0) * 1000)})
        if r.status_code in (401, 403, 429):
            raise Blocked(url, r.status_code, r.text[:160])
        return Fetched(url=url, status=r.status_code, body=r.content, headers=dict(r.headers), via="http")

    def _fetch_browser(self, url: str, headers: dict[str, str]) -> Fetched:
        if self.browser is None:
            raise FetchError(url, None, "browser tier needs a BrowserDriver (scraper VM only)")
        status, html, resp_headers = self.browser.render(url, profile=host_of(url))
        if status in (401, 403, 429):
            raise Blocked(url, status, html[:160])
        return Fetched(url=url, status=status, body=html.encode("utf-8"), headers=resp_headers, via="browser")
