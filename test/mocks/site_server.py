"""Mock novel site: a **generated** site of shape A, served over HTTP.

Nothing here comes from a real site. The pages are produced by `test/mocks/synthetic_site.py` from a
seed, so they are byte-identical on every machine, and they deliberately keep the awkward structural
details a real shape has: absolute download links on hosts that are not the novel host and must be
discovered rather than constructed, a Referer requirement on the file, a GB18030 + CRLF body behind a
meta tag that claims gbk, the chapter title repeated as the first paragraph, the U+3000 indent, the
作者有话要说 block, and an index whose first URL is a synopsis page so the URL number is the chapter
number plus one.

It also drives the failures the anomaly detector is supposed to catch: a skipped chapter, an
out-of-order list, an injected watermark, a truncated file, a different book under the same adapter,
403/429 walls and mirror failover.
"""

from __future__ import annotations

import re
import threading
from http.server import BaseHTTPRequestHandler

from test.mocks.http import QuietServer
from test.mocks.synthetic_site import SYNTH_TITLE, SyntheticSite, pilot_like

BOOK_ID = "27965"
#: the hosts shape A serves its download from; reserved names, because a mock must not name a real host
DOWNLOAD_HOSTS = ("dl-one.example", "dl-two.example")
WATERMARK = "<p>示例水印 www.example-watermark.test 请收藏本站</p>"


