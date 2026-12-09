"""Entrypoint.

Two listeners in one unprivileged process: the UI/API on ARMARIUM_PORT (the only port
Traefik knows about) and the machine submit listener on ARMARIUM_SUBMIT_PORT (never
routed). Dev mode without an edge key refuses to bind anything but loopback — the app
never runs open on a network unkeyed.

    python -m app.main                 # UI + submit listener + the queue loop
    python -m app.main --role worker   # the queue loop, and nothing else
    python -m app.main --role ui       # one listener, for a split deployment

`all` is the default and it runs the worker too. A `--role all` that only served HTTP was a system that
accepted novels, queued their chapters and translated nothing, with a green operations screen the whole
time — the queue looked busy because it was.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import signal
import sys
import threading

import uvicorn

from app.api.security import EdgeGuard, bind_allowed
from app.api.submit import create_submit_app
from app.api.ui import create_ui_app
from app.db import DB
from app.env import Config, apply_env_file
from app.store import Store
from app.vm_client import VMClient
from app.worker import Worker


def build(cfg: Config):
    if problems := cfg.missing_for_run():
        raise SystemExit(f"missing configuration: {', '.join(problems)} (see .env.example)")
    if not bind_allowed(cfg.bind, cfg.edge_key):
        raise SystemExit(f"refusing to bind {cfg.bind} without ARMARIUM_EDGE_KEY: dev mode is loopback-only")
    if cfg.vm_ip and not cfg.submit_token:
        # Not fatal: a box being set up has to be able to start the UI in order to be configured, and a
        # service that refuses to boot cannot be fixed from its own screens. But it is said out loud,
        # because a disabled submit listener is otherwise invisible — the UI works, the queue sits still,
        # and `check_submit_token` is the check that says why.
        print(
            "WARNING: ARMARIUM_VM_IP is set but ARMARIUM_SUBMIT_TOKEN is not: the machine submit "
            "listener will refuse every post (403) and nothing can scrape or translate.",
            file=sys.stderr,
            flush=True,
        )
    db = DB.open(cfg.db_path)
    store = Store.open(cfg.store_root)
    vm = VMClient(cfg.vm_ip, cfg.vm_port, cfg.submit_token) if cfg.vm_ip else None
    guard = EdgeGuard(cfg.edge_key or None)
    # Where the guest must come back to. Fatal when a guest is configured, because the alternative is a
    # box that boots, serves the UI, dispatches work and then refuses every answer with a connection
    # refused three networks away from the setting that caused it.
    submit_url, submit_problem = cfg.submit_url()
    if submit_problem:
        if cfg.vm_ip:
            raise SystemExit(
                f"cannot tell the scraper VM where to submit: {submit_problem}. It is set to come back "
                f"to the address this process binds, and {cfg.bind} cannot travel in a URL."
            )
        print(f"WARNING: {submit_problem}", file=sys.stderr, flush=True)
    return (
        db,
        store,
        vm,
        create_ui_app(db, store, guard, vm, library_root=cfg.library_root),
        create_submit_app(db, store, cfg.submit_token, vm=vm),
        submit_url,
    )


def _config(app, host: str, port: int) -> uvicorn.Config:
    # Access logs stay off: Traefik logs every request, and this container has nothing
    # to add to it.
    return uvicorn.Config(app, host=host, port=port, log_level="warning", access_log=False)


def _serve(app, host: str, port: int) -> None:
    uvicorn.run(app, host=host, port=port, log_level="warning", access_log=False)


async def _serve_together(*configs: uvicorn.Config) -> None:
    """Both listeners in one event loop, so a listener that cannot bind takes the process
    down with it. Half a system, quietly serving only the UI while the VM has nowhere to
    submit to, is the failure mode worth being loud about.

    uvicorn installs its own SIGTERM handler per server and re-raises the captured signal
    LIFO on exit, so one signal drains both servers and the process still dies of SIGTERM
    (143), which is what a supervisor expects.
    """
    servers = [uvicorn.Server(c) for c in configs]
    await asyncio.gather(*(s.serve() for s in servers))


def _worker_thread(worker: Worker, db: DB) -> threading.Thread:
    """The queue loop beside the listeners, in a thread of its own.

    A thread and not a second process because the loop is a `while` over the same SQLite file the
    listeners already hold open, and one supervisor (systemd, docker) then owns one PID and one restart.
    If the loop dies the *process* dies: a worker thread that ended in an uncaught exception leaves an
    HTTP server cheerfully accepting jobs nothing will ever claim, which is the failure this whole file
    exists to prevent, so it is answered with a SIGTERM to ourselves and a restart rather than a log line.
    """

    def loop() -> None:
        try:
            worker.run()
        except BaseException:
            db.event("worker", "the queue loop died; taking the process down with it")
            os.kill(os.getpid(), signal.SIGTERM)
            raise

    thread = threading.Thread(target=loop, name="armarium-worker", daemon=True)
    thread.start()
    return thread


def main() -> int:
    ap = argparse.ArgumentParser(prog="armarium")
    ap.add_argument("--role", default="all", choices=["all", "ui", "submit", "worker"])
    ap.add_argument("--host", default=None)
    args = ap.parse_args()

    apply_env_file()
    cfg = Config.from_env()
    host = args.host or cfg.bind
    db, store, vm, ui, submit, submit_url = build(cfg)

    if args.role == "worker":
        worker = Worker(db, store, vm=vm, submit_url=submit_url)
        worker.run()  # installs SIGTERM/SIGINT handling: finish the job, then exit
        return 0
    if args.role == "ui":
        _serve(ui, host, cfg.port)
        return 0
    if args.role == "submit":
        _serve(submit, host, cfg.submit_port)
        return 0

    worker = Worker(db, store, vm=vm, submit_url=submit_url)
    thread = _worker_thread(worker, db)
    print(
        f"armarium: UI on http://{host}:{cfg.port} (routed), "
        f"submit on http://{host}:{cfg.submit_port} (never routed), worker {worker.name}",
        flush=True,
    )
    try:
        asyncio.run(_serve_together(_config(ui, host, cfg.port), _config(submit, host, cfg.submit_port)))
    finally:
        # The listeners are down; ask the loop to finish the job in hand and give it a moment to do it.
        # It is a daemon thread, so a wedged job cannot hold the process open past this.
        worker.ask_to_stop()
        thread.join(timeout=30.0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
