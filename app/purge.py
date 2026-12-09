"""Deleting a novel. The one act in this system that destroys stored bytes, so it is one module.

The store is immutable while a novel exists — a superseded translation stays readable, a refused model
answer stays findable, and the object a rename replaced is still there. That is what makes a chapter
fixable after the fact, and nothing here weakens it. What it does not mean is that the server keeps every
book forever: the owner's brief asks for reading finished novels and a drive that is not full, and a
library you cannot empty is a library you cannot finish.

So the deletion is narrow, loud and gated:

* **only an archived novel** can be purged (`novels.archived`, rule 45). Archiving is the act that stops
  work and hides the book; purging is a separate, later, deliberate one. There is no delete button on a
  novel that is still on the shelf, which is what makes the one that exists safe to leave in place.
* **nothing in flight.** A claimed job or a dispatched agent run means a worker or a guest is about to
  post results into rows this call has just deleted. Refused with the counts, not raced.
* **`adapters` is never touched** (`app.store.PURGE_KINDS`). An adapter is site knowledge with no novel
  column on its table and no copy in git; deleting the one a novel's run happened to draft would take the
  site away from every other novel on that host.
* **the site's pace ledger survives.** `site_contacts` is keyed by host, and an hour that says \"we asked
  that site just now\" is a fact about the site, not about the copy of the book you just deleted. Keeping
  it is also the difference between \"delete and re-add a novel\" being polite and being a bot.
* **the library directory goes with it.** Cast cards are the one thing in this system with no second copy,
  and the response says so in a count the UI shows — because the alternative (leaving `3-title/` behind
  with no novel row to point at it) is litter that no `reconcile` can ever clean, since `reconcile` walks
  novels.

Everything the novel owns is removed by `delete from novels`: `chapters`, `chapter_revisions`,
`translations`, `annotations`, `review_findings`, `jobs`, `sessions`, `events` and `library_index` are all
`on delete cascade` with `pragma foreign_keys = on`. `agent_runs` is the exception — its `novel_id` is
deliberately not a foreign key, so that a forged job id from the guest is refused with a sentence instead
of an `IntegrityError` — and it is therefore deleted here by hand.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path

from app import repo
from app.db import DB
from app.library.layout import at as library_at
from app.store import Store


class PurgeError(Exception):
    """Why this novel cannot be purged *right now*, in words the operator can act on.

    `status` is the HTTP code the route answers with: 404 for a novel that is not there, 409 for one whose
    state says somebody is still using it. Both are refusals that leave everything intact.
    """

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
            # Named so the UI can say what a purge does *not* do, next to what it does.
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
    """The novel's own library directory, or None.

    The guard is the reason this is a function rather than `rmtree(row["library_path"])`: the path in the
    row was written by `library_of()` on first touch, and a directory whose name does not start with the
    novel's own id is not that novel's directory whatever the row claims. Deleting the library root, or a
    neighbour's, is a worse bug than leaving one directory behind.
    """
    if not str(library_base or "").strip():
        return None
    base = Path(library_base).expanduser().resolve()
    # `library_path` is in the schema and in ADDABLE_COLUMNS, so it is there on any database this code
    # opened; the fallback is for a hand-made database where it is not, and an empty `recorded` means the
    # directory is derived from the title and then checked against the novel's own id below either way.
    # (`sqlite3.Row` raises IndexError for a key it does not have, and `"x" in row` tests *values*, so
    # neither `in` nor `.get()` says what it looks like it says here.)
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
    """Delete one novel: its rows, its objects, its library. Raises `PurgeError` and changes nothing
    when the novel is not archived or is still being worked on."""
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

    # Counted before the rows go, because the library path comes from the row and the byte totals come
    # from the tree, and after this there is nothing left to ask.
    space = store.novel_space(novel_id)
    lib = _library_dir(novel, novel_id, library_base)
    library_files = lib_bytes = 0
    lib_path_str = ""
    if lib is not None and lib.is_dir():
        lib_path_str = str(lib)
        lib_files = [f for f in lib.rglob("*") if f.is_file()]
        library_files = len(lib_files)
        lib_bytes = sum(f.stat().st_size for f in lib_files)

    # `agent_runs` first: not a foreign key, so the cascade below would leave it behind.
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
