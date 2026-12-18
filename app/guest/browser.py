"""The browser tier: a real browser on this box, for sites whose bytes are not the page.

Headed, on a virtual screen, with the automation tells turned off. That is not decoration: a page
that will not answer plain HTTP is usually a page checking whether it is being read by a machine, and
`--headless` announces exactly that in the user agent before a single byte of content is fetched.
The screen costs one process and a socket; the difference is whether the site answers at all.
"""

from __future__ import annotations

import atexit
import contextlib
import os
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from adapters.base import Blocked, FetchError
from app.guest import cdp

BROWSER = "chromium"
DISPLAY_BASE = 90
DISPLAY_LAST = 99

# What a real browser is asked for. No --headless (it says so in the user agent before a byte of
# content is fetched) and no --disable-gpu (both are tells, and neither is needed to render here). The
# blink flag is the one that matters most: without it, attaching over CDP sets navigator.webdriver,
# which is the first thing a bot check looks at.
#
# --no-sandbox is the one tell that stays, and it is not one a page can see. Chromium's own sandbox
# cannot start under `armarium-agent.service`: NoNewPrivileges=yes makes the setuid helper fail to
# move to new namespaces, and the unprivileged-namespace path cores instead — both measured on this
# image. The box's boundary is the VM, the uid and the egress ruleset, which is where it already is;
# relaxing the unit so a browser it spawns can escalate would be the wrong side of that trade.
FLAGS = (
    "--disable-blink-features=AutomationControlled",
    "--no-sandbox",
    "--use-gl=angle",
    "--use-angle=swiftshader",
    "--enable-unsafe-swiftshader",
    "--disable-dev-shm-usage",
    "--disable-background-networking",
    "--disable-component-update",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-session-crashed-bubble",
    "--window-size=1280,1024",
)

# What a reader sees, and nothing else. A site under attack serves the chapter and a hundred
# decoys and hides the decoys with CSS: the bytes are a permutation, the *rendered* page is the book.
# Removing every element the browser would not paint leaves the page a reader is looking at, with its
# structure intact — so an adapter's own selectors still work, and the text they pull is in order.
# The head is metadata, not furniture: title and og:novel:* stay, or a browser-tier adapter can
# never read the book's name.
VISIBLE_DOM = r"""
(() => {
  const KEEP = new Set(["HTML", "HEAD", "BODY"]);
  const hidden = [];
  for (const el of document.querySelectorAll("*")) {
    if (KEEP.has(el.tagName) || el.closest("head")) continue;
    let visible = false;
    try { visible = el.checkVisibility({checkOpacity: true, opacityProperty: true, checkVisibilityCSS: true, visibilityProperty: true}); } catch (e) { visible = true; }
    if (!visible) hidden.push(el);
  }
  for (const el of hidden) el.remove();
  return "<!doctype html>\n" + document.documentElement.outerHTML;
})()
"""

_SLUG = re.compile(r"[^a-z0-9_-]+")


class NoBrowser(RuntimeError):
    """This box cannot render: the binary is missing, named so an operator knows what to install."""


class BrowserBusy(RuntimeError):
    """Renders are one at a time and the box was already rendering; the queue is the wait, not the render."""


def _site_dir(profiles: Path, site: str) -> Path:
    name = _SLUG.sub("-", (site or "").strip().lower()).strip("-") or "default"
    return profiles / name


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _last(lines: list[bytes]) -> str:
    return lines[-1].decode("utf-8", "replace").strip() if lines else ""


