"""Deleting a novel. The one act in this system that destroys stored bytes, so it is one module."""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path

from app import repo
from app.db import DB
from app.library.layout import at as library_at
from app.store import Store


class PurgeError(Exception):
    """Why this novel cannot be purged *right now*, in words the operator can act on."""

    def __init__(self, message: str, *, status: int = 409) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


@dataclass(frozen=True)
class PurgeResult:
    novel_id: int
    title: str
    bytes: int
    files: int
    chapters: int
    by_kind: dict[str, int]
    library_files: int
    library_path: str
    runs: int
    events: int

    def as_dict(self) -> dict:
        return {
            "ok": True,
            "novel_id": self.novel_id,
            "title": self.title,
            "bytes": self.bytes,
            "mb": round(self.bytes / 1024**2, 1),
            "files": self.files,
            "by_kind": self.by_kind,
            "chapters": self.chapters,
            "agent_runs": self.runs,
            "library_files": self.library_files,
            "library_path": self.library_path,
            "events": self.events,
            "kept": [
                "the site's adapter (site knowledge, used by every novel on that host)",
                "the site's politeness ledger (an ask that happened is a fact about the site)",
                "the guest's copy of both, until its next sync",
            ],
        }


def space(db: DB, store: Store, novel_id: int, *, library_base: Path | str = "") -> dict:
    """What purging this novel would reclaim, for a confirmation dialog that has to mean something."""
    novel = repo.get_novel(db, novel_id)
    if novel is None:
        raise PurgeError("no such novel", status=404)
    space = store.novel_space(novel_id)
    lib = _library_dir(novel, novel_id, library_base)
    lib_bytes = lib_files = 0
    if lib is not None and lib.is_dir():
        for f in lib.rglob("*"):
            if f.is_file():
                lib_files += 1
                lib_bytes += f.stat().st_size
    return {
        "novel_id": novel_id,
        "archived": int(novel["archived"] or 0),
        "bytes": space["bytes"] + lib_bytes,
        "mb": round((space["bytes"] + lib_bytes) / 1024**2, 1),
        "store_files": space["files"],
        "store_bytes": space["bytes"],
        "by_kind": space["by_kind"],
        "library_files": lib_files,
        "library_bytes": lib_bytes,
        "chapters": int(
            db.conn.execute(
                "select count(*) from chapters where novel_id = ?", (novel_id,)
            ).fetchone()[0]
        ),
    }


def _library_dir(novel, novel_id: int, library_base: Path | str) -> Path | None:
    """The novel's own library directory, or None."""
    if not str(library_base or "").strip():
        return None
    base = Path(library_base).expanduser().resolve()
    try:
        recorded = novel["library_path"] or ""
    except IndexError:
        recorded = ""
    lib = library_at(base, novel_id, title=novel["title"] or "", recorded=recorded)
    root = lib.root.resolve()
    if root.parent != base or not root.name.startswith(f"{int(novel_id)}-"):
        return None
    return root if root != base else None


def purge_novel(
    db: DB, store: Store, novel_id: int, *, library_base: Path | str = ""
) -> PurgeResult:
    novel = repo.get_novel(db, novel_id)
    if novel is None:
        raise PurgeError("no such novel", status=404)
    if not novel["archived"]:
        raise PurgeError(
            f"novel {novel_id} is on the shelf: archive it first. Archiving stops the work and hides the "
            "book; purging is the separate act that deletes what it left on disk."
        )

    claimed = int(
        db.conn.execute(
            "select count(*) from jobs where novel_id = ? and state = 'claimed'", (novel_id,)
        ).fetchone()[0]
    )
    dispatched = int(
        db.conn.execute(
            "select count(*) from agent_runs where novel_id = ? and state = 'dispatched'", (novel_id,)
        ).fetchone()[0]
    )
    if claimed or dispatched:
        raise PurgeError(
            f"novel {novel_id} still has work in flight ({claimed} claimed job(s), {dispatched} agent "
            "run(s) awaiting an answer): purge refuses rather than delete rows a worker is about to write "
            "into. Wait for the chapter, or restart the worker to hand its claims back."
        )

    title = novel["title"] or ""
    chapters = int(
        db.conn.execute("select count(*) from chapters where novel_id = ?", (novel_id,)).fetchone()[0]
    )
    runs = int(
        db.conn.execute("select count(*) from agent_runs where novel_id = ?", (novel_id,)).fetchone()[0]
    )
    events = int(
        db.conn.execute("select count(*) from events where novel_id = ?", (novel_id,)).fetchone()[0]
    )

    space = store.novel_space(novel_id)
    lib = _library_dir(novel, novel_id, library_base)
    library_files = lib_bytes = 0
    lib_path_str = ""
    if lib is not None and lib.is_dir():
        lib_path_str = str(lib)
        lib_files = [f for f in lib.rglob("*") if f.is_file()]
        library_files = len(lib_files)
        lib_bytes = sum(f.stat().st_size for f in lib_files)

    db.write("delete from agent_runs where novel_id = ?", (novel_id,))
    db.write("delete from novels where id = ?", (novel_id,))

    store.purge_novel(novel_id)
    if lib is not None and lib.is_dir():
        shutil.rmtree(lib)

    reclaimed = space["bytes"] + lib_bytes
    db.event(
        "purge",
        f"purged novel {novel_id} ({title[:60] or 'untitled'}): {chapters} chapter(s), "
        f"{space['files']} object(s) + {library_files} library file(s), "
        f"{round(reclaimed / 1024**2, 1)} MB reclaimed",
        novel_id=None,
    )
    return PurgeResult(
        novel_id=novel_id,
        title=title,
        bytes=reclaimed,
        files=space["files"] + library_files,
        chapters=chapters,
        by_kind=space["by_kind"],
        library_files=library_files,
        library_path=lib_path_str,
        runs=runs,
        events=events,
    )
