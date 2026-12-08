"""Assembling a job, and what the app owes the queue when a run comes back.

The chat pipeline (`app/pipeline/loop.py`) does the reviewing, the fix rounds and the convergence
judgement in one function, because it is one model call after another in a single process. The agent
pipeline cannot: a run is a POST to another machine that answers some minutes later on a different
listener. So this module owns the two ends the worker actually calls — build the job, then react to
what came back — and leaves the judgement where it already lives, in the review job.

That split is the migration, not a new architecture. A translator can be a `pi` run in the scraper
VM while its reviewer is still a completion from this box, and the chapter's path through the system
is the same either way: a candidate, a review, a status.
"""

from __future__ import annotations

from app import agent_result, repo, translate_contract
from app.db import DB
from app.library import export as library_export
from app.library import index as library_index
from app.store import Store
from app.translate_contract import Contract, Job


def build_job(
    db: DB,
    store: Store,
    *,
    role: str,
    novel_id: int,
    chapter_id: int,
    provider: dict | None = None,
) -> Job:
    """The job directory for one role's run of one chapter.

    Everything in it comes from stored state: the chapter's own revision, the two chapters before it
    that already have a translation, the library files this chapter names. `revision_id` is stamped
    here and checked on the way back, so a draft cannot be attached to a chapter that has since been
    re-scraped — a wrong translation that looks finished for ever is the failure mode worth paying a
    column for.
    """
    chapter = repo.get_chapter(db, chapter_id)
    novel = repo.get_novel(db, novel_id)
    if chapter is None or novel is None:
        raise Contract("no such chapter")
    if not chapter["current_revision"]:
        raise Contract("chapter has no stored revision")
    revision_id = int(chapter["current_revision"])
    rev = repo.get_revision(db, revision_id)
    source = store.text_of(rev["extracted_text_path"])

    library = agent_result.library_for(db, store, novel_id)
    library.ensure()
    _library_ready(db, library, int(novel_id), int(chapter_id))
    # The chapter's own names, not the novel's whole cast. `index.md` is a pointer list and
    # `library/cast/` is the set of files that follow the job, and the whole reason the library
    # replaced the cast dump is that a chapter pays for the names it mentions and nothing else.
    # Passing every row here shipped a 60-name index and 60 entry files with a chapter about two of
    # them, which is the cost curve this subsystem was built to flatten, re-created by a fixture.
    rows = [dict(r) for r in library_index.occurring(db, novel_id, source)]
    prev = _previous(db, store, novel_id, chapter_id)

    draft = ""
    findings = ""
    if role in ("reviewer", "fixer", "librarian"):
        if not chapter["current_translation"]:
            raise Contract("the chapter has no current translation to review or fix")
        current = repo.get_translation(db, int(chapter["current_translation"]))
        draft = store.text_of(current["target_path"])
        if role in ("fixer", "librarian"):
            findings = _open_findings(db, int(current["id"]))

    return translate_contract.assemble(
        db,
        role=role,
        novel_id=novel_id,
        chapter_id=chapter_id,
        revision_id=revision_id,
        source=source,
        style_text=library.style_path.read_text(encoding="utf-8") if library.style_path.exists() else "",
        library=library,
        prev=prev,
        draft=draft,
        findings=findings,
        index_rows=rows,
        provider=provider or {},
        task_note=_task_note(role, novel, chapter, db),
    )


def _index_rows(db: DB, novel_id: int):
    return db.conn.execute(
        "select term, target, kind, literal, aliases_json, slug, gender, role, locked, mentions, path "
        "from library_index where novel_id = ? order by mentions desc, term",
        (novel_id,),
    )


