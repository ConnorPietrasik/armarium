"""Entrypoint.

Two listeners in one unprivileged process: the UI/API on ARMARIUM_PORT (the only port
Traefik knows about) and the machine submit listener on ARMARIUM_SUBMIT_PORT (never
routed). Dev mode without an edge key refuses to bind anything but loopback — the app
never runs open on a network unkeyed.

    python -m app.main            # both listeners
    python -m app.main --role worker
"""

from __future__ import annotations

import argparse
import asyncio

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
    db = DB.open(cfg.db_path)
    store = Store.open(cfg.store_root)
    vm = VMClient(cfg.vm_ip, cfg.vm_port, cfg.submit_token) if cfg.vm_ip else None
    guard = EdgeGuard(cfg.edge_key or None)
    submit_url = f"http://{cfg.bind}:{cfg.submit_port}"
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

    print(
        f"armarium: UI on http://{host}:{cfg.port} (routed), "
        f"submit on http://{host}:{cfg.submit_port} (never routed)",
        flush=True,
    )
    asyncio.run(_serve_together(_config(ui, host, cfg.port), _config(submit, host, cfg.submit_port)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
