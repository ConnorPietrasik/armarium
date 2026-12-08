"""Which names occur in a given text — cheaply, in code, with no model in the loop.

The prompt carries an *index*, not the library: one line per name that actually appears in this
chapter, and the file names to open if the agent wants more. That is what keeps the cost of a
chapter flat in the size of the cast instead of linear in it (a 400-name cast was 30.8k tokens per
call when the whole list went in).

Counters (mentions, first/last seen) live here and not in the entry files on purpose: bookkeeping
must never have to write through a `locked: true` file, and a locked file is one an agent may not
open for writing at all.
"""

from __future__ import annotations

import re
import time
from pathlib import Path

from app.library.entries import DEFAULT_KIND, Entry

PRONOUN = {"male": "he", "female": "she", "neutral": "they", "unknown": "gender unconfirmed"}

# How a non-person name is described in the index line. "sect" reads better than "org", and the
# entry's own `role` says more than either; this is only the fallback that keeps a clan from being
# introduced as a person with no gender.
KIND_LABELS = {
    "place": "place",
    "org": "organisation",
    "technique": "technique",
    "item": "item",
    "other": "name",
}

CJK = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")


class Index(Exception):
    """The index cannot be rebuilt or written."""


def _count(text: str, name: str) -> int:
    """How often a name occurs. CJK is counted as a substring because Chinese has no word
    boundaries; a latin name is matched whole, so "Al" inside "Alice" is not a sighting."""
    if not name:
        return 0
    if CJK.search(name):
        return text.count(name)
    if not re.match(r"^[\w \-]+$", name):
        return 0
    return len(re.findall(rf"\b{re.escape(name)}\b", text, re.I))


def occurring(db, novel_id: int, text: str, *, limit: int = 0) -> list[dict]:
    """Index rows for every entry this text names, most-mentioned first.

    Matching is on any of an entry's names: the source term, its aliases, or its English target —
    a chapter written entirely about "the junior disciple" still needs the entry for the person
    that phrase refers to.
    """
    if not text:
        return []
    hits: list[dict] = []
    for row in rows(db, novel_id):
        count = max(_count(text, name) for name in _names_of(row))
        if count:
            hits.append({**dict(row), "count": count})
    hits.sort(key=lambda r: (-int(r["mentions"] + r["count"]), str(r["term"])))
    return hits[:limit] if limit else hits


def _names_of(row) -> tuple[str, ...]:
    names = [str(row["term"] or "")]
    if row["target"]:
        names.append(str(row["target"]))
    names.extend(a.strip() for a in str(row["aliases_json"] or "").split(",") if a.strip())
    return tuple(n for n in names if n)


def index_block(rows: list[dict], *, limit: int = 0, cast_dir: str = "cast") -> str:
    """The lines an agent is shown: what is in this chapter, and where to read about it.

    A person gets a pronoun; a sect, a technique and a mountain get their kind, because "gender
    unconfirmed" on 青云宗 is noise that also invites the model to treat the gender of a building as
    an open question. A name with a `literal` gets it spelled out, which is what lets a translator
    keep 天材阁 as "Tiancai Pavilion" without losing that it means "Heavenly Material": the choice of
    form stays the operator's, and the meaning stays visible.

    Rows are rendered in the order they arrive; the chapter prompt wants them most-mentioned first.
    """
    shown = rows[:limit] if limit else rows
    out = []
    for r in shown:
        target = str(r.get("target") or "")
        literal = str(r.get("literal") or "")
        name = f"- {r['term']} → {target}" if target else f"- {r['term']}"
        if literal:
            name += f' (lit. "{literal}")'
        bits = [name]
        kind = str(r.get("kind") or DEFAULT_KIND)
        if kind == "person":
            bits.append(PRONOUN.get(str(r.get("gender") or "unknown"), "gender unconfirmed"))
        elif kind != DEFAULT_KIND:  # `term` is the neutral default and says nothing worth a token
            bits.append(KIND_LABELS.get(kind, kind))
        if r.get("role"):
            bits.append(str(r["role"]))
        line = " · ".join(str(b) for b in bits if b)
        if r.get("first_seen"):
            line += f" (since ch {int(r['first_seen'])}, {int(r['mentions'])} mentions)"
        if r.get("slug"):
            line += f" — read {cast_dir}/{r['slug']}.md before you write about it"
        out.append(line)
    extra = len(rows) - len(shown)
    if extra > 0:
        word = "name" if extra == 1 else "names"
        out.append(f"- {extra} more {word} in this novel: search the library instead of guessing.")
    return "\n".join(out)


def rows(db, novel_id: int, *, order: str = "term") -> list[dict]:
    """The novel's entries as the index knows them, as plain dicts.

    `order="mentions"` is what a chapter's prompt wants (the names it will use first); the UI list
    wants them alphabetically. Dicts and not `sqlite3.Row` on purpose: `index_block()` reads them
    with `.get()`, and a Row raises `AttributeError` at the one moment that matters — the first time
    a real chapter's prompt is put together, after every offline test has already passed.
    """
    sort = "mentions desc, term" if order == "mentions" else "term"
    return [
        dict(r)
        for r in db.conn.execute(
            f"select * from library_index where novel_id = ? order by {sort}", (novel_id,)
        )
    ]


