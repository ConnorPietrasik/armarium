"""The operator's library command: the files are the truth, this proves the cache agrees."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Iterator

from app import repo
from app.db import DB
from app.env import Config, apply_env_file
from app.library import index as lib_index
from app.library.layout import Library, for_novel


def libraries_for(db: DB, cfg: Config, novel_id: int | None = None) -> Iterator[tuple[object, Library]]:
    """Each novel with its library directory created and its path recorded."""
    if novel_id is None:
        rows = list(db.conn.execute("select * from novels order by id"))
    else:
        row = db.conn.execute("select * from novels where id = ?", (novel_id,)).fetchone()
        if row is None:
            raise SystemExit(f"no novel {novel_id}")
        rows = [row]
    for row in rows:
        lib = for_novel(cfg, int(row["id"]), title=row["title"] or "", recorded=row["library_path"] or "")
        lib.ensure()
        if (row["library_path"] or "") != str(lib.root):
            repo.set_novel_library(db, int(row["id"]), str(lib.root))
        yield row, lib


def rebuild_novel(db: DB, lib: Library) -> dict:
    """Rebuild one novel's index from its files, and report what could not be read."""
    rebuilt = lib_index.rebuild(db, lib.novel_id, lib)
    return {
        "novel_id": lib.novel_id,
        "path": str(lib.root),
        "entries": rebuilt["entries"],
        "broken": rebuilt["broken"],
        "stale_removed": rebuilt["stale_removed"],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.library.reconcile")
    ap.add_argument("--novel", type=int, help="one novel id (default: every novel)")
    ap.add_argument("--all", action="store_true", help="every novel (the default)")
    args = ap.parse_args(argv)
    cfg = Config.from_env()
    if not cfg.db_path:
        print("ARMARIUM_DB is not set: the library belongs beside the store it describes", file=sys.stderr)
        return 2
    db = DB.open(cfg.db_path)
    seen = bad = 0
    for _novel, lib in libraries_for(db, cfg, args.novel):
        seen += 1
        out = rebuild_novel(db, lib)
        bad += len(out["broken"])
        print(f"  novel {out['novel_id']}: {out['entries']} entries → {out['path']}")
        for line in out["broken"]:
            print(f"    unreadable: {line}", file=sys.stderr)
        for term in out["stale_removed"]:
            print(f"    stale row dropped: {term}", flush=True)
    if not seen:
        print("no novels in this database", file=sys.stderr)
        return 1
    print(
        f"--- {'files disagree with the cache: see above' if bad else 'library cache agrees with the files'}"
    )
    return 1 if bad else 0


if __name__ == "__main__":
    apply_env_file()
    raise SystemExit(main())
