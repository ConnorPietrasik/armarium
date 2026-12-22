"""The one HTTP server the three mocks share."""

from __future__ import annotations

import contextlib
import socket
import sys
from http.server import ThreadingHTTPServer

DROPPED = (ConnectionResetError, BrokenPipeError, TimeoutError)


class QuietServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def get_request(self):
        # Headers and body go out as separate writes; without NODELAY the client's delayed ACK
        # stalls every response ~40ms on loopback, which is most of what a fixture costs.
        sock, addr = super().get_request()
        with contextlib.suppress(OSError):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return sock, addr

    def serve_forever(self, poll_interval: float = 0.01) -> None:
        # The 0.5s default makes every shutdown() wait up to half a second; these are throwaway
        # fixtures, and a test that outlives its server is caught by the socket, not the poll.
        super().serve_forever(poll_interval)

    def handle_error(self, request, client_address) -> None:
        if isinstance(sys.exc_info()[1], DROPPED):
            return
        super().handle_error(request, client_address)
