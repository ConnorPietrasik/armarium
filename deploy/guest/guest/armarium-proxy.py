#!/usr/bin/python3
"""The scraper VM's egress proxy: the only way anything leaves the guest."""

from __future__ import annotations

import contextlib
import http.server
import json
import os
import selectors
import socket
import socketserver
import sys
import threading
from pathlib import Path

DEFAULT_CONF = "/var/lib/armarium/proxy-allowlist.json"
BUFSIZE = 65536


class Allowlist:
    """The gate's memory: the domain list, its hash, and the file's stamp."""

    def __init__(self, path: Path) -> None:
        self.path, self.stamp, self.domains, self.sha = path, None, [], ""
        self.lock = threading.Lock()
        self.complained: str | None = None

    def _cannot_read(self, why: str) -> tuple[list[str], str]:
        """Deny everything, and say why once per change of state."""
        if self.complained != why:
            self.complained = why
            print(
                f"armarium-proxy: CANNOT READ {self.path}: {why} — denying all egress",
                file=sys.stderr,
                flush=True,
            )
        return [], ""

    def load(self) -> tuple[list[str], str]:
        try:
            st = self.path.stat()
        except OSError as e:
            return self._cannot_read(str(e))
        with self.lock:
            if st.st_mtime_ns != self.stamp:
                try:
                    conf = json.loads(self.path.read_text(encoding="utf-8"))
                except (ValueError, OSError) as e:
                    self._cannot_read(str(e))
                else:
                    if self.complained is not None:
                        print(f"armarium-proxy: {self.path} readable again", file=sys.stderr, flush=True)
                        self.complained = None
                    self.domains = [str(d).strip().lower() for d in conf.get("domains") or []]
                    self.sha = str(conf.get("sha256") or "")
                self.stamp = st.st_mtime_ns
            return self.domains, self.sha

    def allows(self, host: str) -> bool:
        host = host.strip().lower().strip(".")
        return any(host == d or host.endswith("." + d) for d in self.domains if d)


class Proxy(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    allow: Allowlist

    def log_message(self, fmt: str, *args) -> None:
        print(f"armarium-proxy: {fmt % args}", file=sys.stderr, flush=True)

    # --- the gate ---------------------------------------------------------

    def _gate(self, host: str, port: int) -> bool:
        domains, sha = self.allow.load()
        if self.allow.allows(host):
            self.log_message("allow %s:%s (%d domains, %s)", host, port, len(domains), sha or "-")
            return True
        self.log_message("deny %s:%s (not on the allowlist of %d)", host, port, len(domains))
        return False

    def _refuse(self, host: str, port: int) -> None:
        body = (f"armarium-proxy: {host}:{port} is not on the site allowlist\n").encode()
        self.send_response(403)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # --- verbs ------------------------------------------------------------

    def do_CONNECT(self) -> None:
        host, _, port = self.path.rpartition(":")
        try:
            target = (host, int(port or 443))
        except ValueError:
            self.send_error(400, "bad CONNECT target")
            return
        if not self._gate(host, target[1]):
            self._refuse(host, target[1])
            return
        try:
            remote = socket.create_connection(target, timeout=30)
        except OSError as e:
            self.send_error(502, f"{host}: {type(e).__name__}")
            return
        self.send_response(200, "Connection Established")
        self.end_headers()
        self._pump(remote)

    def do_GET(self) -> None:
        self._relay()

    def do_POST(self) -> None:
        self._relay()

    def _relay(self) -> None:
        """Plain absolute-URI HTTP through the same gate (novel sites are http:)."""
        from urllib.parse import urlparse

        u = urlparse(self.path)
        host = u.hostname or ""
        port = u.port or 80
        if not host:
            self.send_error(400, "not an absolute URI (this proxy is for CONNECT and http://)")
            return
        if not self._gate(host, port):
            self._refuse(host, port)
            return
        try:
            remote = socket.create_connection((host, port), timeout=30)
        except OSError as e:
            self.send_error(502, f"{host}: {type(e).__name__}")
            return
        head = f"{self.command} {u.path or '/'}{('?' + u.query) if u.query else ''} HTTP/1.1\r\n"
        lines = b"".join(
            f"{k}: {v}\r\n".encode()
            for k, v in self.headers.items()
            if k.lower() not in ("proxy-connection", "connection")
        )
        body = (
            self.rfile.read(int(self.headers.get("content-length") or 0))
            if self.headers.get("content-length")
            else b""
        )
        remote.sendall(head.encode() + lines + b"Connection: close\r\n\r\n" + body)
        self._pump(remote, read_client=False)

    # --- plumbing ---------------------------------------------------------

    def _pump(self, remote: socket.socket, *, read_client: bool = True) -> None:
        sel = selectors.DefaultSelector()
        client = self.connection
        for s in (client, remote):
            s.setblocking(False)
        try:
            sel.register(client, selectors.EVENT_READ, remote)
            sel.register(remote, selectors.EVENT_READ, client)
            if not read_client:
                sel.unregister(client)
            while True:
                for key, _ in sel.select(timeout=120):
                    src, dst = key.fileobj, key.data
                    try:
                        data = src.recv(BUFSIZE)
                    except OSError:
                        return
                    if not data:
                        return
                    try:
                        dst.sendall(data)
                    except OSError:
                        return
        finally:
            sel.close()
            with contextlib.suppress(OSError):
                remote.close()


class Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    DROPPED = (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, TimeoutError)

    def handle_error(self, request, client_address) -> None:
        if isinstance(sys.exc_info()[1], self.DROPPED):
            return
        super().handle_error(request, client_address)


def main(argv: list[str]) -> int:
    conf = Path(argv[1] if len(argv) > 1 else os.environ.get("ARMARIUM_GUEST_PROXY_CONF", DEFAULT_CONF))
    allow = Allowlist(conf)
    domains, _ = allow.load()
    try:
        listen = json.loads(conf.read_text(encoding="utf-8")).get("listen") or "127.0.0.1:8888"
    except OSError, ValueError:
        listen = os.environ.get("ARMARIUM_GUEST_PROXY_LISTEN", "127.0.0.1:8888")
    host, _, port = str(listen).rpartition(":")
    if host not in ("127.0.0.1", "localhost", ""):
        print(f"armarium-proxy: refusing to bind {host}: loopback only", file=sys.stderr)
        return 2
    Server.allow = allow  # type: ignore[attr-defined]
    Proxy.allow = allow
    srv = Server(("127.0.0.1", int(port or 8888)), Proxy)
    print(
        f"armarium-proxy: 127.0.0.1:{port}, {len(domains)} domain(s), config {conf}",
        file=sys.stderr,
        flush=True,
    )
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
