"""Entrypoint."""

from __future__ import annotations

import argparse
import os
import signal
import sys
import threading
import time

import uvicorn

from app import jobs
from app.api.security import EdgeGuard, bind_allowed
from app.api.submit import create_submit_app
from app.api.ui import create_ui_app
from app.db import DB
from app.env import Config, apply_env_file
from app.store import Store
from app.vm_client import VMClient
from app.worker import Sites, Worker, drop_plan, identity, record_plan


def build(cfg: Config) -> tuple[DB, Store, VMClient | None, str]:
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
    submit_url, submit_problem = cfg.submit_url()
    if submit_problem:
        if cfg.vm_ip:
            raise SystemExit(
                f"cannot tell the scraper VM where to submit: {submit_problem}. It is set to come back "
                f"to the address this process binds, and {cfg.bind} cannot travel in a URL."
            )
        print(f"WARNING: {submit_problem}", file=sys.stderr, flush=True)
    return db, store, vm, submit_url


# The join budget on the way out: inside the container's stop_grace_period=180s, so a loop that cannot
# finish its job in hand is named in the log before the plug is pulled.
STOP_JOIN_S = 150.0
# A registration whose `at` froze is pruned; a live process re-says its plan well inside that window.
PLAN_RENEW_S = 60.0


def _serve(app, host: str, port: int) -> None:
    uvicorn.run(app, host=host, port=port, log_level="warning", access_log=False)


def _worker_thread(worker: Worker, db: DB, crashed: threading.Event) -> threading.Thread:
    """One queue loop, in a thread of its own. Signals belong to `serve_loops`, not to here."""

    def loop() -> None:
        try:
            worker.run()
        except BaseException:
            crashed.set()
            db.event("worker", "the queue loop died; taking the process down with it")
            os.kill(os.getpid(), signal.SIGTERM)
            raise

    return threading.Thread(target=loop, name=f"armarium-{worker.purpose}-{worker.slot}", daemon=True)


def _loops(
    cfg: Config, db: DB, store: Store, vm, submit_url: str, purpose: str | None, crashed: threading.Event
) -> list[tuple[Worker, DB, threading.Thread]]:
    """One loop per slot, each on its own connection.

    Fetching and translating block on different things, so they run side by side; several of each
    so two novels are in flight at once. The queue and the site gate are what they share, and a
    loop renews its own claims, so none of them can steal another's job mid-visit.
    """
    out = []
    sites = Sites()  # shared: it is the one thing two loops must agree on
    base = identity()
    for want, count in (("scrape", cfg.scrape_loops), ("agent", jobs.agent_loop_count(db))):
        if purpose and purpose != want:
            continue
        for slot in range(1, count + 1):
            own = DB.open(cfg.db_path)  # one connection per loop: they claim at once
            worker = Worker(
                db=own,
                store=store,
                vm=vm,
                submit_url=submit_url,
                purpose=want,
                slot=slot,
                sites=sites,
                owner=base,
                name=f"{base}:{want}:{slot}",
            )
            out.append((worker, own, _worker_thread(worker, own, crashed)))
    return out


def serve_loops(cfg: Config, db: DB, store: Store, vm, submit_url: str, purpose: str | None) -> int:
    """The queue loops, and nothing else: no listener, so SIGTERM is ours to answer.

    uvicorn's own handlers end `asyncio.run` and then re-raise the signal with the default
    disposition, which is why the loops do not share a process with a listener: there is no
    `finally` to run in that shape, and a loop inside a job is never told to stop.
    """
    crashed = threading.Event()
    loops = _loops(cfg, db, store, vm, submit_url, purpose, crashed)
    halt = threading.Event()

    runs = {p: n for p, n in (("scrape", cfg.scrape_loops), ("agent", jobs.agent_loop_count(db))) if not purpose or purpose == p}
    # The doctor and the panel expect what this process declared, not what the environment says:
    # a box split into `--purpose` processes is then expected to have exactly the halves it runs.
    record_plan(db, identity(), runs)

    def stop_all(*_args) -> None:
        for worker, _, _ in loops:
            worker.ask_to_stop()
        halt.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, stop_all)
    for _, _, thread in loops:
        thread.start()
    print("armarium: queue loops " + ", ".join(w.name for w, _, _ in loops), flush=True)
    while not halt.wait(PLAN_RENEW_S):
        record_plan(db, identity(), runs)
    # A loop between jobs stops at once; one inside a job stops when the job ends. The join budget
    # fits the container's stop_grace_period, and a loop still working past it is named in the event log:
    # its claim goes back to the queue on the stale sweep, not silently.
    deadline = time.monotonic() + STOP_JOIN_S
    for worker, _, thread in loops:
        thread.join(timeout=max(0.0, deadline - time.monotonic()))
        if thread.is_alive():
            worker.db.event(
                "worker",
                f"{worker.name} was still inside a job at shutdown; the stale sweep will give its job back",
            )
    # A loop that died already said so in the event log; leave with a non-zero status so a crash
    # never reads as a clean stop. A crashed process keeps its plan:
    # its loops are still expected, which is how the doctor keeps reporting it.
    if not crashed.is_set():
        drop_plan(db, identity())
    return 1 if crashed.is_set() else 0


def main() -> int:
    ap = argparse.ArgumentParser(prog="armarium")
    ap.add_argument("--role", required=True, choices=["ui", "submit", "worker"])
    ap.add_argument(
        "--purpose", default=None, choices=["scrape", "agent"], help="which half of the queue --role worker takes; unset means both"
    )
    ap.add_argument("--host", default=None)
    args = ap.parse_args()
    if args.purpose is not None and args.role != "worker":
        ap.error("--purpose only applies to --role worker")

    apply_env_file()
    cfg = Config.from_env()
    host = args.host or cfg.bind

    if args.role == "worker":
        db, store, vm, submit_url = build(cfg)
        return serve_loops(cfg, db, store, vm, submit_url, args.purpose)
    db, store, vm, _ = build(cfg)
    if args.role == "ui":
        app = create_ui_app(db, store, EdgeGuard(cfg.edge_key or None), vm, library_root=cfg.library_root)
        _serve(app, host, cfg.port)
    else:
        _serve(create_submit_app(db, store, cfg.submit_token, vm=vm), host, cfg.submit_port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