class MockSite:
    """A generated shape-A site over real HTTP.

    Defaults to 127.0.0.1 on an ephemeral port, which is what every test wants. It can be told to bind
    somewhere else instead - `python3 -m test.mocks.site_server --host 192.168.122.1 --port 8931` serves
    the same pages to a scraper VM, which is the only way to test the guest end to end without touching
    a real novel site (see deploy/guest/README.md).
    """

    def __init__(self, site: SyntheticSite | None = None, *, bind: str = "127.0.0.1", port: int = 0) -> None:
        self.site = site or pilot_like(book_id=BOOK_ID)
        self.bind, self.requested_port = bind, port
        self.index_html = self.site.text(f"/read/{BOOK_ID}/")
        self.chapter_html = self.site.text(self.site.sample)
        self.download_html = self.site.text(f"/txt/dl-{BOOK_ID}.html")
        self._bulk_raw = self.site.paths[f"/download/{BOOK_ID}.txt"]
        self.requests: list[dict] = []
        self._lock = threading.Lock()
        self.faults: dict = {
            "block_chapters": False,  # bot wall on chapter pages
            "rate_limit": 0,  # next N chapter requests answer 429
            "truncated_bulk": False,  # paywall-cut the TXT
            "watermark": False,  # inject site branding into chapter bodies
            "drop_chapter": None,  # index list skips a chapter
            "shuffle_index": False,  # index list out of reading order
            "swap_novel": False,  # the index is suddenly a different book
            "first_mirror_down": False,  # pathid=0 fails, pathid=1 works
            "require_referer": True,
            "require_pass": True,
            "no_bulk_link": False,  # landing page links nothing
        }
        self._bulk_cache: str | None = None
        self._server: QuietServer | None = None
        self._thread: threading.Thread | None = None

    # --- content ----------------------------------------------------------

    def bulk_bytes(self) -> bytes:
        raw = self._bulk_raw
        if self.faults["truncated_bulk"]:
            # A paywall cut, not corrupt bytes: it stops at a chapter boundary, still
            # valid GB18030, then says so in the site's own words.
            text = raw.decode("gb18030")
            stop = int(len(text) * 0.6)
            boundary = text.rfind("\r\n第", 0, stop)
            cut = text[: boundary if boundary > 0 else stop].rstrip()
            return (cut + "\r\n\r\n章节错误，请点击报错\r\n").encode("gb18030")
        return raw

    @property
    def port(self) -> int:
        assert self._server is not None
        return self._server.server_address[1]

    @property
    def base_url(self) -> str:
        host = self.bind if self.bind not in ("0.0.0.0", "::", "") else "127.0.0.1"
        return f"http://{host}:{self.port}"

    def url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    def start(self) -> MockSite:
        self._server = QuietServer((self.bind, self.requested_port), _Handler)
        self._server.mock = self  # type: ignore[attr-defined]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    def __enter__(self) -> MockSite:
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()

    # --- route table (called by _Handler) ---------------------------------

    def handle(self, path: str, headers: dict) -> tuple[int, bytes, dict[str, str]]:
        clean = path.split("?", 1)[0]
        query = path.split("?", 1)[1] if "?" in path else ""
        with self._lock:
            self.requests.append(
                {
                    "path": path,
                    "host": headers.get("host", ""),
                    "ua": headers.get("user-agent", ""),
                    "referer": headers.get("referer", ""),
                }
            )

        if m := re.match(rf"^/read/{BOOK_ID}/(\d+)\.html$", clean):
            return self._chapter(int(m.group(1)))
        if re.match(rf"^/read/{BOOK_ID}/?$", clean):
            return self._index()
        if m := re.match(r"^/txt/dl-(\d+)\.html$", clean):
            return self._landing(m.group(1))
        if clean.endswith("/e/DownSys/doaction.php"):
            # The mock keeps the original download host as the first path segment, so the
            # adapter still sees two distinct mirrors and picks the live one.
            parts = clean.split("/")
            mirror = parts[1] if len(parts) > 2 else ""
            return self._download(query, headers, mirror)
        if clean.startswith("/UploadPic/"):
            return 200, _PNG, {"content-type": "image/jpeg"}
        return 404, b"<html>not found</html>", {"content-type": "text/html; charset=utf-8"}

    def _index(self) -> tuple[int, bytes, dict[str, str]]:
        html = self.index_html
        if self.faults["swap_novel"]:
            html = html.replace(f'content="{SYNTH_TITLE}"', 'content="另一本完全不一样的书"').replace(
                f"<h1>{SYNTH_TITLE}</h1>", "<h1>另一本完全不一样的书</h1>"
            )
        if self.faults["drop_chapter"]:
            n = self.faults["drop_chapter"]
            html = re.sub(rf'<li><a href="/read/{BOOK_ID}/{n + 1}\.html">[^<]*</a></li>', "", html, count=1)
        if self.faults["shuffle_index"]:
            block = re.search(r'<ul class="chapter-list"[^>]*>(.*?)</ul>', html, re.S)
            if block:
                items = re.findall(r"<li>.*?</li>", block.group(1), re.S)
                body = items[:1] + items[1:-1][::-1] + items[-1:]
                html = html.replace(block.group(1), "".join(body))
        return 200, html.encode("utf-8"), {"content-type": "text/html; charset=utf-8"}

    def _chapter(self, n: int) -> tuple[int, bytes, dict[str, str]]:
        if self.faults["block_chapters"]:
            return 403, b"<html>Access denied - verify you are human</html>", {"content-type": "text/html"}
        if self.faults["rate_limit"] > 0:
            self.faults["rate_limit"] -= 1
            return 429, b"<html>too many requests</html>", {"retry-after": "1", "content-type": "text/html"}
        if n == 1:
            return self._synopsis()
        if n == 2:
            html = self.chapter_html
        else:
            html = self._synth_chapter(n)
        if self.faults["watermark"]:
            html = html.replace("</span>", WATERMARK + "</span>")
        return 200, html.encode("utf-8"), {"content-type": "text/html; charset=utf-8"}

    def _synopsis(self) -> tuple[int, bytes, dict[str, str]]:
        """1.html is the 内容简介 page, not a chapter — the whole off-by-one in one page."""
        blurb = self.bulk_doc().blurb or "这段简介在夹具里是被替换掉的占位文字，不是原书的内容。"
        html = (
            f'<!DOCTYPE html><html><head><meta charset="utf-8"><title>{SYNTH_TITLE} 内容简介</title></head>'
            '<body class="read"><div class="intro"><h1 id="BookName">内容简介</h1>'
            f'<span id="Content" class="f20"><p>\u3000\u3000{blurb}</p></span></div></body></html>'
        )
        return 200, html.encode("utf-8"), {"content-type": "text/html; charset=utf-8"}

    def _synth_chapter(self, n: int) -> str:
        number = n - 1  # the pilot's off-by-one: 1.html is the synopsis
        sc = next((c for c in self.bulk_doc().chapters if c.number == number), None)
        title = sc.title if sc else f"缺失章节 {number}"
        body = [f"<p>\u3000\u3000{title}</p>"]
        if sc:
            for ln in sc.body.split("\n"):
                if ln.strip():
                    indented = ln if ln.startswith("\u3000") else "\u3000\u3000" + ln.strip()
                    body.append(f"<p>{indented}</p>")
        else:
            body.append("<p>\u3000\u3000此章未更新</p>")
        paras = "".join(body)
        return (
            '<!DOCTYPE html><html><head><meta charset="utf-8"><title>'
            f"{title}</title></head><body class='read' data-aid='{BOOK_ID}' data-cid='{n}'>"
            f"<div class='chapter_content pd6' id='{BOOK_ID}{n}'>"
            f"<h1 id='BookName'>{title}</h1><div class='pd6'></div>"
            f'<span id="Content" class="f20"><br/>{paras}</span></div>'
            '<script src="/js/read/page.js?v=1"></script>'
            "<script>if(/ExampleApp/.test(navigator.userAgent)){/* guard */}</script>"
            "</body></html>"
        )

    def bulk_doc(self):
        from app.text.split import split_bulk

        return split_bulk(self._bulk_text())

    def _bulk_text(self) -> str:
        if self._bulk_cache is None:
            self._bulk_cache = self._bulk_raw.decode("gb18030").replace("\r\n", "\n")
        return self._bulk_cache

    def _landing(self, book_id: str) -> tuple[int, bytes, dict[str, str]]:
        del book_id
        html = self.download_html
        # Point the two download mirrors at this server, keeping which original host each
        # link stands for, so "discover the link, never construct it" is really exercised.
        for host in DOWNLOAD_HOSTS:
            html = html.replace(f"https://{host}", f"{self.base_url}/{host}")
        if self.faults["no_bulk_link"]:
            html = re.sub(r"<a[^>]*doaction\.php[^>]*>", "<a href='javascript:;'>", html)
        return 200, html.encode("utf-8"), {"content-type": "text/html; charset=utf-8"}

    def _download(self, query: str, headers: dict, mirror: str = "") -> tuple[int, bytes, dict[str, str]]:
        if self.faults["require_pass"] and "pass=" not in query:
            return 403, b"missing token", {"content-type": "text/plain"}
        if self.faults["require_referer"] and not headers.get("referer"):
            return 403, b"direct access denied", {"content-type": "text/plain"}
        if mirror == DOWNLOAD_HOSTS[0] and self.faults["first_mirror_down"]:
            return 503, b"mirror down", {"content-type": "text/plain"}
        headers_out = {
            "content-type": "application/octet-stream",
            # HTTP headers are latin-1; a CN filename ships as RFC 5987 with an ASCII fallback.
            "content-disposition": "attachment; filename=\"novel.txt\"; filename*=UTF-8''%E4%BE%8B%E4%B9%A6.txt",
        }
        return 200, self.bulk_bytes(), headers_out

    def paths_seen(self) -> list[str]:
        return [r["path"] for r in self.requests]


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:  # silence
        del args

    def do_GET(self) -> None:
        mock: MockSite = self.server.mock  # type: ignore[attr-defined]
        status, body, headers = mock.handle(self.path, {k.lower(): v for k, v in self.headers.items()})
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