def _library_ready(db: DB, library, novel_id: int, chapter_id: int) -> None:
    """Make the cast directory answer the question the job is about to ask it.

    Two self-heals, both idempotent, in this order because the second reads what the first wrote:

    * the cast files are brought level with the name table (`library.export.sync_from_table`): a name
      with no file is a name the translator never meets, and a name with an unlocked, unedited file
      must not freeze at whatever the first chapter guessed. Only a lock on a field or prose a human
      typed stops it;
    * `library_index` is rebuilt from the files, because the files are the truth and the index is
      the cache. A chapter must not be shown a line telling it to read an entry somebody deleted by
      hand, and an entry a human wrote that the index never heard of must reach the chapter.

    Anything either one had to say is an event on the novel: a cast that needs healing on every
    dispatch is a thing the operator should see, not a detail the worker swallows.
    """
    synced = library_export.sync_from_table(db, library)
    rebuilt = library_index.rebuild(db, novel_id, library)
    bits: list[str] = []
    if synced["created"]:
        bits.append(f"{synced['created']} cast file(s) created from the name table")
    if synced["updated"]:
        bits.append(f"{synced['updated']} cast entr(y)(ies) refreshed from the name table")
    if synced["conflicts"]:
        bits.append(
            f"{len(synced['conflicts'])} name(s) already owned by another entry: "
            + "; ".join(synced["conflicts"][:3])
        )
    if synced["broken"]:
        bits.append(f"{len(synced['broken'])} row(s) left alone: " + "; ".join(synced["broken"][:2]))
    if rebuilt["stale_removed"]:
        bits.append(f"{len(rebuilt['stale_removed'])} index row(s) with no file behind them dropped")
    if rebuilt["broken"]:
        bits.append(f"{len(rebuilt['broken'])} unreadable entr(y)(ies)")
    if bits:
        db.event("library", "; ".join(bits), novel_id, chapter_id)


def _previous(db: DB, store: Store, novel_id: int, chapter_id: int) -> list[str]:
    """The two chapters before this one, in the shape the role briefs describe: Chinese, with the
    translation underneath.

    Source and target rather than target alone, because the translator's job is to *continue* a
    Chinese text: the paragraph that rhymes with the next chapter's opening is in the source, and the
    English beside it is what names must agree with. The chat prompt put three previous chapters in
    whole; two, with their source, is less context and better context.
    """
    out: list[str] = []
    chapter = repo.get_chapter(db, chapter_id)
    for row in repo.chapters_in_order(db, novel_id, states=("final", "stalled", "candidate")):
        if row["id"] == chapter_id or row["number"] is None or chapter["number"] is None:
            continue
        if row["number"] >= chapter["number"]:
            break
        prev_src = store.text_of(_extract_path(db, row))
        prev_tgt = store.text_of(_translation_path(db, row))
        if prev_src and prev_tgt:
            out.append(f"{prev_src}\n\n---\n\n{prev_tgt}\n")
    return out[-2:]


def _open_findings(db: DB, translation_id: int) -> str:
    rows = db.conn.execute(
        "select iteration, severity, kind, detail from review_findings "
        "where translation_id = ? and resolved = 0 order by iteration, id",
        (translation_id,),
    )
    lines = [f"- [{r['severity']}] {r['kind']}: {r['detail']}" for r in rows]
    return "\n".join(lines) + ("\n" if lines else "")


def _task_note(role: str, novel, chapter, db: DB) -> str:
    """Facts the role cannot see for itself: the novel, the chapter number, and — when the library
    is still empty — what to do about names it is inventing."""
    rows = list(_index_rows(db, int(novel["id"])))
    lines = [
        f"Novel: {novel['title'] or novel['url']} (#{novel['id']}), chapter {chapter['number']} — {chapter['title'] or 'untitled'}.",
    ]
    if not rows:
        lines.append(
            "The library has no entries yet, so every name in this chapter is yours to decide. "
            "Follow `style.md`, mark each one with a `> new:` line, and expect the librarian to "
            "record them after you."
        )
    else:
        lines.append(
            f"{len(rows)} name(s) are already decided for this novel; `index.md` names the ones this "
            "chapter uses and `library/cast/` holds the files."
        )
    return "\n".join(lines)


def _extract_path(db: DB, chapter) -> str | None:
    if not chapter["current_revision"]:
        return None
    rev = repo.get_revision(db, int(chapter["current_revision"]))
    return rev["extracted_text_path"] if rev else None


def _translation_path(db: DB, chapter) -> str | None:
    if not chapter["current_translation"]:
        return None
    t = repo.get_translation(db, int(chapter["current_translation"]))
    return t["target_path"] if t else None
