"""The one HTTP server the three mocks share."""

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
