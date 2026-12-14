"""The browser tier: the guest's headless chromium, for sites that will not answer plain HTTP."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

from adapters.base import Blocked, FetchError

BROWSER = "chromium"

# `--dump-dom` prints the DOM once the page's own JS has run, and `--virtual-time-budget` is how
# long it waits for that JS. There is no HTTP status in this mode: a 403 wall renders its body and
# exits 0, so a wall looks like a page whose content parsed into nothing, and an adapter's own
# "nothing parsed" rule is what has to catch it. Egress is the firewall's business, not chrome's:
# this box reaches nothing but the proxy, whose own address space the firewall has already taken
# away from it: the guest can reach the web, and not your network.
FLAGS = (
    "--headless=new",
    "--disable-gpu",
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-background-networking",
    "--disable-component-update",
    "--no-first-run",
    "--no-default-browser-check",
)

_SLUG = re.compile(r"[^a-z0-9_-]+")


class NoBrowser(RuntimeError):
    """This box cannot render: the binary is missing, named so an operator knows what to install."""


class BrowserBusy(RuntimeError):
    """Renders are one at a time and the box was already rendering; the queue is the wait, not the render."""


def _site_dir(profiles: Path, site: str) -> Path:
    name = _SLUG.sub("-", (site or "").strip().lower()).strip("-") or "default"
    return profiles / name


def _last(lines: list[str]) -> str:
    return lines[-1][:200] if lines else ""


class Chromium:
    """One render at a time, one profile per site, every request through the proxy this box has.

    Serialized because the render shares `armarium-agent.service`'s memory ceiling with the `pi`
    runs: two chromiums and two agents is the OOM killer's idea of a chapter that costs twice.
    """

    def __init__(
        self,
        bin: str = BROWSER,
        proxy: str = "",
        profiles: Path | str = Path("/var/lib/armarium/browsers"),
        budget_ms: int = 8_000,
        timeout_s: float = 300.0,
    ) -> None:
        self.bin = bin
        self.proxy = proxy
        self.profiles = Path(profiles)
        self.budget_ms = int(budget_ms)
        self.timeout_s = float(timeout_s)
        self._one_at_a_time = threading.Lock()

    @property
    def installed(self) -> bool:
        return bool(shutil.which(self.bin))

    def argv(self, url: str, *, site: str = "", user_agent: str = "") -> list[str]:
        out = [
            self.bin,
            *FLAGS,
            f"--user-data-dir={_site_dir(self.profiles, site)}",
            f"--virtual-time-budget={self.budget_ms}",
            "--dump-dom",
        ]
        if self.proxy:
            out.append(f"--proxy-server={self.proxy}")
        if user_agent:
            out.append(f"--user-agent={user_agent}")
        return [*out, url]

    def render(self, url: str, *, site: str = "", user_agent: str = "") -> bytes:
        if not self.installed:
            raise NoBrowser(f"{self.bin} is not installed here: this box cannot render, so no needs_browser page can be fetched")
        if not self.proxy:
            # Nothing in this box may reach a site directly, so a render without the proxy is not a
            # slow fetch: it is a page that would sit in the firewall's drop counter for the timeout.
            raise FetchError(url, None, f"{self.bin} has no proxy to render through: set ARMARIUM_GUEST_PROXY")
        # One budget for the whole call: the wait for the lock and the render itself share it, so a
        # contended render cannot outlast the bound the caller was given.
        deadline = time.monotonic() + self.timeout_s
        if not self._one_at_a_time.acquire(timeout=self.timeout_s):
            raise BrowserBusy(f"this box was already rendering for {self.timeout_s:.0f}s")
        try:
            profile = _site_dir(self.profiles, site)
            try:
                profile.mkdir(parents=True, exist_ok=True)
            except OSError as e:
                # A profile the box cannot make is not a browser the box has not: say which.
                raise FetchError(url, None, f"cannot create the render profile at {profile}: {e}") from e
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise FetchError(url, None, f"{self.bin} waited {self.timeout_s:.0f}s for the box and never started on {url}")
            proc = subprocess.run(
                self.argv(url, site=site, user_agent=user_agent),
                capture_output=True,
                timeout=remaining,
                check=False,
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.profiles), "LANG": "C.UTF-8"},
            )
        except subprocess.TimeoutExpired as e:
            # A page that will not finish is the site's, not the box's: the box rendered fine.
            raise FetchError(url, None, f"{self.bin} did not finish {url} in {self.timeout_s:.0f}s") from e
        except OSError as e:
            raise NoBrowser(f"{self.bin} could not be started: {type(e).__name__}: {e}") from e
        finally:
            self._one_at_a_time.release()
        if proc.returncode != 0:
            err = (proc.stderr or b"").decode("utf-8", "replace").strip().splitlines()
            raise NoBrowser(f"{self.bin} exited {proc.returncode} on {url}: {(err[-1] if err else 'no output')[:200]}")
        body = proc.stdout or b""
        if not body.strip():
            # A load failure exits 0 with an empty DOM and says why on stderr, so the reason is here
            # and nowhere else: "net::ERR_NAME_NOT_RESOLVED", not "the page was empty".
            err = (proc.stderr or b"").decode("utf-8", "replace").strip().splitlines()
            # Blocked, as the http tier raises for a transport error, so a site that never answers is
            # parked by the app instead of retried: the box has no way to see a 403 here.
            raise Blocked(url, None, f"{self.bin} returned no DOM for {url}" + (f": {_last(err)}" if err else ""))
        return body