class Screen:
    """One virtual screen for the box, started on the first render and kept for the process.

    A browser with no screen is a browser with no rendering, and a rendering that has not happened is
    not a page. Started here rather than by systemd because the agent owns its lifetime: nothing is
    left drawing on a dead agent's display, and stopping it on the way out means the next start does
    not inherit a socket nobody serves.
    """

    def __init__(self, bin: str = "Xvfb", sockets: Path | str = Path("/tmp/.X11-unix")) -> None:
        self.bin = bin
        self.sockets = Path(sockets)
        self.display = ""
        self.proc: subprocess.Popen[bytes] | None = None
        self.log: Path | None = None
        self._at_exit = False

    @property
    def available(self) -> bool:
        return bool(shutil.which(self.bin))

    def start(self) -> str:
        if self.proc is not None and self.proc.poll() is None:
            return self.display
        if not self.available:
            raise NoBrowser(f"{self.bin} is not installed here: a headed browser needs a screen to draw on")
        last = ""
        for n in range(DISPLAY_BASE, DISPLAY_LAST + 1):
            why = self._try(n)
            if why is None:
                if not self._at_exit:
                    atexit.register(self.stop)
                    self._at_exit = True
                return self.display
            last = why
        self.display = ""
        raise NoBrowser(f"{self.bin} would not take a screen from :{DISPLAY_BASE} to :{DISPLAY_LAST}: {last}")

    def _try(self, n: int) -> str | None:
        """One display: None when it came up, and the reason when it did not.

        A display that will not take is not an incapacity. A stale socket from a server that died, or
        a number something else is already on, is a reason to try the next one — and Xvfb's own last
        line is in the reason, because that is the only place it exists.
        """
        self.display = f":{n}"
        # To a file, not a pipe: a long-lived child that outwrites a pipe buffer stops writing.
        fd, path = tempfile.mkstemp(prefix="armarium-xvfb", suffix=".log")
        self.log = Path(path)
        try:
            with os.fdopen(fd, "wb") as err:
                self.proc = subprocess.Popen(
                    [self.bin, self.display, "-screen", "0", "1280x1024x24", "-nolisten", "tcp"],
                    stdout=subprocess.DEVNULL,
                    stderr=err,
                )
        except OSError as e:
            raise NoBrowser(f"{self.bin} could not be started: {type(e).__name__}: {e}") from e
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            if self.proc.poll() is None and (self.sockets / f"X{n}").exists():
                return None
            if self.proc.poll() is not None:
                said = _last(self.log.read_bytes().splitlines()) if self.log else ""
                code, self.proc = self.proc.returncode, None
                self._drop_log()
                return f":{n} exited {code}: {said or 'no output'}"
            time.sleep(0.1)
        self.stop()
        return f":{n} never came up in 20s"

    def _drop_log(self) -> None:
        log, self.log = self.log, None
        if log is not None:
            with contextlib.suppress(OSError):
                log.unlink()

    def stop(self) -> None:
        proc, self.proc, self.display = self.proc, None, ""
        if proc is not None and proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        self._drop_log()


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
        timeout_s: float = 1800.0,
        screen: Screen | None = None,
        settle_idle_ms: int = 700,
        settle_max_s: float = 300.0,
    ) -> None:
        self.bin = bin
        self.proxy = proxy
        self.profiles = Path(profiles)
        self.timeout_s = float(timeout_s)
        self.settle_idle_ms = int(settle_idle_ms)
        self.settle_max_s = float(settle_max_s)
        # Nothing blocks adverts in here. It used to be an extension, and `--load-extension` stops a
        # headed chromium from opening its browser door at all — measured on this image, headed and
        # headless alike. The list is armarium-proxy's now, which is where egress is decided anyway.
        self.screen = screen or Screen()
        self._one_at_a_time = threading.Lock()
        self._natural_ua: str | None = None

    @property
    def installed(self) -> bool:
        return bool(shutil.which(self.bin)) and self.screen.available

    def user_agent(self) -> str:
        """The user agent this box's browser sends on its own, so the http tier can wear the same one.

        A real browser announces the version it actually is, so the two tiers tell a site the same
        story and both stay current when the box's browser is updated — where a pinned constant ages
        into a fingerprint, and mismatches the browser tier. Read from the version the binary reports
        rather than by starting the browser: it is not kept open, and a start just to be asked is a
        memory the box has already promised to the renders. "" means there is no browser here to ask,
        and the caller falls back to its own floor.

        The version goes in the shape the browser itself sends it, which is not the shape `--version`
        prints — see `_read_user_agent`.

        An empty answer is the moment, not the box: it is asked again next time, so a browser
        installed after the first ask is still worn. While no binary is there the re-ask costs a
        `which`, not a start.
        """
        if not self._natural_ua:
            self._natural_ua = self._read_user_agent()
        return self._natural_ua

    def _read_user_agent(self) -> str:
        binpath = shutil.which(self.bin)
        if not binpath:
            return ""
        try:
            done = subprocess.run([binpath, "--version"], capture_output=True, timeout=15, check=False)
        except OSError, subprocess.SubprocessError:
            return ""
        text = (done.stdout or b"").decode("utf-8", "replace") + " " + (done.stderr or b"").decode("utf-8", "replace")
        # "Chromium 120.0.6099.109". Only the major goes into the UA, because that is not what the
        # browser sends itself: since Chrome 101 the UA carries the major and `.0.0.0`, the build and
        # patch numbers being a client hint and not a header. A four-part version in a UA is the
        # thing a wall reads as a script, so copying the banner whole would announce the opposite of
        # what this method is for.
        version = re.search(r"\b(\d{1,5})\.\d+(?:\.\d+)*", text)
        if not version:
            return ""
        return f"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{version.group(1)}.0.0.0 Safari/537.36"

    def argv(self, port: int, *, site: str = "") -> list[str]:
        out = [
            self.bin,
            *FLAGS,
            f"--user-data-dir={_site_dir(self.profiles, site)}",
            f"--remote-debugging-port={port}",
            "--remote-debugging-address=127.0.0.1",
        ]
        if self.proxy:
            out.append(f"--proxy-server={self.proxy}")
        return [*out, "about:blank"]

    def env(self) -> dict[str, str]:
        runtime = self.profiles / "runtime"
        return {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.profiles),
            "LANG": "C.UTF-8",
            "DISPLAY": self.screen.display,
            "XDG_RUNTIME_DIR": str(runtime),
            "XDG_CACHE_HOME": str(self.profiles / "cache"),
        }

    def render(self, url: str, *, site: str = "") -> bytes:
        if not self.installed:
            raise NoBrowser(f"{self.bin} is not installed here: this box cannot render, so no needs_browser page can be fetched")
        if not self.proxy:
            # Nothing in this box may reach a site directly, so a render without the proxy is not a
            # slow fetch: it is a page that would sit in the firewall's drop counter for the timeout.
            raise FetchError(url, None, f"{self.bin} has no proxy to render through: set ARMARIUM_GUEST_PROXY")
        deadline = time.monotonic() + self.timeout_s
        if not self._one_at_a_time.acquire(timeout=self.timeout_s):
            raise BrowserBusy(f"this box was already rendering for {self.timeout_s:.0f}s")
        try:
            profile = _site_dir(self.profiles, site)
            try:
                profile.mkdir(parents=True, exist_ok=True)
                runtime = self.profiles / "runtime"
                runtime.mkdir(parents=True, exist_ok=True)
                runtime.chmod(0o700)  # chromium refuses a runtime dir the world can read
            except OSError as e:
                # A profile the box cannot make is not a browser the box has not: say which.
                raise FetchError(url, None, f"cannot create the render profile at {profile}: {e}") from e
            if deadline - time.monotonic() <= 0:
                raise FetchError(url, None, f"{self.bin} waited {self.timeout_s:.0f}s for the box and never started on {url}")
            return self._render(url, profile=profile, deadline=deadline)
        finally:
            self._one_at_a_time.release()

    def _render(self, url: str, *, profile: Path, deadline: float) -> bytes:
        self.screen.start()
        port = _free_port()
        # To a file, not a pipe: a browser that outwrites a 64KB pipe buffer stops writing, and a
        # browser that has stopped writing never opens its door. The file is the reason it did not.
        log = profile / f"chromium-{port}.log"
        try:
            with log.open("wb") as err:
                try:
                    proc = subprocess.Popen(
                        self.argv(port, site=str(profile.name)),
                        stdout=subprocess.DEVNULL,
                        stderr=err,
                        env=self.env(),
                    )
                except OSError as e:
                    raise NoBrowser(f"{self.bin} could not be started: {type(e).__name__}: {e}") from e
                try:
                    # The door opens in seconds when it is going to; the floor is for a start that
                    # was made to wait, the deadline for one that was not.
                    if not self._listening(port, deadline=max(deadline, time.monotonic() + 120.0)):
                        raise NoBrowser(f"{self.bin} never opened its browser door on {port} for {url}: {_tail(log)}")
                    import asyncio

                    # A slow day is the site's, not the box's: the render gets what is left of the
                    # caller's budget, recomputed now, floored so a contended start does not strand
                    # the page mid-load.
                    budget = max(300.0, deadline - time.monotonic() - 5.0)
                    body = asyncio.run(
                        cdp.render(
                            url,
                            port=port,
                            script=VISIBLE_DOM,
                            idle_ms=self.settle_idle_ms,
                            settle_max_s=min(self.settle_max_s, budget),
                            timeout_s=budget,
                        )
                    ).encode("utf-8")
                except cdp.CdpError as e:
                    # A page the browser would not drive is the site's answer, not the box's: park it.
                    raise Blocked(url, None, f"{self.bin} could not be driven on {url}: {_tail(log)} {e}") from e
                finally:
                    self._stop(proc)
        finally:
            with contextlib.suppress(OSError):
                log.unlink()
        if not body.strip():
            raise Blocked(url, None, f"{self.bin} returned no page for {url}")
        return body

    def _listening(self, port: int, *, deadline: float) -> bool:
        while time.monotonic() < deadline:
            try:
                cdp.tabs(port, timeout_s=2.0)
                return True
            except Exception:
                time.sleep(0.2)
        return False

    def _stop(self, proc: subprocess.Popen) -> None:
        if proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def _tail(path: Path) -> str:
    """What a browser said, minus what every browser on a box with no desktop says.

    dbus and crashpad complain on every start here and say nothing about the render; the line that
    matters is the last one that is not noise.
    """
    try:
        lines = [ln.strip() for ln in path.read_bytes().decode("utf-8", "replace").splitlines() if ln.strip()]
    except OSError:
        return "no output"
    quiet = [ln for ln in lines if not any(w in ln for w in ("dbus", "bus.cc", "crashpad", "cpufreq"))]
    return (quiet or lines)[-1] if (quiet or lines) else "no output"
