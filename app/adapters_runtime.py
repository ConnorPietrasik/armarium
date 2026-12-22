"""Adapters as app state: an object in the store, a row in the table, a file the guest agrees to."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from adapters.registry import (
    AdapterRejected,
    check_source,
    contract_from_source,
    declared,
    is_hosts,
    sha256,
    valid_site_id,
)
from app import repo, scrape_contract
from app.db import DB
from app.env import Config
from app.store import Store
from app.vm_client import VMError

GLOBAL_SCOPE = 0


def _host_names(hosts: Any) -> set[str]:
    if not isinstance(hosts, (tuple, list)):
        return set()
    return {str(h).lower().lstrip(".") for h in hosts if isinstance(h, str)}


def _source_problems(source: str) -> list[str]:
    """Both source lints, not the first one that bites: a draft with a bad import *and* a missing method
    is told about both, so one round of redrafting can answer both.
    """
    return check_source(source) + contract_from_source(source)


def directory(adapter_dir: str | Path | None = None) -> Path:
    """The shelf. One caller passing nothing gets the same directory every other caller passes.

    Nothing in this program reads the shelf back — `materialize` writes it, a quarantine clears it, and
    the guest reads its *own* directory. It exists so an operator on the box can read what is in service
    without unwrapping a store object, which is why `app/doctor_host.py` still insists a container can
    write it.
    """
    return Path(str(adapter_dir or Config.from_env().adapter_dir or "").strip() or "var/adapters")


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
    """Store and record one adapter source: the site's adapter from now on, and no other."""
    if not valid_site_id(site_id):
        raise AdapterRejected(site_id, [f"site_id {site_id!r} is not a lowercase identifier"])
    problems = _source_problems(source)
    if problems:
        raise AdapterRejected(site_id, problems)
    if not is_hosts(hosts):
        raise AdapterRejected(site_id, ["hosts must be a sequence of non-empty strings"])
    # Every door is the gate, not only the CLI's: a row that contradicts the draft it names is refused
    # here rather than surfacing as a dispatch failure once the guest holds it.
    said = declared(source)
    declares = str(said.get("site_id") or "")
    if declares and declares != site_id:
        raise AdapterRejected(site_id, [f"the draft declares site_id {declares!r}, not {site_id!r}"])
    if "hosts" in said and not is_hosts(said["hosts"]):
        raise AdapterRejected(site_id, [f"the draft declares hosts {said['hosts']!r}, which are not names"])
    # Refused only on *total* disagreement, because `declared` reads a literal and the adapter may build
    # its hosts at import time (`HOSTS.append(...)`, a comprehension, a constant defined twice): then the
    # static reading is a strict subset of the real one and refusing on a missing host would kill a draft
    # the guest already loaded and the reviewer already accepted. What this catches is the row that names
    # a site the draft has nothing to do with, which is a lie either way it is read.
    said_hosts, claimed_hosts = _host_names(said.get("hosts")), _host_names(hosts)
    if said_hosts and claimed_hosts and not any(h == d or h.endswith("." + d) for h in claimed_hosts for d in said_hosts):
        raise AdapterRejected(
            site_id,
            [f"this row claims {sorted(claimed_hosts)}, none of which the draft reads: {sorted(said_hosts)}"],
        )
    digest, path = store.put_text("adapters", GLOBAL_SCOPE, source, ext="py")
    row_id, replaced = repo.record_adapter(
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
    # The store is content-addressed: an identical source under another site is the same object.
    if replaced and replaced != path and not repo.adapter_path_held(db, replaced):
        store.forget(replaced)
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


def quarantine(db: DB, site_id: str, reason: str) -> dict[str, Any]:
    """Take the site's adapter out of service.

    The guest is never told to forget it: it keeps the copy it was last pushed, so the table is what
    stops the work. The source stays in the store — reading it, and reinstalling it, is the way back.
    """
    site_id = repo.site_id_of(site_id) or site_id
    row = repo.adapter_row(db, site_id)
    changed = repo.set_adapter_state(db, site_id, "quarantined")
    db.event(
        "adapter",
        f"{site_id} quarantined: {reason}" + ("" if changed else " (was already out of service)"),
        novel_id=None,
    )
    return {
        "site_id": site_id,
        "state": "quarantined",
        "changed": int(changed),
        "version": str(row["adapter_version"]) if row else None,
    }


def materialize(db: DB, store: Store, adapter_dir: str | Path | None = None, *, write: bool = True) -> dict[str, Any]:
    """Write every active adapter into the shelf directory, without loading any of them.

    Loading is the guest's act alone, so this takes no registry: the honest report is what is on disk
    and what the source lints think of it. See `directory` for who reads the shelf.
    """
    out = {"written": [], "refused": {}}
    target = directory(adapter_dir)
    if write:
        target.mkdir(parents=True, exist_ok=True)
    for row in repo.adapter_rows(db):
        site_id, path = str(row["site_id"]), str(row["diff_path"] or "")
        if str(row["state"]) != "active" or not path:
            continue
        try:
            source = store.read_text(path)
        except OSError as e:
            # One row pointing at nothing is this site's finding to make, not the registry's to die on.
            db.event("adapter", f"{site_id} has no stored source at {path}: {e}", novel_id=None)
            continue
        problems = _source_problems(source)
        if problems:
            # Reported, not raised: one unreadable draft must not keep the rest of the shelf from being
            # written, and the guest re-checks on arrival anyway.
            out["refused"][site_id] = problems
            continue
        if write:
            (target / f"{site_id}.py").write_text(source, encoding="utf-8")
        out["written"].append(site_id)
    if write:
        # The shelf is this program's to edit, and only what it wrote is its to remove: a file goes when a
        # site the table has taken out of service still has that exact source in the store, so a hand-
        # written file that happens to share a name survives. An *active* row whose source cannot be read
        # keeps the copy that is there, because losing it would lose the only one.
        closed = {str(row["site_id"]): str(row["diff_path"] or "") for row in repo.adapter_rows(db) if str(row["state"]) != "active"}
        for site_id, path in closed.items():
            if not path:
                continue
            try:
                kept = store.read_text(path)
            except OSError:
                continue
            stale = target / f"{site_id}.py"
            try:
                if stale.read_text(encoding="utf-8") == kept:
                    stale.unlink(missing_ok=True)
            except OSError:
                continue
    return out


def wanted(db: DB, store: Store) -> dict[str, tuple[str, str]]:
    """Every adapter in service and its bytes: what the guest should be holding."""
    out: dict[str, tuple[str, str]] = {}
    for row in repo.adapter_rows(db):
        site_id = str(row["site_id"])
        if str(row["state"]) != "active":
            continue
        path = str(row["diff_path"] or "")
        if not path:
            continue
        try:
            source = store.read_text(path)
        except OSError as e:
            db.event("adapter", f"{site_id} has no stored source at {path}: {e}", novel_id=None)
            continue
        out[site_id] = (source, sha256(source))
    return out


def digest_map(db: DB, store: Store) -> dict[str, str]:
    """The digests `deploy/sync.sh` compares with what the guest reports holding."""
    return {site: digest for site, (_, digest) in wanted(db, store).items()}


# site -> (the digest the guest refused, the boot it refused it under), so those bytes are not pushed
# again every loop and the refusal is one event and not one per loop. The loops run on their own
# threads, so this is not one thread's scratch pad.
#
# A refusal is about the bytes *and* about the box that gave it. A rebuild wipes the guest's directory
# and may ship a loader that accepts what the last one refused, so the whole memory is dropped the
# moment healthz names a different boot: otherwise a fresh guest is never asked again and the site
# waits forever on a push nobody attempts.
_refused: dict[str, tuple[str, str]] = {}
_refused_lock = threading.Lock()


def _refused_digest(site_id: str, boot: str) -> str:
    with _refused_lock:
        got = _refused.get(site_id)
        return got[0] if got and got[1] == boot else ""


def _remember_refusal(site_id: str, digest: str, boot: str) -> None:
    with _refused_lock:
        _refused[site_id] = (digest, boot)


def _forget_refusal(site_id: str) -> None:
    with _refused_lock:
        _refused.pop(site_id, None)


def clear_refusals() -> None:
    """Forget every refusal this process remembers.

    Process-local, so it is not an operator's door: the loops hold their own copy, and restarting the
    worker is what clears theirs. The suite calls it between tests so one test's refused digest is not
    the next test's reason to skip a push.
    """
    with _refused_lock:
        _refused.clear()


def sync_to_vm(vm, db: DB, store: Store) -> dict[str, Any] | None:
    """Push whatever the guest is missing or holding stale. Returns None when the VM is not configured.

    The app pushes bytes and never loads them: the guest is the one that decides whether a draft runs,
    and `apply_adapter` there re-checks the source and the digest before it loads anything.
    """
    if vm is None:
        return None
    ready = wanted(db, store)
    try:
        health = vm.healthz()
    except Exception as e:
        db.event("adapter", f"sync skipped: {type(e).__name__} {getattr(e, 'reason', e)}", novel_id=None)
        return {"pushed": [], "error": str(getattr(e, "reason", e))}
    boot = str(health.get("boot") or "?")
    have = {str(k): str(v) for k, v in dict(health.get("adapter_digests") or {}).items()}
    with _refused_lock:
        if any(recorded != boot for _, recorded in _refused.values()):
            _refused.clear()
    pushed: list[str] = []
    failed: list[str] = []
    for site_id, (source, digest) in ready.items():
        if have.get(site_id) == digest or _refused_digest(site_id, boot) == digest:
            continue
        try:
            vm.push_adapter(site_id, source, digest)
        except VMError as e:
            # One draft the guest refuses must not keep the rest of the shelf from arriving, and its own
            # bytes are not worth sending twice. Anything else is the guest not answering, which is not a
            # verdict on the draft: it is retried next loop, and reported once for the whole sync rather
            # than once per site per loop.
            if e.status == scrape_contract.GUEST_REFUSED_S:
                _remember_refusal(site_id, digest, boot)
                db.event("adapter", f"{site_id} refused by the guest, not pushed: {e.reason}", novel_id=None)
            else:
                failed.append(f"{site_id}: {e.reason}")
            continue
        _forget_refusal(site_id)
        pushed.append(site_id)
    with _refused_lock:
        for gone in set(_refused) - set(ready):
            _refused.pop(gone, None)
    if failed:
        db.event("adapter", f"not pushed to the guest: {'; '.join(failed)}", novel_id=None)
    if pushed:
        db.event("adapter", f"pushed to the guest: {', '.join(pushed)}", novel_id=None)
    return {"pushed": pushed, "wanted": sorted(ready), "guest_had": sorted(have), "failed": failed}


def _cli(argv: list[str] | None = None) -> int:
    """`python -m app.adapters_runtime install --site <id> --source <file> [--model <name>]`"""
    import argparse
    import json

    ap = argparse.ArgumentParser(prog="python -m app.adapters_runtime")
    ap.add_argument("command", choices=["install", "quarantine", "list"])
    ap.add_argument("--site", default="")
    ap.add_argument("--source", default="")
    ap.add_argument("--version", default="")
    ap.add_argument("--model", default="")
    args = ap.parse_args(argv)

    cfg = Config.from_env()
    if not cfg.db_path or not cfg.store_root:
        print("ARMARIUM_DB and ARMARIUM_STORE are required: adapters live in the store, not in git")
        return 2
    db = DB.open(cfg.db_path)
    db.init()
    store = Store.open(cfg.store_root)

    if args.command == "list":
        for row in repo.adapter_rows(db):
            print(f"{row['site_id']}\t{row['adapter_version']}\t{row['state']}\t{row['source']}")
        return 0
    if args.command == "quarantine":
        if not args.site:
            print("--site is required")
            return 2
        out = quarantine(db, args.site, "operator request")
        if out["version"] is None:
            print(f"{args.site} has no adapter installed")
            return 1
        if not out["changed"]:
            print(f"{args.site}@{out['version']} was already out of service")
            return 0
        materialize(db, store, cfg.adapter_dir)
        print(f"{args.site} quarantined; nothing is dispatched for it until an adapter is installed for it again")
        return 0
    if not args.site or not args.source:
        print("install needs --site and --source")
        return 2
    source = Path(args.source).read_text(encoding="utf-8")
    # What the draft says about itself, read without running it: this door is on the app, and the app
    # does not execute adapters. install() is the gate for the source itself.
    said = declared(source)
    said_hosts = said.get("hosts")
    try:
        out = install(
            db,
            store,
            site_id=args.site,
            source=source,
            version=args.version or str(said.get("adapter_version") or "1.0.0"),
            hosts=tuple(said_hosts) if is_hosts(said_hosts) else (),
            model=args.model or None,
        )
    except AdapterRejected as e:
        print(json.dumps({"refused": e.site_id, "problems": e.problems}, indent=2))
        return 1
    materialize(db, store, cfg.adapter_dir)
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
