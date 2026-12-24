"""Integration fixtures: the real listeners over real sockets."""

from __future__ import annotations

import re
import socket
import threading
import time

import pytest
import uvicorn

from app import jobs, repo
from app.api.security import EdgeGuard
from app.api.submit import create_submit_app
from app.api.ui import create_ui_app
from app.vm_client import VMClient


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _port_occupied(port: int, host: str = "127.0.0.1") -> bool:
    try:
        with socket.socket() as probe:
            # Match the servers' bind semantics, so a TIME_WAIT does not read as occupied.
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind((host, port))
            return False
    except OSError:
        return True


class Listener:
    """A real uvicorn server on a loopback port."""

    def __init__(self, app, host: str = "127.0.0.1", start_timeout: float = 10.0, stop_timeout: float = 10.0) -> None:
        self.app = app
        self.host = host
        self.start_timeout = start_timeout
        self.stop_timeout = stop_timeout
        self.port: int | None = None
        self.server: uvicorn.Server | None = None
        self.thread: threading.Thread | None = None

    def _start(self) -> bool:
        """One attempt on a fresh port. Returns False only when the port was taken, which is
        the one death worth retrying on: uvicorn exits the thread on a taken port instead of
        raising here, and the port is still occupied afterwards. Any other death (lifespan,
        import, config) happens before uvicorn binds, so the port is free and the cause is
        reported, not retried."""
        self.port = free_port()
        self.server = uvicorn.Server(uvicorn.Config(self.app, host=self.host, port=self.port, log_level="error"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        deadline = time.monotonic() + self.start_timeout
        while time.monotonic() < deadline:
            if self.server.started:
                return True
            if not self.thread.is_alive():
                if _port_occupied(self.port, self.host):
                    return False
                raise RuntimeError("test server exited before starting")
            time.sleep(0.02)
        # __exit__ never runs when __enter__ raises, so stop it here or the daemon
        # thread keeps serving on a port the failed test no longer owns.
        if not self._stop():
            raise RuntimeError("test server did not stop after start timeout")
        raise RuntimeError("test server did not start")

    def __enter__(self) -> Listener:
        for _ in range(5):
            if self._start():
                return self
        raise RuntimeError("test server did not bind")

    def _stop(self) -> bool:
        """Ask the server to exit and wait for it. True when the thread is dead."""
        if self.server is None or self.thread is None:
            return True
        self.server.should_exit = True
        self.thread.join(timeout=self.stop_timeout)
        return not self.thread.is_alive()

    def __exit__(self, *exc) -> None:
        if not self._stop() and not exc[0]:
            raise RuntimeError("test server did not stop")

    @property
    def base_url(self) -> str:
        assert self.port is not None
        return f"http://127.0.0.1:{self.port}"


@pytest.fixture
def rehost():
    """A reference adapter declaring these hosts and no others, so a row claiming them is not a lie."""

    def _rehost(source: str, *hosts: str) -> str:
        assert hosts, "rehost needs at least one host: an empty tuple is not valid Python"
        patched = re.sub(
            r"HOSTS: tuple\[str, \.\.\.\] = \([^)]*\)",
            f"HOSTS: tuple[str, ...] = ({', '.join(map(repr, hosts))},)",
            source,
            count=1,
        )
        assert patched != source, "the reference adapter changed shape; this patch needs updating"
        return patched

    return _rehost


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

    with MockVM(site=site, token="vm-token", state_dir=tmp_path / "vm") as machine:
        yield machine


@pytest.fixture
def seeded(db, store, novel, chapter, router, monkeypatch):
    """A novel with one final chapter, its translation, one decided name, a queued job, events."""
    from app.env import Config
    from app.library import index as lib_index
    from app.library.entries import Entry, write
    from app.library.layout import for_novel

    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", "mock-llm-key")
    db.set_setting("provider", {"base_url": router.base_url, "model": "radiance", "api_key_env": "ARMARIUM_LLM_API_KEY"})
    novel_id, chapter_id = chapter
    revision_id = int(repo.get_chapter(db, chapter_id)["current_revision"])
    _digest, target = store.put_text("translations", novel_id, "Xizhi looked up.\n")
    translation_id = repo.add_translation(
        db,
        chapter_id,
        revision_id,
        model="radiance",
        prompt_version="agent:000000000000",
        target_path=target,
        completeness_ratio=1.0,
    )
    repo.set_translation_tokens(db, translation_id, 120, 60)
    repo.set_translation_status(db, translation_id, "final", {"verdict": "clean", "findings": []})
    repo.set_current_translation(db, chapter_id, translation_id)
    repo.set_chapter_state(db, chapter_id, "final")
    repo.set_novel_state(db, novel_id, "translating")
    db.event("translate", "chapter 1 final via radiance", novel_id, chapter_id)

    lib = for_novel(Config(db_path=str(db.path), store_root=str(store.root)), novel_id, title="例书")
    lib.ensure()
    entry = Entry(term="西稚", kind="person", target="Xizhi", gender="female", locked=("target",))
    digest = write(lib.entry_path(entry.slug), entry)
    lib_index.sync(db, novel_id, entry, digest=digest, path=str(lib.entry_path(entry.slug)))

    jobs.enqueue(db, "translate", novel_id=novel_id, chapter_id=chapter_id)
    return {
        "novel_id": novel_id,
        "chapter_id": chapter_id,
        "translation_id": int(translation_id),
        "store": store,
        "db": db,
    }
