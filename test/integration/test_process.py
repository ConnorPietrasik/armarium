"""The entrypoint as a real process: roles, binds, refusal to run open, clean stop.

Nothing here mocks uvicorn. `python -m app.main` is what the container's CMD is, so this
is the only place that proves the two listeners come up, that dev mode is loopback-only,
and that a stop request leaves the queue in a state another worker can pick up.
"""

from __future__ import annotations

import os
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parent.parent.parent


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def two_ports() -> tuple[int, int]:
    """Two ports that are free *together*: the listeners are adjacent by convention, and
    picking one and adding 1 can collide with something already bound."""
    first = free_port()
    with socket.socket() as probe:
        try:
            probe.bind(("127.0.0.1", first + 1))
            return first, first + 1
        except OSError:
            second = free_port()
            if second == first:
                return two_ports()
            return first, second


def env_for(tmp_path: Path, port: int, submit_port: int | None = None, **over: str) -> dict[str, str]:
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("ARMARIUM_")},
        "PYTHONPATH": str(REPO),
        "ARMARIUM_BIND": "127.0.0.1",
        "ARMARIUM_PORT": str(port),
        "ARMARIUM_SUBMIT_PORT": str(submit_port or port + 1),
        "ARMARIUM_DB": str(tmp_path / "armarium.sqlite3"),
        "ARMARIUM_STORE": str(tmp_path / "store"),
        "ARMARIUM_SUBMIT_TOKEN": "process-token",
    }
    env.update({k: v for k, v in over.items() if v})
    return env


def spawn(
    tmp_path: Path, role: str, port: int, submit_port: int | None = None, **over: str
) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-m", "app.main", "--role", role],
        # cwd, not REPO: the app loads `.env` from its working directory, so a developer's
        # real .env (edge key, store prefix, VM address) would silently become the test's
        # configuration and the failures would make no sense. PYTHONPATH carries the import.
        cwd=str(tmp_path),
        env=env_for(tmp_path, port, submit_port, **over),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def wait_http(url: str, proc: subprocess.Popen, deadline: float = 40.0) -> None:
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        if proc.poll() is not None:
            raise AssertionError(f"process exited early ({proc.returncode}):\n{proc.stdout.read()}")
        try:
            if httpx.get(url, timeout=1.0).status_code == 200:
                return
        except httpx.HTTPError:
            time.sleep(0.2)
    raise AssertionError(f"{url} never answered")


def wait_machine(url: str, proc: subprocess.Popen, token: str, deadline: float = 40.0) -> dict:
    """The submit listener answers nothing without the machine token, not even healthz."""
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        if proc.poll() is not None:
            raise AssertionError(f"process exited early ({proc.returncode}):\n{proc.stdout.read()}")
        try:
            r = httpx.get(url, headers={"authorization": f"Bearer {token}"}, timeout=1.0)
            if r.status_code == 200:
                return r.json()
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    raise AssertionError(f"{url} never answered")


def stop(proc: subprocess.Popen, sig=signal.SIGTERM) -> tuple[int, str]:
    """Returns (returncode, output). uvicorn dies *of* SIGTERM (-15, i.e. 143 to a shell)
    instead of exiting 0, which is what a supervisor expects. A hang or a traceback is
    the failure this looks for."""
    proc.send_signal(sig)
    try:
        code = proc.wait(timeout=25)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
        raise AssertionError("process ignored the stop signal") from None
    return code, proc.stdout.read()


def clean(code: int, out: str) -> None:
    assert code in (0, -15, 143), f"exit {code}: {out}"
    assert "Traceback" not in out, out


# --- the container's actual command -----------------------------------------


def test_all_role_serves_ui_and_submit_on_two_ports(tmp_path):
    port, submit = two_ports()
    proc = spawn(tmp_path, "all", port, submit)
    try:
        wait_http(f"http://127.0.0.1:{port}/healthz", proc)
        machine = wait_machine(f"http://127.0.0.1:{submit}/machine/healthz", proc, "process-token")
        assert machine["ok"] is True and machine["queue"] == 0

        ui = httpx.get(f"http://127.0.0.1:{port}/", timeout=5)
        assert ui.status_code == 200 and "Armarium" in ui.text
        assert httpx.get(f"http://127.0.0.1:{port}/api/novels", timeout=5).json() == []
        assert httpx.get(f"http://127.0.0.1:{port}/static/style.css", timeout=5).status_code == 200

        # the submit listener speaks the machine protocol and nothing else
        # The port is `submit`, never `port + 1`: two_ports() proves two ports are free *together*
        # and its fallback returns a non-adjacent pair, so the adjacency convention is a preference
        # this test's environment does not control. Hardcoding +1 made `make integration` red on any
        # run where the neighbour was busy, with a connection refused on a port nothing owns.
        assert httpx.get(f"http://127.0.0.1:{submit}/machine/healthz", timeout=5).status_code == 401
        r = httpx.post(f"http://127.0.0.1:{submit}/machine/scrape", json={}, timeout=5)
        assert r.status_code == 401, "an unauthenticated scrape submission is refused"
        assert httpx.get(f"http://127.0.0.1:{submit}/api/novels", timeout=5).status_code == 404, (
            "the internal listener serves no UI: the internal namespace stays unrouted"
        )
    finally:
        clean(*stop(proc))


