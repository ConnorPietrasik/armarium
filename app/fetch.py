"""Plain-HTTP Fetcher (the "plain python http" tier of the adapter contract)."""

from __future__ import annotations

import copy
import time
from dataclasses import dataclass, field
from typing import Protocol

import httpx

from adapters.base import Blocked, Fetched, FetchError, host_of

DEFAULT_TIMEOUT = 25.0

# The last thing this box says about itself, when there is no browser to ask what it is. The point is
# to be an ordinary reader: an HTTP client library's own default names
# that library, and a UA with no engine and no version in it says the same thing in a longer way, so
# both are what a wall in front of a novel site is keyed on. On a box with a browser this is never
# sent — the browser's own, current UA is (see `BrowserDriver.user_agent`) — and this constant is only
# the floor for a box that cannot answer.
DEFAULT_USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"


class BrowserDriver(Protocol):
    """Renders a page and returns the DOM. Implementations live in the guest (`app/guest/browser.py`)."""

    def render(self, url: str, *, site: str = "") -> bytes: ...

    def user_agent(self) -> str:
        """The user agent this browser sends on its own, so the http tier can wear the same one.

        A real browser's UA is current by construction — it is the version actually installed — and a
        pinned constant ages into a fingerprint. "" means there is no browser to ask; the caller then
        falls back to `DEFAULT_USER_AGENT`."
        """
        ...


@dataclass
class HttpFetcher:
    timeout: float = DEFAULT_TIMEOUT
    proxy: str | None = None
    browser: BrowserDriver | None = None
    #: what the adapter in hand says about this site, so a drafter's adapter need not repeat it
    needs_browser: bool = False
    site: str = ""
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
            return self._fetch_browser(url)
        t0 = time.monotonic()
        try:
            r = self._client.get(url, headers=self._headed(headers))
        except httpx.HTTPError as e:
            raise Blocked(url, None, f"{type(e).__name__}: {e}") from e
        self.recorded.append({"url": url, "status": r.status_code, "ms": int((time.monotonic() - t0) * 1000)})
        if r.status_code in (401, 403, 429):
            raise Blocked(url, r.status_code, r.text)
        return Fetched(url=url, status=r.status_code, body=r.content, headers=dict(r.headers), via="http")

    def bytes_only(self) -> HttpFetcher:
        """This fetcher, never rendering: a bulk file is bytes, not a DOM. Shares the client, so it
        is not closed separately."""
        clone = copy.copy(self)
        clone.needs_browser = False
        return clone

    def _ua(self) -> str:
        """The user agent this request goes out with: the browser's own, then the floor.

        Asking the browser is what keeps the http tier's UA as current as the box's real browser
        instead of a pinned constant that ages; a box with no browser to ask (or one that will not say)
        leaves the floor to catch it. Nothing declares a UA over the browser's: a request naming itself
        anything other than the real browser is a fingerprint.
        """
        if self.browser is not None:
            try:
                natural = str(self.browser.user_agent())
            except Exception:
                natural = ""
            if natural:
                return natural
        return DEFAULT_USER_AGENT

    def _headed(self, headers: dict[str, str] | None) -> dict[str, str]:
        """The caller's headers with the user agent reduced to one, spelled one way.

        httpx keeps every spelling of a header it is handed as its own line, so a request carrying a
        `user-agent` of any casing beside the resolved one goes out with two — its own fingerprint.
        Any UA the caller named is dropped here: the browser's own is the only one that goes out.
        """
        out = {k: v for k, v in (headers or {}).items() if str(k).lower() != "user-agent"}
        out["User-Agent"] = self._ua()
        return out

    def _fetch_browser(self, url: str) -> Fetched:
        if self.browser is None:
            raise FetchError(url, None, "this page needs a browser and this box has no browser driver")
        # No user agent is passed down: the browser announces the version it actually is, and there is
        # no declared UA to override it with.
        return Fetched(url=url, status=0, body=self.browser.render(url, site=self.site), via="browser")
