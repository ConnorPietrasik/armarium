"""Adapters as app state: an object in the store, a row in the table, a file the guest agrees to.

The repository ships no adapters (`DESIGN.md`, `adapters/__init__.py`). A site's adapter arrives at run
time — written by the agent pipeline for that site, or installed by an operator while the pipeline is
being built — and from then on it lives in three places that have to agree:

*   the **object store**, immutable, which is where the reviewed source actually is;
*   the **`adapters` table**, which says which version of a site is `active` and which is quarantined;
*   a **materialised directory**, which is what `adapters.registry` imports.

The scraper VM has a fourth copy, pushed by `sync_to_vm` the same way the site allowlist is pushed:
compared by digest, written only when it differs, and reported back by the guest from the file it
actually holds. That comparison is not decoration. The allowlist bug was a guest that reported a list
from memory while nothing enforced it, and every scrape then failed three layers away from the cause
with every offline test green; an adapter that the app believes is installed and the guest never loaded
is the same failure wearing a different hat.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from adapters.registry import REGISTRY, AdapterRejected, Registry, check_source, sha256
from app import repo
from app.db import DB
from app.env import Config
from app.store import Store

#: the whole-novel object store namespace has no novel to belong to; adapters are global
GLOBAL_SCOPE = 0


def directory(adapter_dir: str | Path | None = None) -> Path:
    """Where installed adapters are materialised. Deliberately not a source directory: it is rebuilt
    from the store on every start, and deleting it costs one restart."""
    return Path(str(adapter_dir or "").strip() or "var/adapters")


def install(
    db: DB,
    store: Store,
    *,
    site_id: str,
    source: str,
    version: str,
    hosts: tuple[str, ...] = (),
    model: str | None = None,
    pi_session_id: str | None = None,
    state: str = "active",
) -> dict[str, Any]:
    """Store, record and load one adapter source.

    `check_source` runs here *and* in the guest. The app running the check is the app grading its own
    generated code; the box that executes it is the one with something to lose, so it checks too.
    """
    problems = check_source(source)
    if problems:
        raise AdapterRejected(site_id, problems)
    digest, path = store.put_text("adapters", GLOBAL_SCOPE, source, ext="py")
    row_id = repo.record_adapter(
        db,
        site_id,
        version,
        hosts=hosts,
        state=state,
        source="agent" if pi_session_id else "manual",
        pi_session_id=pi_session_id,
        model=model,
        diff_path=path,
    )
    db.event(
        "adapter",
        f"{site_id}@{version} stored ({digest[:12]}) as {state}" + (f" by {model}" if model else ""),
        novel_id=None,
    )
    return {"id": row_id, "site_id": site_id, "version": version, "digest": digest, "path": path}


def active_rows(db: DB) -> list:
    return repo.adapter_rows(db)


def active(db: DB, site_id: str) -> str | None:
    row = repo.active_adapter(db, site_id)
    return str(row["diff_path"] or "") if row else None


def quarantine(db: DB, site_id: str, reason: str) -> None:
    """Take a site's adapter out of service. The scrape jobs then park with a reason instead of running
    code that the app has evidence is wrong; the object stays, so the operator can read what it did."""
    changed = repo.set_adapter_state(db, site_id, "quarantined")
    db.event(
        "adapter",
        f"{site_id} quarantined: {reason}" + ("" if changed else " (nothing was active)"),
        novel_id=None,
    )


def materialize(
    db: DB,
    store: Store,
    adapter_dir: str | Path | None = None,
    registry: Registry = REGISTRY,
    *,
    write: bool = True,
) -> dict[str, Any]:
    """Write every active adapter into the registry directory and load the directory.

    A file the registry refuses is left on disk and reported: one adapter that a new pi release
    disagrees with must not take down the sites that work.

    `write=False` is the read-only half of the same code, for the one caller that must not write: the
    doctor runs as root on the server (`ufw status` needs it) and this directory belongs to the service
    user, so a doctor that wrote it would leave adapter files root-owned 0644 that the app's own
    `write_text` cannot overwrite — a check that breaks the thing it checks. It loads into the registry
    it is handed (the doctor passes a throwaway one) and touches no file.
    """
    out = {"loaded": [], "refused": {}, "written": 0}
    target = directory(adapter_dir)
    if write:
        target.mkdir(parents=True, exist_ok=True)
    want: dict[str, str] = {}
    known: set[str] = set()
    for row in repo.adapter_rows(db):
        site_id, path = str(row["site_id"]), str(row["diff_path"] or "")
        known.add(site_id)
        if str(row["state"]) != "active" or site_id in want or not path:
            continue
        want[site_id] = path
        if write:
            (target / f"{site_id}.py").write_text(store.read_text(path), encoding="utf-8")
            out["written"] += 1
    # Retire what the table no longer calls active, and nothing else. Clearing the whole registry
    # would be one process deciding that another process's loaded adapters are stale, which is how a
    # doctor request would quietly unload the work of the run that is in flight.
    for site_id in sorted(known - set(want)):
        registry.drop(site_id)
    for site_id in sorted(want):
        source = store.read_text(want[site_id])
        try:
            registry.load_text(site_id, source)
            out["loaded"].append(site_id)
        except AdapterRejected as e:
            out["refused"][site_id] = e.problems
    return out


def sync_to_vm(
    vm, db: DB, store: Store, adapter_dir: str | Path | None = None, registry: Registry = REGISTRY
) -> dict[str, Any] | None:
    """Push whatever the guest is missing or holding stale. Returns None when the VM is not configured.

    The digest compared is the digest of the source text, computed the same way on both sides, and the
    guest answers with what it has in memory after loading — not with what it was told.
    """
    if vm is None:
        return None
    want: dict[str, tuple[str, str]] = {}
    # The table decides what the guest should hold — not this process's registry. `install` loads into the
    # registry it happens to run in, so an adapter put in through the operator's own door (`python -m
    # app.adapters_runtime install`, the one the first deploy uses) or activated by a run in another
    # process was invisible here: the sync walked a registry that had never read the row, pushed nothing,
    # and every scrape came back "no adapter matches" until the service was restarted. Rule 36's three
    # places that have to agree are the store, the table and the directory; a fourth, the registry of
    # whichever process is syncing, must not be one of them.
    for row in repo.adapter_rows(db):
        site_id = str(row["site_id"])
        if str(row["state"]) != "active" or site_id in want:
            continue
        path = str(row["diff_path"] or "")
        if not path:
            continue
        try:
            source = store.read_text(path)
        except OSError as e:  # an active row with no object behind it is named, not skipped quietly
            db.event("adapter", f"{site_id} has no stored source at {path}: {e}", novel_id=None)
            continue
        if site_id not in registry:
            try:
                registry.load_text(site_id, source)
            except AdapterRejected as e:
                # Refused here and in the guest, and the guest is the one that matters; the event is so
                # the operator reads the reason instead of wondering why a row is active and unused.
                db.event("adapter", f"{site_id} refused at load, not pushed: {e.problems}", novel_id=None)
                continue
        want[site_id] = (source, sha256(source))
    try:
        health = vm.healthz()
    except Exception as e:  # an unreachable VM is reported by check_vm; here it means "nothing synced"
        db.event("adapter", f"sync skipped: {type(e).__name__} {getattr(e, 'reason', e)}", novel_id=None)
        return {"pushed": [], "error": str(getattr(e, "reason", e))}
    have = {str(k): str(v) for k, v in dict(health.get("adapter_digests") or {}).items()}
    pushed: list[str] = []
    for site_id, (source, digest) in want.items():
        if have.get(site_id) == digest:
            continue
        vm.push_adapter(site_id, source, digest)
        pushed.append(site_id)
    if pushed:
        db.event("adapter", f"pushed to the guest: {', '.join(pushed)}", novel_id=None)
    return {"pushed": pushed, "wanted": sorted(want), "guest_had": sorted(have)}


def _cli(argv: list[str] | None = None) -> int:
    """`python -m app.adapters_runtime install --site <id> --source <file> [--model <name>]`

    The way an adapter gets in by hand while the agent pipeline is what normally does it. It goes
    through exactly the same door - `install` checks the source, stores it, records it - because an
    operator path that skips the checks is how the checks stop meaning anything. `--quarantine <id>`
    is the other direction: take a site's adapter out of service without editing a database.
    """
    import argparse
    import json

    ap = argparse.ArgumentParser(prog="python -m app.adapters_runtime")
    ap.add_argument("command", choices=["install", "quarantine", "list"])
    ap.add_argument("--site", default="")
    ap.add_argument("--source", default="")
    ap.add_argument("--version", default="1.0.0")
    ap.add_argument("--model", default="")
    args = ap.parse_args(argv)

    cfg = Config.from_env()
    if not cfg.db_path or not cfg.store_root:
        print("ARMARIUM_DB and ARMARIUM_STORE are required: adapters live in the store, not in git")
        return 2
    db = DB.open(cfg.db_path)
    db.init()
    db.migrate()
    store = Store.open(cfg.store_root)

    if args.command == "list":
        for row in repo.adapter_rows(db):
            print(f"{row['site_id']}\t{row['adapter_version']}\t{row['state']}\t{row['source']}")
        return 0
    if args.command == "quarantine":
        if not args.site:
            print("--site is required")
            return 2
        quarantine(db, args.site, "operator request")
        print(f"{args.site} quarantined; the worker will drop it from the guest on its next pass")
        return 0
    if not args.site or not args.source:
        print("install needs --site and --source")
        return 2
    source = Path(args.source).read_text(encoding="utf-8")
    probe = Registry()
    try:
        adapter = probe.load_text(args.site, source)
    except AdapterRejected as e:
        print(json.dumps({"refused": e.site_id, "problems": e.problems}, indent=2))
        return 1
    out = install(
        db,
        store,
        site_id=args.site,
        source=source,
        version=args.version or adapter.adapter_version,
        hosts=tuple(adapter.hosts),
        model=args.model or None,
    )
    materialize(db, store, cfg.adapter_dir)
    print(json.dumps(out, indent=2))
    return 0


def digest_map(db: DB, store: Store, registry: Registry = REGISTRY) -> dict[str, str]:
    out: dict[str, str] = {}
    for site_id in registry:
        path = active(db, site_id)
        if path:
            out[site_id] = sha256(store.read_text(path))
    return out


if __name__ == "__main__":
    raise SystemExit(_cli())