def test_dev_mode_still_answers_and_is_loopback_only(tmp_path):
    """No edge key: the guard is off, which is only ever allowed on a loopback bind."""
    port = free_port()
    proc = spawn(tmp_path, "ui", port)
    try:
        wait_http(f"http://127.0.0.1:{port}/healthz", proc)
        assert httpx.get(f"http://127.0.0.1:{port}/api/queue", timeout=5).status_code == 200
    finally:
        clean(*stop(proc))


def test_refuses_a_public_bind_without_the_edge_key(tmp_path):
    """`it worked in dev` must never mean `it worked unkeyed`."""
    port = free_port()
    proc = spawn(tmp_path, "ui", port, ARMARIUM_BIND="0.0.0.0")
    code = proc.wait(timeout=30)
    out = proc.stdout.read()
    assert code != 0 and "loopback" in out.lower(), out


def test_refuses_a_wildcard_bind_when_a_guest_is_configured(tmp_path):
    """The guest is told to submit to the address this process binds, and `0.0.0.0` cannot travel.

    Typing `http://0.0.0.0:8791` inside the guest reaches the guest's own door, so a box bound to
    everything dispatches work that can never come back: every scrape and every chapter fails as
    "submit failed: connection refused" on a host whose listener is up, whose `/healthz` answers, and
    whose doctor says the guest is healthy. Starting anyway would be starting to fail later, somewhere
    else, with a setting two machines away from the message.
    """
    port, submit = two_ports()
    proc = spawn(
        tmp_path,
        "ui",
        port,
        submit,
        ARMARIUM_BIND="0.0.0.0",
        ARMARIUM_EDGE_KEY="process-edge-key",
        ARMARIUM_VM_IP="192.168.122.91",
    )
    code = proc.wait(timeout=30)
    out = proc.stdout.read()
    assert code != 0 and "ARMARIUM_SUBMIT_HOST" in out, out
    assert "submit" in out.lower(), out

