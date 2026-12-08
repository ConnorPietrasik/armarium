"""The one HTTP server the three mocks share.

A client that hangs up mid-response (a TestClient closing a stream, a socket we abandon
when a test ends) makes BaseHTTPRequestHandler print a traceback to stderr. That noise
hides real failures in a test run, and none of it means anything: a dropped connection is
what tests do to servers.
"""

from __future__ import annotations

import sys
from http.server import ThreadingHTTPServer

DROPPED = (ConnectionResetError, BrokenPipeError, TimeoutError)


class QuietServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address) -> None:
        if isinstance(sys.exc_info()[1], DROPPED):
            return
        super().handle_error(request, client_address)
