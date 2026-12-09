"""Entrypoint."""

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
    return uvicorn.Config(app, host=host, port=port, log_level="warning", access_log=False)


def _serve(app, host: str, port: int) -> None:
    uvicorn.run(app, host=host, port=port, log_level="warning", access_log=False)


async def _serve_together(*configs: uvicorn.Config) -> None:
    servers = [uvicorn.Server(c) for c in configs]
    await asyncio.gather(*(s.serve() for s in servers))


def _worker_thread(worker: Worker, db: DB) -> threading.Thread:
    """The queue loop beside the listeners, in a thread of its own."""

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
        worker.run()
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
        worker.ask_to_stop()
        thread.join(timeout=30.0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