def claims(db, novel_id: int, names, *, except_slug: str = "") -> dict[str, str]:
    """Which of these names another entry already owns, mapped name → slug.

    This is what stops 青云门 becoming a second entry beside 青云宗, which is how a sect ends up with
    two files, two mention counts and — the part that looks exactly like the Google-translate
    complaint — two different English names in the book. A name already claimed is not a new entry,
    it is an alias on the entry that has it.
    """
    wanted = {str(n).strip() for n in names if str(n).strip()}
    if not wanted:
        return {}
    found: dict[str, str] = {}
    for row in rows(db, novel_id):
        slug = str(row["slug"] or "")
        if not slug or slug == except_slug:
            continue
        for name in _names_of(row):
            if name in wanted:
                found[name] = slug
    return found


def annotations(db, novel_id: int, text: str) -> list[dict]:
    """The entries whose English spelling appears in this translated text, longest name first.

    This is what lets the reader click "Tiancai Pavilion" and see 天材阁 and "Heavenly Material": the
    reading view marks up the names the library pinned, and offers the other form of the name
    without touching the stored translation or moving a pointer."""
    found = []
    for row in rows(db, novel_id):
        display = str(row["target"] or "")
        if not display:
            continue
        if display in text:
            found.append(
                {
                    "term": str(row["term"]),
                    "target": display,
                    "literal": str(row["literal"] or ""),
                    "kind": str(row["kind"] or DEFAULT_KIND),
                    "role": str(row["role"] or ""),
                    "slug": str(row["slug"] or ""),
                    "length": len(display),
                }
            )
    found.sort(key=lambda a: -a["length"])
    return found


def get(db, novel_id: int, slug: str):
    return db.conn.execute(
        "select * from library_index where novel_id = ? and slug = ?", (novel_id, slug)
    ).fetchone()


def sync(db, novel_id: int, entry: Entry, *, digest: str = "", path: str | Path = "") -> None:
    """One file, one row. The file is the truth; this row is how a chapter finds it."""
    aliases = ",".join(entry.aliases)
    db.conn.execute(
        "insert into library_index(novel_id, term, target, kind, literal, aliases_json, slug, gender,"
        " role, locked, first_seen, last_seen, mentions, sha256, path, updated_at)"
        " values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
        " on conflict(novel_id, term) do update set target = excluded.target, kind = excluded.kind,"
        " literal = excluded.literal, aliases_json = excluded.aliases_json, slug = excluded.slug,"
        " gender = excluded.gender, role = excluded.role, locked = excluded.locked,"
        " sha256 = excluded.sha256, path = excluded.path,"
        " first_seen = coalesce(min(library_index.first_seen, excluded.first_seen), excluded.first_seen),"
        " last_seen = coalesce(max(library_index.last_seen, excluded.last_seen), excluded.last_seen),"
        " mentions = max(library_index.mentions, excluded.mentions), updated_at = excluded.updated_at",
        (
            novel_id,
            entry.term,
            entry.target,
            entry.kind,
            entry.literal,
            aliases,
            entry.slug,
            entry.gender,
            entry.role,
            1 if entry.locked else 0,  # any decision made: the fields themselves are in the file
            entry.first_seen,
            entry.last_seen,
            int(entry.mentions or 0),
            digest,
            str(path or ""),
            _now(),
        ),
    )
    db.conn.commit()


def drop(db, novel_id: int, term: str) -> None:
    db.conn.execute("delete from library_index where novel_id = ? and term = ?", (novel_id, term))
    db.conn.commit()


def bump(db, novel_id: int, text: str, chapter_number: int) -> list[str]:
    """Record that this chapter named people. Counters move here, never into a locked file."""
    touched: list[str] = []
    for row in occurring(db, novel_id, text):
        db.conn.execute(
            "update library_index set mentions = mentions + ?, last_seen = ?,"
            " first_seen = coalesce(first_seen, ?), updated_at = ?"
            " where novel_id = ? and term = ?",
            (row["count"], chapter_number, chapter_number, _now(), novel_id, row["term"]),
        )
        touched.append(str(row["term"]))
    db.conn.commit()
    return touched


def rebuild(db, novel_id: int, lib) -> dict:
    """Files in, rows out. This is the only direction that is allowed to be repeated as often as
    you like, which is what makes the index a cache rather than a second copy of the truth."""
    found, broken = lib.read_all()
    have = {str(r["term"]) for r in rows(db, novel_id)}
    seen: set[str] = set()
    for path, entry, digest in found:
        sync(db, novel_id, entry, digest=digest, path=str(path))
        seen.add(entry.term)
    stale = sorted(have - seen)
    for term in stale:
        drop(db, novel_id, term)
    return {"entries": len(found), "stale_removed": stale, "broken": broken}


def _now() -> float:
    return time.time()
