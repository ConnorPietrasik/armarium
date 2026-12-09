"""The operator's library command: the files are the truth, this proves the cache agrees.

`library_index` is a cache rebuilt from `cast/*.md`, and the reason it may be a cache at all is
that the files hold the decisions (`locked:`, the human's prose) while the table holds the lookups
and the counters. When the two disagree — a hand-edited file, a crash between a write and its sync,
a library copied in from another machine — this is the command that puts the cache back, and the
report is written to say what it refused as well as what it wrote.

    python -m app.library.reconcile --all
    python -m app.library.reconcile --novel 3

The old `export`/`--import` directions of this module moved names between the retired glossary table
and these files. That bridge is `python -m app.library.migrate` now; nothing here reads a table that
the schema no longer creates.
"""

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
    """Rebuild one novel's index from its files, and report what could not be read.

    Idempotent by construction: `index.rebuild()` reads every entry and rewrites the rows, so
    running it twice reports the same numbers and changes nothing the second time. A file that
    cannot be parsed is listed, never skipped silently — an invisible name is how a novel loses
    consistency, and the operator has to be able to see that it happened.
    """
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
    # `.env` is loaded here and not in main(), and the difference is a rule: a function a test can
    # call must not reach for a file in whatever the working directory happens to be. An earlier
    # version of this CLI called `apply_env_file()` inside main(), so a unit test that deleted
    # ARMARIUM_DB to prove the refusal got the developer's own database instead and rebuilt it.
    apply_env_file()
    raise SystemExit(main())
