"""Move the cast from the glossary table into files, and back, until the table goes away.

Step 1 of the library design: the cast becomes files *without* breaking the pipeline that still
reads the table. Export is idempotent — running it twice in a row changes nothing the second
time — and it never overwrites a human's prose or a decided field: knowledge accumulates into a
file, it does not get replaced by whatever the model proposed last. A field the file has decided
and the table disagrees with is reported in `conflicts` and the file wins, because otherwise a
lock could be laundered by writing the new spelling into the table and running this.

    python -m app.library.export --all
    python -m app.library.export --novel 3
    python -m app.library.export --all --import      # files back into the table
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterator
from dataclasses import replace

from app import repo
from app.db import DB
from app.env import Config
from app.library import index as lib_index
from app.library.entries import (
    DEFAULT_KIND,
    Entry,
    EntryError,
    has_human_prose,
    keep_locked,
    merge_fields,
    patch,
    read,
    sha256,
    to_text,
    write,
)
from app.library.layout import Library, for_novel


def entry_of(row) -> Entry:
    """A glossary row as an entry. The table's evidence columns become prose a human can read,
    because an entry that says `gender: female` without saying *why* is not worth locking."""
    aliases: tuple[str, ...] = ()
    try:
        aliases = tuple(str(a) for a in json.loads(row["aliases_json"] or "[]") if str(a).strip())
    except TypeError, ValueError:
        aliases = ()
    notes = str(row["notes"] or "").strip()
    evidence = row["gender_evidence_chapter"]
    # The table's notes become `## who`, the section the librarian owns. Why the gender was decided
    # and who set it become `## note`, which no agent may write: provenance is not theirs to edit.
    body = ["## who", notes] if notes else []
    provenance = []
    if evidence:
        provenance.append(f"Gender evidence: chapter {int(evidence)}.")
    if str(row["source"] or "") == "user":
        provenance.append("Set by the operator: the pipeline must not change it.")
    if provenance:
        body += ["", "## note", "\n".join(provenance)]
    # The old table had no kind, but it did have a gender, and only a person has one: a row that
    # says "female" is a character, and everything else is a sect, a technique, a mountain.
    kind = "person" if str(row["gender"] or "") in ("male", "female", "neutral") else DEFAULT_KIND
    return Entry(
        term=str(row["term"]),
        kind=kind,
        target=str(row["target"] or ""),
        aliases=aliases,
        gender=str(row["gender"] or "unknown"),
        role=str(row["role"] or ""),
        locked=bool(row["locked"]),
        first_seen=int(evidence) if evidence else None,
        body="\n".join(body),
    )


def body_of(entry: Entry) -> str:
    """The reverse: the file's prose as the table's notes field, so the round trip loses nothing
    the old pipeline reads."""
    return str(entry.body or "").strip()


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


def sync_from_table(db: DB, lib: Library) -> dict:
    """Bring the cast files level with what the name table knows, without overriding a decision.

    The table is on the deletion list, but while it exists a name in it and not in `cast/` cannot
    travel with a job: `index.md` lists what the index mirrors from the files, and a translator told
    to read `cast/<slug>.md` about a name that has no file learns nothing about that name.

    What counts as stable is the operator's, not this function's: an entry is frozen only by a lock
    on a field or by prose a human wrote (`## note`, the preamble, a heading no agent owns). Every-
    thing else is current knowledge and gets updated, because a file nobody may correct is how an
    early mistake gets cemented and how the ambiguity ledger turns into a pile nobody reads.

    `export_novel` is a different caller: an operator at a shell, merging with `force=True` and
    entitled to overwrite a field this function would leave alone. The write here goes through the
    same `patch()` *without* force, so a lock that appears between the read and the write is
    honoured rather than laundered, and the word budget still applies.
    """
    created = updated = protected = 0
    conflicts: list[str] = []
    broken: list[str] = []
    for row in repo.glossary_rows(db, lib.novel_id):
        entry = entry_of(row)
        path = lib.entry_path(entry.slug)
        if not path.exists():
            taken = lib_index.claims(db, lib.novel_id, entry.names, except_slug=entry.slug)
            if taken:
                name, slug = sorted(taken.items())[0]
                conflicts.append(f"{entry.slug}: {name} already belongs to {slug}.md; not created")
                continue
            try:
                digest = write(path, entry)
            except OSError as e:
                broken.append(f"{path.name}: {e}")
                continue
            lib_index.sync(db, lib.novel_id, entry, digest=digest, path=path)
            created += 1
            continue
        try:
            old, digest = read(path)
        except (OSError, ValueError) as e:
            broken.append(f"{path.name}: {e}")
            continue
        if old.locked:
            protected += 1  # a field the operator decided; the table does not get to argue
            continue
        merged, clash = keep_locked(old, merge_fields(old, entry))
        conflicts += [f"{path.name}: {c}" for c in clash]
        if has_human_prose(old):
            # A human wrote something in this file. Their prose is theirs; the fields still refresh.
            merged = replace(merged, body=old.body)
        if to_text(merged) == to_text(old):
            continue
        try:
            patch(path, expect=digest, entry=merged)
        except (EntryError, OSError, ValueError) as e:
            protected += 1
            broken.append(f"{path.name}: {e}")
            continue
        lib_index.sync(db, lib.novel_id, merged, digest=sha256(to_text(merged)), path=path)
        updated += 1
    return {
        "created": created,
        "updated": updated,
        "protected": protected,
        "conflicts": conflicts,
        "broken": broken,
        "path": str(lib.root),
    }


def export_novel(db: DB, lib: Library) -> dict:
    """Files from the table.

    A locked entry is not skipped — that would throw away the aliases and the prose the table
    legitimately learned, and leave the entry frozen for no reason. It is merged, and then
    `keep_locked` puts the decided fields back the way the file had them and reports the
    disagreement in `conflicts`, which the CLI prints: a table and a file that disagree about a
    name or a gender is something the operator should see, not a detail to swallow.
    """
    created = updated = unchanged = 0
    decided: list[str] = []
    conflicts: list[str] = []
    broken: list[str] = []
    for row in repo.glossary_rows(db, lib.novel_id):
        new = entry_of(row)
        path = lib.entry_path(new.slug)
        if not path.exists():
            taken = lib_index.claims(db, lib.novel_id, new.names, except_slug=new.slug)
            if taken:
                name, slug = sorted(taken.items())[0]
                conflicts.append(f"{new.slug}: {name} already belongs to {slug}.md; not created")
                continue
            write(path, new)
            created += 1
            continue
        try:
            old, digest = read(path)
        except (OSError, ValueError) as e:
            broken.append(f"{path.name}: {e}")
            continue
        merged, clash = keep_locked(old, merge_fields(old, new))
        conflicts += clash
        if clash:
            decided.append(old.slug)
        if to_text(merged) == to_text(old):
            unchanged += 1
            lib_index.sync(db, lib.novel_id, old, digest=digest, path=path)
            continue
        # force: this is an operator command, typed by a human at a shell
        patch(path, expect=digest, entry=merged, force=True)
        updated += 1
    rebuilt = lib_index.rebuild(db, lib.novel_id, lib)
    return {
        "path": str(lib.root),
        "created": created,
        "updated": updated,
        "unchanged": unchanged,
        "decided": sorted(set(decided)),
        "conflicts": conflicts,
        "broken": broken,
        "entries": rebuilt["entries"],
    }


def import_novel(db: DB, lib: Library) -> dict:
    """Files into the table, for as long as the old pipeline reads it. A locked entry is written
    with `source: user`: the operator's decision, which the pipeline may read and must not
    overwrite."""
    found, broken = lib.read_all()
    made = 0
    for _path, entry, _digest in found:
        repo.upsert_glossary(
            db,
            lib.novel_id,
            entry.term,
            target=entry.target or None,
            aliases=list(entry.aliases),
            gender=entry.gender,
            role=entry.role or None,
            notes=body_of(entry) or None,
            locked=bool(entry.locked),
            source="user" if entry.locked else "auto",
        )
        made += 1
    return {"imported": made, "entries": len(found), "broken": broken}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.library.export")
    ap.add_argument("--novel", type=int, help="one novel id (default: every novel)")
    ap.add_argument("--all", action="store_true", help="every novel (the default)")
    ap.add_argument("--import", dest="do_import", action="store_true", help="files → table instead")
    args = ap.parse_args(argv)

    cfg = Config.from_env()
    missing = cfg.missing_for_run()
    if missing:
        print("refusing: " + ", ".join(missing) + " must be set", file=sys.stderr)
        return 2
    db = DB.open(cfg.db_path)
    total = {"files": 0, "novels": 0}
    for row, lib in libraries_for(db, cfg, args.novel):
        if args.do_import:
            out = import_novel(db, lib)
            print(f"novel {row['id']} {row['title'] or ''}: {out['imported']} row(s) from {lib.root}")
        else:
            out = export_novel(db, lib)
            total["files"] += out["created"] + out["updated"]
            for note in out["broken"]:
                print(f"novel {row['id']}: unreadable {note}", file=sys.stderr)
            for note in out["conflicts"]:
                print(f"novel {row['id']}: conflict kept the file — {note}", file=sys.stderr)
            print(
                f"novel {row['id']} {row['title'] or ''}: {out['created']} created, "
                f"{out['updated']} updated, {out['unchanged']} unchanged, "
                f"{len(out['decided'])} kept as decided, {len(out['conflicts'])} conflict(s) "
                f"in {out['path']}"
            )
        total["novels"] += 1
    if not total["novels"]:
        print("no novels in the database", file=sys.stderr)
        return 1
    return 0


# The tests call this by name; the module is also runnable as `python -m app.library.export`.
export_main = main


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
