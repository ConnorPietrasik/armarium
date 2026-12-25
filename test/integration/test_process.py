"""The entrypoint as a real process: roles, binds, refusal to run open, clean stop."""

from __future__ import annotations

import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path

import httpx
import pytest

REPO = Path(__file__).resolve().parent.parent.parent


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def two_ports() -> tuple[int, int]:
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


def _port_occupied(port: int) -> bool:
    try:
        with socket.socket() as probe:
            # Match the servers' bind semantics, so a TIME_WAIT does not read as occupied.
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(("127.0.0.1", port))
            return False
    except OSError:
        return True


def _answered(role: str, port: int, token: str) -> bool:
    """One probe that only this role's listener answers: /healthz for ui, the token-gated
    machine healthz for submit, a bare connection for anything else."""
    try:
        if role == "ui":
            return httpx.get(f"http://127.0.0.1:{port}/healthz", timeout=0.5).status_code == 200
        if role == "submit":
            r = httpx.get(
                f"http://127.0.0.1:{port}/machine/healthz",
                headers={"authorization": f"Bearer {token}"},
                timeout=0.5,
            )
            return r.status_code == 200
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            return True
    except httpx.HTTPError, OSError:
        return False


def _listening(proc: subprocess.Popen, port: int) -> bool | None:
    """Does `proc` itself hold a LISTEN socket on `port`? None when /proc cannot say."""
    try:
        inodes = set()
        for fd in Path(f"/proc/{proc.pid}/fd").iterdir():
            try:
                target = os.readlink(fd)
            except OSError:
                continue
            if target.startswith("socket:[") and target.endswith("]"):
                inodes.add(target[8:-1])
        if not inodes:
            return False
        for name in ("/proc/net/tcp", "/proc/net/tcp6"):
            try:
                lines = Path(name).read_text(encoding="utf-8").splitlines()[1:]
            except OSError:
                continue
            for line in lines:
                fields = line.split()
                if len(fields) >= 10 and fields[3] == "0A" and int(fields[1].rsplit(":", 1)[1], 16) == port and fields[9] in inodes:
                    return True
        return False
    except OSError, ValueError, IndexError:
        return None


def _bound(
    proc: subprocess.Popen, role: str, port: int, *, token: str = "process-token", deadline: float = 15.0, confirm: float = 1.0
) -> bool:
    """False only when `proc` died before its own listener answered. A live but slow process
    answers True and the caller's own wait reports it.

    An answer is not trusted until the child itself holds a LISTEN socket on the port:
    a neighbour can answer while this process is still starting and about to die on
    bind, and no survival window can tell the two apart. Where /proc cannot say, fall
    back to requiring the process to stay alive `confirm` seconds past the first answer."""
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        if proc.poll() is not None:
            return False
        if _answered(role, port, token):
            listening = _listening(proc, port)
            if listening is True:
                return True
            if listening is False:
                time.sleep(0.05)
                continue
            confirm_end = time.monotonic() + confirm
            while time.monotonic() < confirm_end:
                if proc.poll() is not None:
                    return False
                time.sleep(0.05)
            return proc.poll() is None
        time.sleep(0.05)
    return proc.poll() is None


def _discard(proc: subprocess.Popen) -> None:
    """Reap a dead attempt and close its pipes, so a retry does not leak either."""
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
    for stream in (proc.stdout, proc.stderr):
        if stream is not None:
            stream.close()


