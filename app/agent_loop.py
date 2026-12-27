"""Assembling a job, and what the app owes the queue when a run comes back."""

from __future__ import annotations

from app import agent_result, repo, translate_contract
from app.db import DB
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
    """The job directory for one role's run of one chapter."""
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
    rows = [dict(r) for r in library_index.occurring(db, novel_id, source)]
    prev = _previous(db, store, novel_id, chapter_id) if role in translate_contract.PREVIOUS_ROLES else []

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
    """Make the cast directory answer the question the job is about to ask it."""
    rebuilt = library_index.rebuild(db, novel_id, library)
    bits: list[str] = []
    if rebuilt["stale_removed"]:
        bits.append(f"{len(rebuilt['stale_removed'])} index row(s) with no file behind them dropped")
    if rebuilt["broken"]:
        bits.append(f"{len(rebuilt['broken'])} unreadable entr(y)(ies)")
    if bits:
        db.event("library", "; ".join(bits), novel_id, chapter_id)


def _previous(db: DB, store: Store, novel_id: int, chapter_id: int) -> list[str]:
    """The last chapters' English, newest first: `prev-1` is the chapter immediately before this one.

    Only the English: `prev-*` is how a term was rendered last time."""
    out: list[str] = []
    chapter = repo.get_chapter(db, chapter_id)
    for row in repo.chapters_in_order(db, novel_id, states=("final", "stalled", "candidate")):
        if row["id"] == chapter_id or row["number"] is None or chapter["number"] is None:
            continue
        if row["number"] >= chapter["number"]:
            break
        prev_tgt = store.text_of(_translation_path(db, row))
        if prev_tgt:
            out.append(prev_tgt.rstrip("\n") + "\n")
    return out[-max(translate_contract.PREVIOUS_ROLES.values()) :][::-1]


def _open_findings(db: DB, translation_id: int) -> str:
    rows = db.conn.execute(
        "select iteration, severity, kind, detail from review_findings where translation_id = ? and resolved = 0 order by iteration, id",
        (translation_id,),
    )
    lines = [f"- [{r['severity']}] {r['kind']}: {r['detail']}" for r in rows]
    return "\n".join(lines) + ("\n" if lines else "")


def _task_note(role: str, novel, chapter, db: DB) -> str:
    rows = list(_index_rows(db, int(novel["id"])))
    lines = [
        f"Novel: {novel['title'] or novel['url']} (#{novel['id']}), chapter {chapter['number']} — {chapter['title'] or 'untitled'}.",
    ]
    if role == "translator":
        # The last run of *this* source text, whatever it decided: a note about a draft that was
        # refused for a shape is advice about this one, and a chapter re-scraped into a new revision
        # or translated successfully since is not owed it.
        last = repo.latest_agent_run(db, int(chapter["id"]), "translator")
        if (
            last is not None
            and int(last.get("revision_id") or 0) == int(chapter["current_revision"] or 0)
            and str(last["state"]) == "refused"
            and str(last["reason"] or "").strip()
            and agent_result.shape_problems(last["problems"])
        ):
            lines.append(
                f"The last draft of this chapter was refused: {str(last['reason']).strip()}. " + agent_result.shape_note(last["problems"])
            )
    if role == "reviewer":
        # The first review is the strict one and every review after it is looser, so the run has to
        # know which it is: a fixer round has already happened by the second, and a chapter that
        # keeps being re-found is a chapter that never ships. Scoped to this revision: a chapter
        # re-scraped into new text is a new draft, and its first review is owed the strict pass.
        revision_id = int(chapter["current_revision"]) if chapter["current_revision"] else None
        review = agent_result.review_number(db, int(chapter["id"]), revision_id)
        lines.append(
            "This is the first review of this chapter: be strict, and file what you can defend."
            if review <= 1
            else f"This is review {review} of this chapter: be loose, and report only what would still mislead a reader."
        )
    if role == "librarian":
        # The filing being re-asked after a refusal is told what the refusal said, so the retry is
        # not a second attempt at the same misunderstanding. Only a refusal of this source text
        # counts, and only one with problems to name: an outage or a dispatch failure is not
        # advice about the filing.
        last = repo.latest_agent_run(db, int(chapter["id"]), "librarian")
        if (
            last is not None
            and int(last.get("revision_id") or 0) == int(chapter["current_revision"] or 0)
            and str(last["state"]) == "refused"
            and str(last["reason"] or "").strip()
            and last.get("problems")
            and not agent_result.endpoint_outage(last["problems"])
            and not agent_result.dispatch_failure(last["problems"])
        ):
            lines.append(
                f"The last filing of this chapter was refused: {str(last['reason']).strip()}. "
                "File it again, and fix exactly what that names."
            )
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


def _translation_path(db: DB, chapter) -> str | None:
    if not chapter["current_translation"]:
        return None
    t = repo.get_translation(db, int(chapter["current_translation"]))
    return t["target_path"] if t else None