# 1x1 jpeg-ish placeholder for cover art (store tests only care about bytes).
_PNG = bytes.fromhex(
    "ffd8ffe000104a46494600010100000100010000ffdb004300080606070605080707"
    "07090908080a0c140d0c0b0b0c1912130f141d1a1f1e1d1a1c1c20242e2720222c23"
    "1c1c2837292c30313434341f27393d38323c2e333432ffc0000b080001000101011100"
    "ffc4001f0000010501010101010100000000000000000102030405060708090a0bffc4"
    "00b5100002010303020403050504040000017d01020300041105122131410613516107"
    "227114328191a1082342b1c11552d1f02433627282090a161718191a25262728292a34"
    "35363738393a434445464748494a535455565758595a636465666768696a7374757677"
    "78797a838485868788898a92939495969798999aa2a3a4a5a6a7a8a9aab2b3b4b5b6b7"
    "b8b9bac2c3c4c5c6c7c8c9cad2d3d4d5d6d7d8d9dae1e2e3e4e5e6e7e8e9eaf1f2f3f4"
    "f5f6f7f8f9faffda0008010100003f00fbfa28a2803fffd9"
)


def main(argv: list[str] | None = None) -> int:
    """Run the dev fixture site for a human, a VM, or `make dev-site`."""
    import argparse
    import signal

    ap = argparse.ArgumentParser(description="serve the generated shape-A site over HTTP")
    ap.add_argument("--host", default="127.0.0.1", help="bind address (a VM needs a routable one)")
    ap.add_argument("--port", type=int, default=8931)
    args = ap.parse_args(argv)
    site = MockSite(bind=args.host, port=args.port).start()
    print(f"shape-A mock site on {site.base_url}")
    print(f"  landing   {site.url('/read/27965/')}")
    print(f"  chapter 1 {site.url('/read/27965/2.html')}")
    print(f"  bulk txt  {site.url('/download/27965')}")
    print("Ctrl-C to stop.")
    # SIGTERM is how anything with a process table stops this: `deploy/guest/local-loop.sh` kills
    # what it started, and the default disposition is not reliable here — a run reported "pid 259718
    # ignored SIGTERM for 10s; killed it". Ctrl-C already worked, so the only thing missing was the
    # polite way out.
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    try:
        while not stop.wait(1):
            pass
    finally:
        site.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