def spawn(
    tmp_path: Path,
    role: str,
    port: int | None = None,
    submit_port: int | None = None,
    *,
    extra=(),
    retry_bind: bool = True,
    **over: str,
) -> tuple[subprocess.Popen, int, int]:
    """A role process, probed until its listener answers (workers have no listener and are
    returned at once). Ports left as None are allocated; ports given are honoured.

    A listener that dies before answering got a neighbour's port only if the port is
    still occupied afterwards: then, when the port was auto-allocated and `retry_bind`
    is on, it is given a fresh port and another attempt. A death on a free port is a
    verdict on the role (a refusal, a bad config), and is returned as it is. The last
    attempt is returned whatever it did, so a real failure still fails."""
    port_auto, submit_auto = port is None, submit_port is None
    if port_auto and submit_auto:
        port, submit_port = two_ports()
    else:
        if port_auto:
            port = free_port()
            while submit_port is not None and port == submit_port:
                port = free_port()
        if submit_auto:
            submit_port = free_port()
            while submit_port == port:
                submit_port = free_port()
    attempt = 0
    while True:
        proc = subprocess.Popen(
            [sys.executable, "-m", "app.main", "--role", role, *extra],
            cwd=str(tmp_path),
            env=env_for(tmp_path, port, submit_port, **over),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if role == "worker":
            return proc, port, submit_port
        checked = port if role == "ui" else submit_port
        if _bound(proc, role, checked, token=over.get("ARMARIUM_SUBMIT_TOKEN") or "process-token"):
            return proc, port, submit_port
        checked_auto = port_auto if role == "ui" else submit_auto
        if not (retry_bind and checked_auto and attempt < 3 and _port_occupied(checked)):
            return proc, port, submit_port
        _discard(proc)
        attempt += 1
        if port_auto and submit_auto:
            port, submit_port = two_ports()
        elif port_auto:
            port = free_port()
            while port == submit_port:
                port = free_port()
        elif submit_auto:
            submit_port = free_port()
            while submit_port == port:
                submit_port = free_port()


def drain(proc: subprocess.Popen) -> str:
    """Everything the process wrote, both streams.

    Kept apart until read, so a failure that quotes `out` quotes the traceback too: an exit code
    with nothing written to it is only diagnosable after the fact if both streams were kept.
    """
    out, err = proc.stdout.read(), proc.stderr.read()
    return f"{out}{err}" if err else out


def wait_http(url: str, proc: subprocess.Popen, deadline: float = 40.0) -> None:
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        if proc.poll() is not None:
            raise AssertionError(f"process exited early ({proc.returncode}):\n{drain(proc)}")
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
            raise AssertionError(f"process exited early ({proc.returncode}):\n{drain(proc)}")
        try:
            r = httpx.get(url, headers={"authorization": f"Bearer {token}"}, timeout=1.0)
            if r.status_code == 200:
                return r.json()
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    raise AssertionError(f"{url} never answered")


def stop(proc: subprocess.Popen, sig=signal.SIGTERM) -> tuple[int, str]:
    proc.send_signal(sig)
    try:
        code = proc.wait(timeout=25)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
        raise AssertionError("process ignored the stop signal") from None
    return code, drain(proc)


def clean(code: int, out: str) -> None:
    assert code in (0, -15, 143), f"exit {code}: {out}"
    assert "Traceback" not in out, out


# --- the listeners ------------------------------------------------------------


def test_ui_and_submit_are_two_listeners_on_two_ports(tmp_path):
    """One process per port: nothing but a loop lives beside the loops."""
    ui, port, _ = spawn(tmp_path, "ui")
    machine, _, submit = spawn(tmp_path, "submit")
    try:
        wait_http(f"http://127.0.0.1:{port}/healthz", ui)
        body = wait_machine(f"http://127.0.0.1:{submit}/machine/healthz", machine, "process-token")
        assert body["ok"] is True and body["queue"] == 0

        page = httpx.get(f"http://127.0.0.1:{port}/", timeout=5)
        assert page.status_code == 200 and "Armarium" in page.text
        assert httpx.get(f"http://127.0.0.1:{port}/api/novels", timeout=5).json() == []
        assert httpx.get(f"http://127.0.0.1:{port}/static/style.css", timeout=5).status_code == 200

        assert httpx.get(f"http://127.0.0.1:{submit}/machine/healthz", timeout=5).status_code == 401
        r = httpx.post(f"http://127.0.0.1:{submit}/machine/scrape", json={}, timeout=5)
        assert r.status_code == 401, "an unauthenticated scrape submission is refused"
        assert httpx.get(f"http://127.0.0.1:{submit}/api/novels", timeout=5).status_code == 404, (
            "the internal listener serves no UI: the internal namespace stays unrouted"
        )
    finally:
        clean(*stop(machine))
        clean(*stop(ui))


def test_dev_mode_still_answers_and_is_loopback_only(tmp_path):
    """No edge key: the guard is off, which is only ever allowed on a loopback bind."""
    proc, port, _ = spawn(tmp_path, "ui")
    try:
        wait_http(f"http://127.0.0.1:{port}/healthz", proc)
        assert httpx.get(f"http://127.0.0.1:{port}/api/queue", timeout=5).status_code == 200
    finally:
        clean(*stop(proc))


def test_refuses_a_public_bind_without_the_edge_key(tmp_path):
    """`it worked in dev` must never mean `it worked unkeyed`."""
    proc, _, _ = spawn(tmp_path, "ui", ARMARIUM_BIND="0.0.0.0", retry_bind=False)
    code = proc.wait(timeout=30)
    out = drain(proc)
    assert code != 0 and "loopback" in out.lower(), out


def test_refuses_a_wildcard_bind_when_a_guest_is_configured(tmp_path):
    """The guest is told to submit to the address this process binds, and `0.0.0.0` cannot travel."""
    proc, _, _ = spawn(
        tmp_path,
        "ui",
        ARMARIUM_BIND="0.0.0.0",
        ARMARIUM_EDGE_KEY="process-edge-key",
        ARMARIUM_VM_IP="192.168.122.91",
        retry_bind=False,
    )
    code = proc.wait(timeout=30)
    out = drain(proc)
    assert code != 0 and "ARMARIUM_SUBMIT_HOST" in out, out
    assert "submit" in out.lower(), out


def test_refuses_to_start_without_db_and_store(tmp_path):
    env = env_for(tmp_path, free_port())
    env.pop("ARMARIUM_DB"), env.pop("ARMARIUM_STORE")
    proc = subprocess.Popen(
        [sys.executable, "-m", "app.main", "--role", "ui"],
        cwd=str(tmp_path),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    code = proc.wait(timeout=30)
    out = drain(proc)
    assert code != 0 and "ARMARIUM_DB" in out and "ARMARIUM_STORE" in out, out


# --- the worker role --------------------------------------------------------


def test_worker_finishes_the_job_in_hand_then_leaves(tmp_path):
    proc, _, _ = spawn(tmp_path, "worker")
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


def set_provider_from_outside(db_path: Path, router) -> None:
    """Point the spawned processes at a router that answers, over the database, like any client."""
    with sqlite3.connect(db_path, timeout=30) as conn:
        conn.execute(
            "insert into settings(key, value_json, updated_at) values(?,?,?) "
            "on conflict(key) do update set value_json = excluded.value_json, updated_at = excluded.updated_at",
            (
                "provider",
                json.dumps({"base_url": router.base_url, "model": router.model, "api_key_env": "ARMARIUM_LLM_API_KEY", "retries": 0}),
                time.time(),
            ),
        )
        conn.commit()


def test_the_panel_sees_the_loops_of_another_process(tmp_path):
    """The loops are their own process, and the panel still says whether they are running."""
    from test.mocks.llm_server import MockRouter

    ui, port, submit = spawn(tmp_path, "ui")
    try:
        wait_http(f"http://127.0.0.1:{port}/healthz", ui)
        assert httpx.get(f"http://127.0.0.1:{port}/api/queue", timeout=5).json()["worker_age_s"] is None, (
            "a panel with no loops beside it must not claim one is beating"
        )
        with MockRouter() as router:
            set_provider_from_outside(tmp_path / "armarium.sqlite3", router)
            worker, _, _ = spawn(tmp_path, "worker", ARMARIUM_LLM_API_KEY="mock-llm-key")
            try:
                # Every loop's beat is written by its own thread: waiting for the first one alone would
                # compare a count that is still on its way.
                health = wait_worker_heartbeat(
                    f"http://127.0.0.1:{port}/healthz",
                    worker,
                    ready=lambda b: (
                        b.get("worker_age_s") is not None and b["worker_age_s"] < 60 and b["worker_loops"] == b["worker_expected"]
                    ),
                )
                assert health["worker_loops"] == health["worker_expected"], health
                db_path = tmp_path / "armarium.sqlite3"
                enqueue_from_outside(db_path, "translate")
                assert wait_job_closed(db_path, worker), "the queue loop never claimed the job it was given"
            finally:
                clean(*stop(worker))
    finally:
        clean(*stop(ui))


def beat_slots(db_path: Path) -> set[str]:
    """The `<purpose>:<slot>` tail of every heartbeat: the beat name carries the process, which
    changes with every run; the slots do not."""
    conn = sqlite3.connect(db_path)
    try:
        return {":".join(r[0].split(":")[-2:]) for r in conn.execute("select key from settings where key like 'worker_heartbeat:%'")}
    finally:
        conn.close()


def wait_beats(db_path: Path, wanted: set[str], deadline: float = 40.0) -> set[str]:
    # The file exists the moment the worker connects, before `init()` has created the schema:
    # reading `settings` in that window is "no such table", which is "not ready", not a
    # failure. (On a slow host the first read usually lands after init, which hid this.)
    def _ready() -> set[str]:
        if not db_path.exists():
            return set()
        try:
            return beat_slots(db_path)
        except sqlite3.OperationalError:
            return set()

    end = time.monotonic() + deadline
    while time.monotonic() < end:
        seen = _ready()
        if wanted <= seen:
            return seen
        time.sleep(0.2)
    raise AssertionError(f"{sorted(wanted)} never beat; saw {sorted(_ready())}")


def test_the_worker_runs_the_loops_it_was_configured(tmp_path):
    """Scrape loops come from the environment; agent loops are one per run the box may hold
    (`agent_concurrency`, 2 by default). `--purpose` is the half of them this process takes."""
    db_path = tmp_path / "armarium.sqlite3"
    both, _, _ = spawn(tmp_path, "worker", ARMARIUM_SCRAPE_LOOPS="1")
    try:
        seen = wait_beats(db_path, {"scrape:1", "agent:1", "agent:2"})
        assert seen == {"scrape:1", "agent:1", "agent:2"}, seen
    finally:
        clean(*stop(both))

    only, _, _ = spawn(tmp_path, "worker", extra=["--purpose", "agent"], ARMARIUM_SCRAPE_LOOPS="1")
    try:
        wait_beats(db_path, {"agent:1", "agent:2"})
        assert "scrape:1" not in beat_slots(db_path), "--purpose scrape was asked for and ran anyway"
    finally:
        clean(*stop(only))


def enqueue_from_outside(db_path: Path, type_: str) -> None:
    """Put a row in the queue the way any client would: over the database, from another process."""
    with sqlite3.connect(db_path, timeout=30) as conn:
        conn.execute(
            "insert into jobs(type, payload_json, priority, state, created_at) values(?,?,?,'ready',strftime('%s','now'))",
            (type_, "{}", 100),
        )
        conn.commit()


def wait_job_closed(db_path: Path, proc: subprocess.Popen, deadline: float = 40.0) -> bool:
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        if proc.poll() is not None:
            raise AssertionError(f"process exited early ({proc.returncode}):\n{drain(proc)}")
        with sqlite3.connect(db_path, timeout=30) as conn:
            row = conn.execute("select state from jobs where type = 'translate' order by id desc limit 1").fetchone()
        if row and row[0] in ("done", "failed", "parked"):
            return True
        time.sleep(0.3)
    return False


def wait_worker_heartbeat(url: str, proc: subprocess.Popen, deadline: float = 40.0, ready: Callable[[dict], bool] | None = None) -> dict:
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        if proc.poll() is not None:
            raise AssertionError(f"process exited early ({proc.returncode}):\n{drain(proc)}")
        try:
            body = httpx.get(url, timeout=1.0).json()
        except httpx.HTTPError:
            time.sleep(0.2)
            continue
        if ready is None or ready(body):
            return body
        time.sleep(0.2)
    raise AssertionError(f"{url} never reported a worker heartbeat")


def test_spawn_preserves_an_explicit_port(tmp_path):
    wanted = free_port()
    proc, port, _ = spawn(tmp_path, "ui", wanted)
    try:
        assert port == wanted
        wait_http(f"http://127.0.0.1:{port}/healthz", proc)
    finally:
        clean(*stop(proc))


def test_spawn_never_allocates_the_explicit_submit_port(tmp_path, monkeypatch):
    """With only `submit_port` given, the auto-allocated `port` must not land on it:
    the initial allocation dedupes the way the retry path already did. A worker has no
    listener, so the stubbed `free_port` sequence is enough to pin the branch."""
    submit_port = free_port()
    # Distinct from `submit_port` by construction: a hard-coded fallback could itself be
    # the port `free_port()` just handed out, and the de-dup loop would never move on.
    other_port = submit_port + 1 if submit_port < 65535 else submit_port - 1
    calls = {"n": 0}

    def colliding_then_free():
        calls["n"] += 1
        return submit_port if calls["n"] == 1 else other_port

    monkeypatch.setattr(sys.modules[__name__], "free_port", colliding_then_free)
    proc, port, got_submit = spawn(tmp_path, "worker", submit_port=submit_port)
    try:
        assert got_submit == submit_port
        assert port == other_port and calls["n"] == 2, "the auto port landed on the explicit submit port"
    finally:
        clean(*stop(proc))


def test_spawn_retries_when_a_neighbour_takes_the_auto_port(tmp_path, monkeypatch):
    """The first auto-allocated submit port is held by a neighbour: the child dies on bind,
    and spawn must give it a fresh port rather than report the neighbour's answer."""
    hog_port = free_port()
    real_two_ports = two_ports
    calls = {"n": 0}

    def first_taken_then_free():
        calls["n"] += 1
        return (free_port(), hog_port) if calls["n"] == 1 else real_two_ports()

    monkeypatch.setattr(sys.modules[__name__], "two_ports", first_taken_then_free)
    with socket.socket() as hog:
        hog.bind(("127.0.0.1", hog_port))
        hog.listen()
        proc, _, submit = spawn(tmp_path, "submit")
        try:
            assert submit != hog_port and calls["n"] == 2, "spawn never retried on a taken port"
            body = wait_machine(f"http://127.0.0.1:{submit}/machine/healthz", proc, "process-token")
            assert body["ok"] is True
        finally:
            clean(*stop(proc))


def test_spawn_retries_when_a_neighbour_answers_on_the_auto_port(tmp_path, monkeypatch):
    """A neighbour that answers like the real listener: spawn must wait for the child's
    own bind (or its death on bind), not accept the neighbour's answer."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Neighbour(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b'{"ok": true, "queue": 0}'
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            del a

    hog = ThreadingHTTPServer(("127.0.0.1", 0), Neighbour)
    hog.daemon_threads = True
    threading.Thread(target=partial(hog.serve_forever, poll_interval=0.01), daemon=True).start()
    hog_port = hog.server_address[1]
    real_two_ports = two_ports
    calls = {"n": 0}

    def first_taken_then_free():
        calls["n"] += 1
        return (free_port(), hog_port) if calls["n"] == 1 else real_two_ports()

    monkeypatch.setattr(sys.modules[__name__], "two_ports", first_taken_then_free)
    try:
        proc, _, submit = spawn(tmp_path, "submit")
        try:
            assert submit != hog_port and calls["n"] == 2, "spawn accepted the neighbour's answer"
            body = wait_machine(f"http://127.0.0.1:{submit}/machine/healthz", proc, "process-token")
            assert body["ok"] is True
        finally:
            clean(*stop(proc))
    finally:
        hog.shutdown()
        hog.server_close()


def test_a_listener_that_cannot_bind_takes_the_process_down(tmp_path):
    port, submit = two_ports()
    with socket.socket() as hog:
        hog.bind(("127.0.0.1", submit))
        hog.listen()
        proc, _, _ = spawn(tmp_path, "submit", port, submit, retry_bind=False)
        code = proc.wait(timeout=40)
        out = drain(proc)
    assert code != 0, out
    assert "address already in use" in out.lower() or "bind" in out.lower(), out


def test_a_slow_vm_call_does_not_stop_the_ui(tmp_path):
    """A slow site must not take the interface down with it."""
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

    vm = ThreadingHTTPServer(("127.0.0.2", 0), SlowVM)
    vm.daemon_threads = True
    threading.Thread(target=partial(vm.serve_forever, poll_interval=0.01), daemon=True).start()
    vm_port = vm.server_address[1]

    proc, ui_port, submit = spawn(tmp_path, "ui", ARMARIUM_VM_IP="127.0.0.2", ARMARIUM_GUEST_PORT=str(vm_port))
    try:
        wait_http(f"http://127.0.0.1:{ui_port}/healthz", proc)
        slow = threading.Thread(
            target=httpx.post,
            args=(f"http://127.0.0.1:{ui_port}/api/novels",),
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
        r = httpx.get(f"http://127.0.0.1:{ui_port}/healthz", timeout=5.0)
        took = time.monotonic() - started
        assert r.status_code == 200 and json.loads(r.text)["ok"] is True
        assert took < 1.0, f"/healthz waited {took:.1f}s behind the VM call: the loop is blocked"
        slow.join(timeout=25)
    finally:
        vm.shutdown()
        vm.server_close()
        stop(proc)


@pytest.mark.parametrize(
    "role,extra",
    [
        ("ui", ["--purpose", "scrape"]),
        ("submit", ["--purpose", "agent"]),
    ],
)
def test_a_purpose_beside_the_listeners_is_refused(tmp_path, role, extra):
    """`--purpose` says which half of the queue *this worker* takes, and only a worker has one."""
    proc, _, _ = spawn(tmp_path, role, extra=extra, retry_bind=False)
    out, err = proc.communicate(timeout=40)
    assert proc.returncode != 0, out + err
    assert "--purpose" in out + err, out + err