def test_refuses_to_start_without_db_and_store(tmp_path):
    env = env_for(tmp_path, free_port())
    env.pop("ARMARIUM_DB"), env.pop("ARMARIUM_STORE")
    proc = subprocess.Popen(
        [sys.executable, "-m", "app.main", "--role", "ui"],
        # not REPO: the app would find the developer's real .env there and happily start
        # with its database path, and this test is about what happens when there is none
        cwd=str(tmp_path),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    code = proc.wait(timeout=30)
    out = proc.stdout.read()
    assert code != 0 and "ARMARIUM_DB" in out and "ARMARIUM_STORE" in out, out


# --- the worker role --------------------------------------------------------


def test_worker_finishes_the_job_in_hand_then_leaves(tmp_path):
    port = free_port()
    proc = spawn(tmp_path, "worker", port)
    try:
        end = time.monotonic() + 30
        while not (tmp_path / "armarium.sqlite3").exists() and time.monotonic() < end:
            time.sleep(0.2)
        assert (tmp_path / "armarium.sqlite3").exists(), "the worker opened its database"
        time.sleep(1.0)
        clean(*stop(proc))
    except AssertionError:
        proc.kill()
        raise
    conn = sqlite3.connect(tmp_path / "armarium.sqlite3")
    messages = [r[0] for r in conn.execute("select message from events order by id")]
    conn.close()
    assert any("stopped on request" in m for m in messages), messages


def test_all_role_runs_the_queue_loop_too(tmp_path):
    """The container's command has to *work*, not merely serve.

    `--role all` used to start two listeners and no worker, so a deployment that did not also run
    `--role worker` accepted novels, queued every chapter, translated nothing, and showed a healthy
    operations screen the whole time. Nothing in the suite noticed, because nothing asked the process
    whether anybody was inside it. This asks twice: first that the loop reports a heartbeat, then that
    it actually claims a row a stranger put in the queue.
    """
    port, submit = two_ports()
    proc = spawn(tmp_path, "all", port, submit)
    try:
        wait_http(f"http://127.0.0.1:{port}/healthz", proc)
        health = wait_worker_heartbeat(f"http://127.0.0.1:{port}/healthz", proc)
        assert health["worker_age_s"] is not None and health["worker_age_s"] < 60, health

        db_path = tmp_path / "armarium.sqlite3"
        enqueue_from_outside(db_path, "translate")
        assert wait_job_closed(db_path, proc), "the queue loop never claimed the job it was given"
    finally:
        clean(*stop(proc))


def enqueue_from_outside(db_path: Path, type_: str) -> None:
    """Put a row in the queue the way any client would: over the database, from another process.

    A `translate` with no chapter is deliberate — the handler closes it as failed without reaching for
    a VM, a model or a site, so the test proves claiming and closing and nothing else.
    """
    with sqlite3.connect(db_path, timeout=30) as conn:
        conn.execute(
            "insert into jobs(type, payload_json, priority, state, created_at) "
            "values(?,?,?,'ready',strftime('%s','now'))",
            (type_, "{}", 100),
        )
        conn.commit()


def wait_job_closed(db_path: Path, proc: subprocess.Popen, deadline: float = 40.0) -> bool:
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        if proc.poll() is not None:
            raise AssertionError(f"process exited early ({proc.returncode}):\n{proc.stdout.read()}")
        with sqlite3.connect(db_path, timeout=30) as conn:
            row = conn.execute(
                "select state from jobs where type = 'translate' order by id desc limit 1"
            ).fetchone()
        if row and row[0] in ("done", "failed", "parked"):
            return True
        time.sleep(0.3)
    return False


def wait_worker_heartbeat(url: str, proc: subprocess.Popen, deadline: float = 40.0) -> dict:
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        if proc.poll() is not None:
            raise AssertionError(f"process exited early ({proc.returncode}):\n{proc.stdout.read()}")
        try:
            body = httpx.get(url, timeout=1.0).json()
        except httpx.HTTPError:
            time.sleep(0.2)
            continue
        if body.get("worker_age_s") is not None:
            return body
        time.sleep(0.2)
    raise AssertionError(f"{url} never reported a worker heartbeat")


def test_a_listener_that_cannot_bind_takes_the_process_down(tmp_path):
    """Silently serving only the UI, while the VM has nowhere to submit to, is the failure
    mode worth being loud about."""
    port, submit = two_ports()
    with socket.socket() as hog:
        hog.bind(("127.0.0.1", submit))
        hog.listen()
        proc = spawn(tmp_path, "all", port, submit)
        code = proc.wait(timeout=40)
        out = proc.stdout.read()
    assert code != 0, out
    assert "address already in use" in out.lower() or "bind" in out.lower(), out


def test_a_slow_vm_call_does_not_stop_the_ui(tmp_path):
    """A slow site must not take the interface down with it.

    `async def` plus a blocking call is the trap: the handler awaits nothing, so the event
    loop is the caller and the entire app — the reading view, the queue, the SSE ticker —
    freezes for as long as the scraper VM takes to answer. This spawns the real process,
    points it at a VM that sleeps, and asks /healthz to answer while the probe is in
    flight."""
    import json
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    probe_slept = threading.Event()

    class SlowVM(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a) -> None:
            del a

        def do_POST(self) -> None:
            n = int(self.headers.get("content-length") or 0)
            self.rfile.read(n)
            body = b'{"title":"probe","author":"a","chapters":[],"bulk_links":[]}'
            if self.path == "/dispatch/probe":
                probe_slept.set()
                time.sleep(3.0)
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST

    vm_port = free_port()
    vm = ThreadingHTTPServer(("127.0.0.2", vm_port), SlowVM)
    vm.daemon_threads = True
    threading.Thread(target=vm.serve_forever, daemon=True).start()

    submit = free_port()
    # the app talks to the VM at ARMARIUM_VM_IP:ARMARIUM_PORT, so the stub has to own that
    # number on a different loopback address while the UI owns it on 127.0.0.1
    proc = spawn(tmp_path, "ui", vm_port, submit, ARMARIUM_VM_IP="127.0.0.2")
    try:
        wait_http(f"http://127.0.0.1:{vm_port}/healthz", proc)
        slow = threading.Thread(
            target=httpx.post,
            args=(f"http://127.0.0.1:{vm_port}/api/novels",),
            kwargs={
                "json": {"url": "https://www.shape-a.example/read/27965/", "adapter_id": "shape_a"},
                "timeout": 25.0,
            },
            daemon=True,
        )
        slow.start()
        end = time.monotonic() + 10
        while not probe_slept.is_set() and time.monotonic() < end:
            time.sleep(0.05)
        assert probe_slept.is_set(), "the VM never saw the probe"
        started = time.monotonic()
        r = httpx.get(f"http://127.0.0.1:{vm_port}/healthz", timeout=5.0)
        took = time.monotonic() - started
        assert r.status_code == 200 and json.loads(r.text)["ok"] is True
        assert took < 1.0, f"/healthz waited {took:.1f}s behind the VM call: the loop is blocked"
        slow.join(timeout=25)
    finally:
        vm.shutdown()
        vm.server_close()
        stop(proc)
