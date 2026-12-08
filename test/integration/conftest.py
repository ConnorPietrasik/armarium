"""Integration fixtures: the real listeners over real sockets.

The submit listener is served with uvicorn on a loopback port (exactly how it runs in the
container, minus Traefik) so the VM->app contract is exercised over HTTP, not by calling
functions. The UI is exercised through ASGI because the point there is the guard and the
payloads, not the socket.
"""

from __future__ import annotations

import socket
import threading
import time

import pytest
import uvicorn

from app.api.security import EdgeGuard
from app.api.submit import create_submit_app
from app.api.ui import create_ui_app
from app.vm_client import VMClient


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Listener:
    """A real uvicorn server on a loopback port.

    Not named `Test*`: pytest collects any imported class whose name starts with `Test`, and a class
    with an `__init__` is a collection warning that hides the ones worth reading.
    """

    def __init__(self, app, host: str = "127.0.0.1") -> None:
        self.port = free_port()
        self.server = uvicorn.Server(uvicorn.Config(app, host=host, port=self.port, log_level="error"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> Listener:
        self.thread.start()
        deadline = time.time() + 10
        while time.time() < deadline:
            if self.server.started:
                return self
            time.sleep(0.02)
        raise RuntimeError("test server did not start")

    def __exit__(self, *exc) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


@pytest.fixture
def submit_token() -> str:
    return "vm-token"


@pytest.fixture
def submit_server(db, store, submit_token):
    with Listener(create_submit_app(db, store, submit_token)) as srv:
        yield srv


@pytest.fixture
def ui_client(db, store, monkeypatch):
    """ASGI client with the edge headers set (the guard is on, as in production)."""
    from fastapi.testclient import TestClient

    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", "mock-llm-key")
    guard = EdgeGuard("edge-key-123")
    app = create_ui_app(db, store, guard)
    with TestClient(app, base_url="http://testserver", client=("127.0.0.1", 5555)) as client:
        client.headers.update({"x-armarium-edge-key": "edge-key-123", "remote-groups": "admins"})
        yield client


@pytest.fixture
def ui_client_with_vm(db, store, vm, submit_server, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", "mock-llm-key")
    vm_client = VMClient("127.0.0.1", vm.port, "vm-token")
    app = create_ui_app(db, store, EdgeGuard("edge-key-123"), vm=vm_client)
    with TestClient(app, base_url="http://testserver", client=("127.0.0.1", 5555)) as client:
        client.headers.update({"x-armarium-edge-key": "edge-key-123", "remote-groups": "admins"})
        yield client


@pytest.fixture
def vm(site, tmp_path):
    from test.mocks.vm_stub import MockVM

    with MockVM(site=site, token="vm-token", state_dir=tmp_path / "vm", allowlist=("127.0.0.1",)) as machine:
        yield machine
