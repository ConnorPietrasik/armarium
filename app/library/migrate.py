"""One-time bridge from the retired glossary table to the library, then the door behind it.

The names used to live in a SQLite table and be dumped whole into every prompt. They live in
`cast/*.md` now (DESIGN-LIBRARY.md), and `library_index` is a cache rebuilt from those files. The
fresh schema has no `glossary` table at all; a database that predates the change still has one and
still has rows in it, and throwing those rows away without reading them is how a novel ends up with
two English names for one sect the day somebody decided to be tidy.

So the sequence is deliberate and it is not automatic:

    python -m app.library.migrate              # what is in the table, and what is already in files
    python -m app.library.migrate --import     # write the missing names into cast/*.md
    python -m app.library.migrate --retire     # drop the table, once nothing needs it

`--retire` refuses to drop anything while a novel still has table rows that no cast file owns. That
refusal is the point of the file: a migration that "just works" on the machine it was written on is
how a name decided in October disappears in December.
"""

from __future__ import annotations

import argparse
import json
import sqlite3

from app.db import DB
from app.env import Config, apply_env_file
from app.library import index as lib_index
from app.library.entries import Entry, slug_of
from app.library.entries import write as write_entry
from app.library.layout import for_novel
from app.library.reconcile import libraries_for

#: what the completion path left behind. The fresh schema does not create these; a dev database may.
RETIRED_TABLES = ("glossary", "pronoun_evidence", "synopses")
RETIRED_COLUMNS = (("translations", "glossary_version"),)


def _table_exists(db: DB, name: str) -> bool:
    return (
        db.conn.execute("select 1 from sqlite_master where type = 'table' and name = ?", (name,)).fetchone()
        is not None
    )


def pending(db: DB) -> dict[int, int]:
    """novel id -> rows still sitting in the retired glossary table. Empty when it is gone."""
    if not _table_exists(db, "glossary"):
        return {}
    rows = db.conn.execute("select novel_id, count(*) n from glossary group by novel_id")
    return {int(r["novel_id"]): int(r["n"]) for r in rows}


def outstanding(db: DB, cfg: Config) -> dict[int, list[str]]:
    """novel id -> the terms in the table that no cast file owns yet.

    This, not `pending()`, is what `--retire` is allowed to check. A table full of rows that have
    all been written into files is empty of risk; a table with one name nobody owns is not. Reading
    ownership means reading the index, and the index is a cache, so it is rebuilt from the files
    first — the same call every dispatch makes, and the reason this cannot be fooled by a card a
    human wrote five minutes ago.
    """
    if not _table_exists(db, "glossary"):
        return {}
    out: dict[int, list[str]] = {}
    for novel_id, root, title in _libraries(db, cfg):
        rows = db.conn.execute("select term from glossary where novel_id = ?", (novel_id,)).fetchall()
        if not rows:
            continue
        lib = for_novel(cfg, novel_id, title=title, recorded=root)
        lib.ensure()
        lib_index.rebuild(db, novel_id, lib)
        mine = sorted(
            term for term in (str(r["term"]) for r in rows) if not lib.entry_path(slug_of(term)).exists()
        )
        if mine:
            out[novel_id] = mine
    return out


def _libraries(db: DB, cfg: Config) -> list[tuple[int, str, str]]:
    return [
        (int(r["id"]), r["library_path"] or "", r["title"] or "")
        for r in db.conn.execute("select id, library_path, title from novels order by id")
    ]


def _entry_of(row: sqlite3.Row) -> Entry:
    """One glossary row as a cast entry.

    `locked` is carried across: a row the operator marked as their decision was a decision, and the
    file that inherits it starts decided rather than open to the next model's opinion.
    """
    return Entry(
        term=str(row["term"]),
        target=str(row["target"] or ""),
        aliases=tuple(json.loads(row["aliases_json"] or "[]")),
        gender=str(row["gender"] or "unknown"),
        role=str(row["role"] or ""),
        body=str(row["notes"] or ""),
        locked=("target", "aliases", "gender", "role") if row["locked"] else (),
    )


