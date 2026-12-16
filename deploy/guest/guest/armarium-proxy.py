#!/usr/bin/python3
"""The scraper VM's egress proxy: the only way anything leaves the guest.

It carries one piece of policy, and it is the shortest one there is: a list of hosts this box will
not fetch. Everything else about what may be reached is the firewall's business
(`armarium-nftables.sh` drops the private ranges), and its value stays that every request the box
makes is one journald line — including the ones the list turns away.

The list lives here and not in the browser because this is where egress is decided. An extension
that blocks the same hosts was measured to stop a headed chromium from starting at all, and a
browser that will not start is not a page.
"""

from __future__ import annotations

import contextlib
import http.server
import json
import os
import selectors
import socket
import socketserver
import sys

DEFAULT_LISTEN = "127.0.0.1:8888"
DEFAULT_BLOCKLIST = "/opt/armarium/blocklist.json"
BUFSIZE = 65536


def load_blocklist(path: str = DEFAULT_BLOCKLIST) -> tuple[str, ...]:
    """The hosts, lower-cased. An unreadable or malformed list is an empty one: a proxy that will not
    start because a list is missing takes the whole box offline to protect it from adverts."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.loads(fh.read())
    except OSError, ValueError:
        return ()
    hosts = data.get("hosts") if isinstance(data, dict) else None
    if not isinstance(hosts, list):
        return ()
    return tuple(sorted({str(h).strip().lower().lstrip(".") for h in hosts if str(h).strip()}))


def blocked(host: str, names: tuple[str, ...]) -> bool:
    host = (host or "").lower().rstrip(".")
    return any(host == n or host.endswith("." + n) for n in names)


class Proxy(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    #: filled in by `main`; a test can set it to drive the list without a file
    blocklist: tuple[str, ...] = ()

    def log_message(self, fmt: str, *args) -> None:
        print(f"armarium-proxy: {fmt % args}", file=sys.stderr, flush=True)

    def _refuse(self, host: str) -> None:
        print(f"armarium-proxy: refused {host} (on the box's list)", file=sys.stderr, flush=True)
        self.send_error(403, f"{host} is on this box's list")

    # --- verbs ------------------------------------------------------------

    def do_CONNECT(self) -> None:
        host, _, port = self.path.rpartition(":")
        try:
            target = (host, int(port or 443))
        except ValueError:
            self.send_error(400, "bad CONNECT target")
            return
        if blocked(host, self.blocklist):
            self._refuse(host)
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
        if blocked(host, self.blocklist):
            self._refuse(host)
            return
        try:
            remote = socket.create_connection((host, port), timeout=30)
        except OSError as e:
            self.send_error(502, f"{host}: {type(e).__name__}")
            return
        head = f"{self.command} {u.path or '/'}{('?' + u.query) if u.query else ''} HTTP/1.1\r\n"
        lines = b"".join(f"{k}: {v}\r\n".encode() for k, v in self.headers.items() if k.lower() not in ("proxy-connection", "connection"))
        body = self.rfile.read(int(self.headers.get("content-length") or 0)) if self.headers.get("content-length") else b""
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


def main() -> int:
    listen = os.environ.get("ARMARIUM_GUEST_PROXY_LISTEN") or DEFAULT_LISTEN
    host, _, port = str(listen).rpartition(":")
    if host not in ("127.0.0.1", "localhost", ""):
        print(f"armarium-proxy: refusing to bind {host}: loopback only", file=sys.stderr)
        return 2
    port = int(port or 8888)
    Proxy.blocklist = load_blocklist(os.environ.get("ARMARIUM_BLOCKLIST") or DEFAULT_BLOCKLIST)
    srv = Server(("127.0.0.1", port), Proxy)
    print(f"armarium-proxy: 127.0.0.1:{port}, {len(Proxy.blocklist)} host(s) on the list", file=sys.stderr, flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
