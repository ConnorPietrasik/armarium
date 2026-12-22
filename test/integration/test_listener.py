"""The Listener fixture itself: a start that times out must not leave a server running."""

from __future__ import annotations

import asyncio
import socket
import threading
import time
from collections.abc import Callable
from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI

from test.integration.conftest import Listener


def _wait_dead(thread: threading.Thread, deadline: float = 5.0) -> None:
    end = time.monotonic() + deadline
    while thread.is_alive() and time.monotonic() < end:
        time.sleep(0.02)
    assert not thread.is_alive(), "the server thread outlived its shutdown gate"


def _gated_lifespan(gate: threading.Event) -> Callable:
    """A lifespan whose teardown blocks until `gate` is set, so a stop that asks for
    shutdown really does not finish within the join timeout."""

    @asynccontextmanager
    async def lifespan(app):
        yield
        await asyncio.to_thread(gate.wait)

    return lifespan


def test_a_server_that_starts_too_slowly_is_stopped_not_left_running():
    @asynccontextmanager
    async def lifespan(app):
        await asyncio.sleep(2)
        yield

    listener = Listener(FastAPI(lifespan=lifespan), start_timeout=0.3)
    with pytest.raises(RuntimeError, match="did not start"), listener:
        pass
    assert listener.thread is not None and not listener.thread.is_alive()
    assert listener.port is not None
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", listener.port))


@pytest.mark.filterwarnings("ignore:Exception in thread.*:pytest.PytestUnhandledThreadExceptionWarning")
def test_a_startup_that_fails_is_reported_not_retried_as_a_bind_failure():
    # uvicorn ends a failed lifespan with sys.exit() in the server thread; that thread
    # death is exactly what Listener reports, so the warning is the expected mechanism.
    attempts: list[int] = []

    @asynccontextmanager
    async def lifespan(app):
        attempts.append(1)
        raise RuntimeError("lifespan boom")
        yield

    with pytest.raises(RuntimeError, match="exited before starting"), Listener(FastAPI(lifespan=lifespan), start_timeout=5):
        pass
    assert attempts == [1], "a startup failure is not a taken port: retrying hides the cause"


def test_exit_raises_when_the_server_will_not_stop():
    gate = threading.Event()
    listener = Listener(FastAPI(lifespan=_gated_lifespan(gate)), stop_timeout=0.2)
    try:
        with pytest.raises(RuntimeError, match="did not stop"), listener:
            pass
        assert listener.thread is not None and listener.thread.is_alive(), "the stop was not actually unstoppable"
    finally:
        gate.set()
        if listener.thread is not None:
            _wait_dead(listener.thread)


def test_exit_does_not_raise_while_an_exception_is_in_flight():
    gate = threading.Event()
    listener = Listener(FastAPI(lifespan=_gated_lifespan(gate)), stop_timeout=0.2)
    try:
        with pytest.raises(ValueError, match="boom"), listener:
            raise ValueError("boom")
        assert listener.thread is not None and listener.thread.is_alive(), "the stop was not actually unstoppable"
    finally:
        gate.set()
        if listener.thread is not None:
            _wait_dead(listener.thread)