def import_novel(db: DB, lib) -> dict:
    """Write the table's names for one novel into `cast/*.md`, and never overwrite a file.

    A name another entry already owns is reported and skipped: 青云门 is an alias on 青云宗.md, never a
    second file, because two files means two English names for one sect in the book.
    """
    if not _table_exists(db, "glossary"):
        return {"created": 0, "kept": 0, "conflicts": [], "novel_id": lib.novel_id}
    lib_index.rebuild(db, lib.novel_id, lib)
    created = kept = 0
    conflicts: list[str] = []
    for row in db.conn.execute("select * from glossary where novel_id = ? order by term", (lib.novel_id,)):
        entry = _entry_of(row)
        path = lib.entry_path(entry.slug)
        if path.exists():
            kept += 1
            continue
        taken = lib_index.claims(db, lib.novel_id, entry.names, except_slug=entry.slug)
        if taken:
            name, slug = sorted(taken.items())[0]
            conflicts.append(f"{entry.slug}: {name} already belongs to {slug}.md; not created")
            continue
        digest = write_entry(path, entry)
        lib_index.sync(db, lib.novel_id, entry, digest=digest, path=path)
        created += 1
    return {"created": created, "kept": kept, "conflicts": conflicts, "novel_id": lib.novel_id}


def retire(db: DB, cfg: Config) -> dict:
    """Drop the retired tables. Refuses while any of them still holds a row nothing owns.

    Destructive and says so: the call is the operator's, at a shell, after `--import`.
    """
    held = outstanding(db, cfg)
    if held:
        return {
            "ok": False,
            "reason": "the glossary table still holds names no cast file owns: "
            + ", ".join(f"novel {nid} ({', '.join(terms[:3])})" for nid, terms in sorted(held.items()))
            + "; run this with --import first, so every name has a card",
        }
    for _table, column in RETIRED_COLUMNS:
        if not _table_exists(db, "translations"):
            continue
        have = {r["name"] for r in db.conn.execute("pragma table_info(translations)")}
        if column in have:
            db.write(f"alter table translations drop column {column}")
    dropped = []
    with db.write_transaction():
        for table in RETIRED_TABLES:
            if _table_exists(db, table):
                # no FK clause needed: every row is gone (the check above), and the children of
                # these tables were cascade-deleted with them or never existed
                db.conn.execute(f"drop table if exists {table}")
                dropped.append(table)
    db.event("library", f"retired the completion path's tables: {', '.join(dropped) or 'nothing to drop'}")
    return {"ok": True, "dropped": dropped, "path": str(cfg.db_path)}


def report(cfg: Config, *, do_import: bool = False) -> int:
    db = DB.open(cfg.db_path)
    if not _table_exists(db, "glossary"):
        print("nothing to migrate: this database has no glossary table")
        return 0
    rows = pending(db)
    if not rows:
        print("the glossary table is empty; `--retire` can drop it and the columns with it")
        return 0
    for _novel, lib in libraries_for(db, cfg):
        got = (
            import_novel(db, lib)
            if do_import
            else {"novel_id": lib.novel_id, "pending": rows.get(lib.novel_id, 0)}
        )
        print(f"  novel {lib.novel_id} → {lib.root}: {got}")
    left = pending(db)
    print(f"--- {'imported' if do_import else 'would import'}: {left or 'nothing left in the table'}")
    if do_import:
        print("now: `python -m app.library.migrate --retire` drops the table once nothing needs it")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.library.migrate")
    ap.add_argument("--import", dest="do_import", action="store_true", help="table → cast/*.md")
    ap.add_argument("--retire", action="store_true", help="drop the retired tables (destructive)")
    args = ap.parse_args(argv)
    cfg = Config.from_env()
    if not cfg.db_path:
        print("ARMARIUM_DB is not set", flush=True)
        return 2
    if args.retire:
        out = retire(db=DB.open(cfg.db_path), cfg=cfg)
        print(out, flush=True)
        return 0 if out.get("ok") else 1
    return report(cfg, do_import=args.do_import)


if __name__ == "__main__":
    # `.env` is loaded here and not in main(), and the difference is a rule: a function a test can
    # call must not reach for a file in whatever the working directory happens to be. An earlier
    # version of this CLI called `apply_env_file()` inside main(), so a unit test that deleted
    # ARMARIUM_DB to prove the refusal got the developer's own database instead and rebuilt it.
    apply_env_file()
    raise SystemExit(main())
