"""Plain-HTTP Fetcher (the "plain python http" tier of the adapter contract)."""

from __future__ import annotations

import copy
import time
from dataclasses import dataclass, field
from typing import Protocol

import httpx

from adapters.base import Blocked, Fetched, FetchError, host_of

DEFAULT_TIMEOUT = 25.0


class BrowserDriver(Protocol):
    """Renders a page and returns the DOM. Implementations live in the guest (`app/guest/browser.py`)."""

    def render(self, url: str, *, site: str = "", user_agent: str = "") -> bytes: ...


@dataclass
class HttpFetcher:
    timeout: float = DEFAULT_TIMEOUT
    proxy: str | None = None
    browser: BrowserDriver | None = None
    #: what the adapter in hand says about this site, so a drafter's adapter need not repeat it
    needs_browser: bool = False
    site: str = ""
    user_agent: str = ""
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
        if not host_of(url):
            raise FetchError(url, None, "no host in url")

    def fetch(self, url: str, *, headers: dict[str, str] | None = None, browser: bool | None = None) -> Fetched:
        self._check(url)
        if browser if browser is not None else self.needs_browser:
            return self._fetch_browser(url, headers)
        t0 = time.monotonic()
        try:
            r = self._client.get(url, headers=headers)
        except httpx.HTTPError as e:
            raise Blocked(url, None, f"{type(e).__name__}: {e}") from e
        self.recorded.append({"url": url, "status": r.status_code, "ms": int((time.monotonic() - t0) * 1000)})
        if r.status_code in (401, 403, 429):
            raise Blocked(url, r.status_code, r.text[:160])
        return Fetched(url=url, status=r.status_code, body=r.content, headers=dict(r.headers), via="http")

    def bytes_only(self) -> HttpFetcher:
        """This fetcher, never rendering: a bulk file is bytes, not a DOM. Shares the client, so it
        is not closed separately."""
        clone = copy.copy(self)
        clone.needs_browser = False
        return clone

    def _fetch_browser(self, url: str, headers: dict[str, str] | None) -> Fetched:
        if self.browser is None:
            raise FetchError(url, None, "this page needs a browser and this box has no browser driver")
        # A renderer carries a user agent and nothing else, so the one header an adapter can mean
        # here is the one it gets; the rest chrome sets for itself.
        named = {str(k).lower(): v for k, v in (headers or {}).items()}
        ua = str(named.get("user-agent") or self.user_agent)
        return Fetched(url=url, status=0, body=self.browser.render(url, site=self.site, user_agent=ua), via="browser")
