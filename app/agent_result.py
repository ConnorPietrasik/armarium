"""What comes back from the guest, and what it costs the app to believe it.

The submit listener calls `accept()` and nothing else writes an agent's result. That single entry
point is the whole argument for letting a tool-using agent eat hostile scraped text: the agent has a
directory and some tools, the app has the database, the object store and the library, and the only
road from one to the other is this function — which refuses far more than it accepts.

Refusing is the interesting path. A draft with Chinese still in it, a paragraph that vanished, a
decided name spelled a second way: none of those produce a translation row. The chapter says
`failed` in the contract's own words, and the evidence — the job directory, pi's JSONL, and the
draft exactly as it came back — is stored anyway, because "refused" without a path to read is a
shrug and the operator is the only one who can tell a bad check from a bad run.
"""

from __future__ import annotations

import json

from app import adapter_result, jobs, repo, translate_contract
from app.db import DB
from app.library import entries, for_novel
from app.library import index as library_index
from app.library import ledger as library_ledger
from app.library.layout import QUESTIONS as LAYOUT_QUESTIONS
from app.library.layout import STYLE as LAYOUT_STYLE
from app.library.layout import SYNOPSIS as LAYOUT_SYNOPSIS
from app.library.layout import LibraryPath
from app.store import Store
from app.translate_contract import Contract, check_dispatch, check_result, stored_job

CAST_PREFIX = translate_contract.CAST_DIR


def accept(db: DB, store: Store, data: dict, vm=None) -> dict:
    """Take one agent result. Answers the machine listener and leaves an event row either way."""
    try:
        result = check_result(data)
    except Contract as e:
        db.event("agent", f"rejected an envelope: {e}")
        return {"ok": False, "error": str(e)}

    # A result has to answer a run this app actually sent, with the same coordinates. The run row is
    # written at dispatch time from the app's own database, so it — not the envelope — is what every
    # number below is checked against; a guest that mixes up two concurrent jobs, or invents a
    # chapter, gets refused before a single row is touched.
    # `db.lock` for the lookup, and for everything below: one connection is shared by the worker's
    # thread and this listener's thread, and the guest answers a dispatch within milliseconds, so a
    # statement that skipped the lock would routinely execute inside a transaction the *other* thread
    # has open.
    with db.lock:
        stored = repo.get_agent_run(db, str(result["job_id"]))
    if stored is None:
        # With a machine token in both directions that should be impossible, which is exactly why it
        # is answered out loud: it means something other than this app has the machine token.
        # The runs the app *has* dispatched ride along. "no such job" from a listener with three
        # in-flight runs is a different bug from "no such job" from a listener with an empty table, and
        # the difference is the whole diagnosis; without it the answer is a hunt through two log files.
        db.event("agent", f"rejected: no dispatched job {str(result['job_id'])[:12]}")
        return {
            "ok": False,
            "error": "unknown job",
            "agent_runs": [
                {"job_id": str(r["job_id"])[:12], "role": r["role"], "state": r["state"]}
                for r in repo.agent_runs(db, limit=5)
            ],
        }
    for field in ("role", "novel_id", "chapter_id"):
        if result[field] != stored[field]:
            db.event(
                "agent",
                f"rejected: {str(result['job_id'])[:12]} claims {field}={result[field]!r}, "
                f"the dispatch said {stored[field]!r}",
            )
            return {"ok": False, "error": f"the result does not match the dispatch's {field}"}

    novel_id = int(result["novel_id"] or 0) or None
    # The adapter roles have no chapter: a drafted adapter belongs to a host. `_job_of` insists on a
    # chapter row because every chapter role needs one, and here that insistence would be a 422 about
    # a job that is perfectly formed.
    chapter_roles = result["role"] not in translate_contract.ADAPTER_ROLES
    job, error = _job_of(db, store, stored, result, chapter=chapter_roles)
    if error:
        return _refuse(db, result, stored, [error], [])
    moved: list[str] = check_dispatch(stored, result)
    # ...and the app's own, sharper version: the library files in the stored job compared with the
    # files on disk now. The guest can only report that its echo of a digest changed; the app can name
    # which entries moved while the agent was reading them.
    if job is not None and novel_id is not None:
        names = _library_drift(store, db, novel_id, job)
        if names:
            moved = [*moved, f"{translate_contract.LIBRARY_MOVED}: {', '.join(names)}"]
    fatal = [m for m in moved if not m.startswith(translate_contract.LIBRARY_MOVED)]
    if fatal:
        return _refuse(db, result, stored, fatal, [])

    try:
        # `job.source` is the chapter the app stored, not a file the guest can edit: a draft checked
        # against a source the agent supplied would be a check with nothing on the other side.
        readback = translate_contract.read_back(job, result["files"])
    except (Contract, ValueError, TypeError) as e:
        # A file that breaks a check is not a reason for the listener to answer 500: the answer is
        # "refused, because", and the draft is kept like any other refusal.
        return _refuse(db, result, stored, [f"the result could not be checked: {e}"], [])
    usage = translate_contract.usage(result["events"])
    events_path = _keep(store, novel_id, "agent_events", _events_json(result))

    # A translator draft whose only defects are ones a fixer can edit is a draft worth keeping: the
    # structural checks are what say "this is not an answer", and a name left in Chinese is not that.
    # Everything else still refuses, and a refusal still keeps the answer where it can be read.
    only_editable = bool(readback.problems) and all(
        p.get("kind") in translate_contract.EDITABLE_KINDS for p in readback.problems
    )
    if not readback.ok and not (result["role"] == "translator" and only_editable):
        kept = [
            f"{rel}:{store.put_text('model_output', novel_id or 0, text)[1]}"
            for rel, text in sorted(readback.files.items())
        ]
        out = _refuse(
            db,
            result,
            stored,
            readback.problems,
            readback.directives,
            events_path=events_path,
            usage=usage,
            kept=kept,
        )
        db.event(
            "agent",
            f"{result['role']} refused: "
            + "; ".join(p["detail"] for p in readback.problems[:3])
            + _moves(moved),
            novel_id,
            int(result["chapter_id"]),
        )
        return out

    if result["role"] == "translator":
        return _store_draft(db, store, result, stored, job, readback, usage, events_path, moved)
    if result["role"] == "reviewer":
        return _store_findings(db, result, stored, readback, usage, events_path, novel_id)
    if result["role"] == "fixer":
        return _store_fix(db, store, result, stored, job, readback, usage, events_path, moved)
    if result["role"] == "librarian":
        return _store_library(db, store, result, stored, job, readback, usage, events_path, moved)
    if result["role"] == "adapter_drafter":
        return adapter_result.apply_draft(db, store, vm, result, stored, job, readback, usage, events_path)
    if result["role"] == "adapter_reviewer":
        return adapter_result.apply_review(db, store, vm, result, stored, job, readback, usage, events_path)
    # Any other role the contract grows has to say here what it does with an answer; an
    # accepted-but-unhandled result is a loud nothing rather than a silently dropped chapter.
    return _refuse(
        db,
        result,
        stored,
        [f"the app does not apply {result['role']} results yet"],
        readback.directives,
        events_path=events_path,
        usage=usage,
    )


def _job_of(db: DB, store: Store, stored, result: dict, *, chapter: bool = True):
    """The job the result answers to, from the directory stored when it was dispatched.

    `stored_job` re-hashes those bytes and compares them to the job id, so this is the point where
    "the guest really ran the job we sent" is either true or said out loud.
    """
    try:
        job, _chapter_md = stored_job(store.text_of(stored["job_path"]), job_id=str(result["job_id"]))
    except Contract as e:
        return None, str(e)
    if not chapter:
        return job, ""
    if int(job.chapter_id or 0) != int(result["chapter_id"]):
        return None, "the stored job is for a different chapter than the result claims"
    if repo.get_chapter(db, int(result["chapter_id"])) is None:
        return None, "no such chapter"
    return job, ""


def _store_draft(
    db: DB,
    store: Store,
    result: dict,
    stored,
    job,
    readback,
    usage: dict,
    events_path: str,
    moved: list[str],
) -> dict:
    chapter_id, revision_id = int(result["chapter_id"]), int(stored["revision_id"])
    chapter = repo.get_chapter(db, chapter_id)
    novel_id = int(result["novel_id"] or 0) or int(chapter["novel_id"])
    text = readback.files["draft.md"]
    _, path = store.put_text("translations", novel_id, text)
    translation_id = repo.add_translation(
        db,
        chapter_id,
        revision_id,
        # What belongs on the row is how the chapter came to exist; which model answered is pi's
        # business and is in the JSONL beside this run.
        model=f"pi:{result['role']}",
        prompt_version=f"agent:{str(stored['library_digest'])[:12]}",
        target_path=path,
        status="candidate",
    )
    repo.set_current_translation(db, chapter_id, translation_id)
    repo.set_chapter_state(db, chapter_id, "candidate")
    repo.set_translation_tokens(db, translation_id, usage["tokens_in"], usage["tokens_out"])
    repo.finish_agent_run(
        db,
        str(result["job_id"]),
        state="done",
        reason="draft accepted" + _moves(moved),
        events_path=events_path,
        translation_id=translation_id,
        files=sorted(readback.files),
        directives=readback.directives,
        usage=usage,
    )
    # The checker's own defects are recorded here, as blocking findings on the candidate it just stored,
    # and the fixer — not the reviewer — is the next job. Two reasons for the order: sending text we
    # already know is defective to a reviewer costs a whole model pass to be told what a regex said for
    # free, and letting the reviewer's clean verdict finalise it is the failure this repo already met with
    # the pronoun checker — a defect nobody cleared because the person whose verdict gated the chapter
    # never saw it. Unlike that checker, this one is exact and its defect is editable, so it *is* a blocker.
    checker = [p for p in readback.problems if p.get("kind") in translate_contract.EDITABLE_KINDS]
    if checker:
        repo.add_findings(
            db,
            translation_id,
            0,
            [
                {
                    "severity": "blocking",
                    "kind": p["kind"],
                    "span": None,
                    "detail": p["detail"],
                    "source": "code",
                }
                for p in checker
            ],
        )
        db.event("checker", "; ".join(p["detail"] for p in checker), novel_id, chapter_id)
        repo.set_chapter_state(db, chapter_id, "fixer")
        jobs.enqueue(
            db,
            "fix",
            novel_id=novel_id,
            chapter_id=chapter_id,
            payload={"from_agent": str(result["job_id"])[:12], "blocking": len(checker), "checker": True},
        )
    else:
        # The reviewer is the next step, and it is a queue row rather than a function call: the
        # translator can be an agent while its reviewer is still a completion, and the gap has to be
        # visible in the queue instead of a chapter that is quietly never reviewed.
        jobs.enqueue(
            db,
            "review",
            novel_id=novel_id,
            chapter_id=chapter_id,
            payload={"from_agent": str(result["job_id"])[:12]},
        )
    # A name the translator met and the library does not know is a name the next chapter will meet
    # again, and it will be spelled differently. The librarian role is the designed owner of that
    # work and is not cut over yet, so what happens here is the part of its job that cannot do harm:
    # a new entry, unlocked, carrying the chapter it came from, and nothing at all to a name some
    # other entry already owns. See `app/library/ledger.py`.
    named, loose = translate_contract.new_names(readback.directives)
    ledger = library_ledger.note_new_names(
        db,
        novel_id,
        library_for(db, store, novel_id),
        named,
        chapter_number=chapter["number"],
        unparsed=loose,
    )
    _close_queue(db, stored, ok=True)
    paragraphs = len(translate_contract.paragraphs(text))
    said = f"{paragraphs} paragraph(s), {usage['tokens_out']} tokens out"
    if ledger["created"]:
        said += (
            "; " + ", ".join(f"{n['term']} → {n['target']}" for n in ledger["created"]) + " added to the cast"
        )
    if ledger["owned"]:
        said += f"; {len(ledger['owned'])} name(s) already owned by another entry, skipped"
    if ledger["unparsed"]:
        said += f"; {len(ledger['unparsed'])} note(s) written to open-questions.md"
    if ledger.get("questions_error"):
        said += f" — and open-questions.md could not be written ({ledger['questions_error']})"
    db.event("agent", f"translator draft accepted: {said}" + _moves(moved), novel_id, chapter_id)
    return {
        "ok": True,
        "job_id": result["job_id"],
        "translation_id": translation_id,
        "tokens": (usage["tokens_in"], usage["tokens_out"]),
        "notes": readback.notes,
        "directives": len(readback.directives),
        "new_entries": [n["term"] for n in ledger["created"]],
        "open_questions": len(ledger["unparsed"]),
    }


def _store_findings(
    db: DB, result: dict, stored, readback, usage: dict, events_path: str, novel_id: int | None
) -> dict:
    """Findings from a reviewer agent, onto the chapter's current translation — and the verdict.

    Paragraph numbers rather than byte offsets, deliberately: a fixer's edit moves every offset
    after it, and a finding that drifted onto the wrong sentence is worse than one that is missing.

    This is also the only place the agent path decides convergence, and it has to decide it the way
    `loop.review_chapter` does: no blocking finding means `final`, blocking findings within the
    novel's `fix_rounds` mean a fixer is queued, and blocking findings past that bound mean the
    chapter is `stalled` with its findings kept verbatim. A chapter nobody ever calls `final` is the
    hole this closes — the reviewer used to file its findings and leave the chapter `candidate` for
    ever, which reads in the UI as work still in progress and in the reader's library as missing.
    """
    chapter_id = int(result["chapter_id"])
    chapter = repo.get_chapter(db, chapter_id)
    if chapter is None or not chapter["current_translation"]:
        return _refuse(db, result, stored, ["the chapter has no current translation to review"], [])
    novel_id = novel_id or int(chapter["novel_id"])
    translation_id = int(chapter["current_translation"])
    findings = translate_contract.findings_to_rows(readback.directives)
    iteration = _review_number(db, chapter_id)
    added = repo.add_findings(db, translation_id, iteration, findings) if findings else 0
    blocking = [f for f in findings if f["severity"] == "blocking"]
    # A clean review does not overrule the checker. An unresolved editable finding — the name still in
    # Chinese, on the candidate the reviewer just read — is a blocking finding like any other, and the
    # fixer is queued for it. The reviewer's silence means "I found nothing else", not "it is fine".
    carried = [
        dict(f)
        for f in repo.findings_for(db, translation_id, unresolved_only=True)
        if f["kind"] in translate_contract.EDITABLE_KINDS and f["severity"] == "blocking"
    ]
    if carried:
        blocking = blocking + carried
        db.event(
            "checker",
            f"review found nothing blocking, {len(carried)} checker finding(s) still stand: "
            + "; ".join(str(c["detail"])[:70] for c in carried[:2]),
            novel_id,
            chapter_id,
        )
    novel = repo.get_novel(db, novel_id) if novel_id else None
    # Per novel, the same bound the chat path reads: a setting the operator raises as far as they
    # like, and the only reason a fix loop stops by itself.
    rounds_allowed = int(novel["fix_rounds"]) if novel is not None and novel["fix_rounds"] else 4
    verdict = {
        "blocking": len(blocking),
        "cosmetic": len(findings) - len(blocking),
        "iteration": iteration,
        "agent": True,
    }
    queued = False

    if not blocking:
        for prev in range(iteration):
            repo.resolve_findings(db, translation_id, prev)
        repo.set_translation_status(db, translation_id, "final", verdict)
        repo.set_chapter_state(db, chapter_id, "final")
        status: str | None = "final"
        # A chapter that is finally settled is the moment its names are worth filing: the text is
        # settled, so a name in it will not be rewritten by a fixer, and the run that just read it is
        # the freshest reader the book will ever have.
        queued = _queue_librarian(db, novel_id, chapter_id, from_agent=str(result["job_id"])[:12])
    elif iteration - 1 >= rounds_allowed:
        # Stalled: the chapter keeps this candidate and the findings verbatim, and nothing more is
        # spent on it until a human says otherwise.
        status = "stalled"
        reason = f"{len(blocking)} blocking finding(s) after {iteration - 1} fix round(s)"
        repo.set_translation_status(db, translation_id, "stalled", verdict)
        repo.set_chapter_state(db, chapter_id, "stalled", reason)
    else:
        status = None
        repo.set_chapter_state(db, chapter_id, "fixer")
        # The finding becomes work in the queue rather than a paragraph in a database. The payload
        # names the run the findings came from: "which review asked for this fix" is the question an
        # operator asks first, and it is not answerable from a bare chapter id.
        jobs.enqueue(
            db,
            "fix",
            novel_id=novel_id,
            chapter_id=chapter_id,
            payload={"from_agent": str(result["job_id"])[:12], "blocking": len(blocking)},
        )

    _close_queue(db, stored, ok=True)
    said = f"{added} finding(s), {len(blocking)} blocking"
    repo.finish_agent_run(
        db,
        str(result["job_id"]),
        state="done",
        reason=said + (f" -> {status}" if status else " -> a fixer is queued"),
        events_path=events_path,
        translation_id=translation_id,
        files=sorted(readback.files),
        usage=usage,
    )
    db.event(
        "agent",
        f"reviewer: {said}"
        + (f", chapter {status}" if status else ", fixer queued")
        + (", the librarian is queued to file what the chapter learned" if queued else ""),
        novel_id,
        chapter_id,
    )
    return {
        "ok": True,
        "job_id": result["job_id"],
        "findings": added,
        "blocking": len(blocking),
        "iteration": iteration,
        "status": status,
    }


def _store_library(
    db: DB,
    store: Store,
    result: dict,
    stored,
    job,
    readback,
    usage: dict,
    events_path: str,
    moved: list[str],
) -> dict:
    """Apply a librarian's patch, one file at a time, and keep a record of every file not taken.

    The role returns whole files because that is what a file library is: it reads
    `library/cast/x.md` and writes back `out/library/cast/x.md`. Which is also the whole danger — a
    returned file is a proposal about bytes a person may have decided — so each one goes through the
    same `entries.patch()` the authenticated UI route uses, *without* `force`. That single choice is
    where a locked field, the `locked:` line itself and the section word budget are enforced, rather
    than in a prompt that asks nicely; and each write is checked against the digest the role was
    shown, so a file a human edited during the run is refused instead of overwritten with confidence.

    Three cases do not fit `patch` and get their own answer:

    * a file that does not exist yet — created, but only when no other entry already owns the name,
      because two files for one name is two English names for it in the book;
    * `open-questions.md` and `style.md` — appended, never replaced. Both arrive as whole files in a
      patch, and the only reading of that which cannot destroy anything is the lines the role added:
      the ledger's entire value is that nothing erases what nobody has answered, and the style card is
      the operator's own voice. So a librarian that "deleted what it answered" gets its new questions
      and none of its deletions, and a new naming pattern arrives as a stamped block that stays
      separable from what a person typed. Closing a question and rewriting the card are human acts,
      and the UI has the only editor for both.
    """
    chapter_id = int(result["chapter_id"])
    chapter = repo.get_chapter(db, chapter_id)
    novel_id = int(result["novel_id"] or 0) or int(chapter["novel_id"])
    lib = library_for(db, store, novel_id)
    lib.ensure()
    applied: list[str] = []
    refused: list[str] = []

    for rel, text in sorted(readback.files.items()):
        inside = (
            rel[len(translate_contract.LIBRARY_OUT) :]
            if rel.startswith(translate_contract.LIBRARY_OUT)
            else rel
        )
        if not inside:
            continue
        try:
            target = lib.resolve(inside, write=True)
        except LibraryPath as e:
            refused.append(f"{rel}: {e}")
            continue
        if inside in (LAYOUT_STYLE, LAYOUT_QUESTIONS):
            # Both cards are whole files in the patch and append-only on disk. A role that returns
            # `style.md` has returned the operator's card with one more pattern on it, and the only
            # reading of that which cannot destroy anything is the lines it added.
            added = _append_new_lines(target, text, note=f"from the librarian, chapter {chapter['number']}")
            applied.append(f"{inside} (+{added} line(s))")
            continue
        if inside.startswith(f"{LAYOUT_SYNOPSIS}/"):
            try:
                lib.write_text(inside, text)
                applied.append(inside)
            except (LibraryPath, OSError) as e:
                refused.append(f"{rel}: {e}")
            continue
        try:
            proposed = entries.from_text(text)
        except (entries.EntryError, OSError, ValueError) as e:
            refused.append(f"{rel}: not an entry file ({e})")
            continue
        try:
            if target.exists():
                changed = _apply_entry_patch(
                    target, proposed, shown=job.file_digests.get(f"{CAST_PREFIX}{target.name}")
                )
                applied.append(f"{inside} ({changed})" if changed else f"{inside} (already said)")
                continue
            owned = library_index.claims(db, novel_id, [proposed.term])
            if owned:
                refused.append(
                    f"{rel}: {proposed.term} belongs to {owned[proposed.term]}, and a second file "
                    "is a second English name for one thing"
                )
                continue
            digest = entries.write(target, proposed)
            library_index.sync(db, novel_id, proposed, digest=digest, path=lib.relative(target))
            applied.append(f"{inside} (new entry)")
        except (entries.EntryError, OSError, ValueError) as e:
            refused.append(f"{rel}: {e}")

    rebuilt = library_index.rebuild(db, novel_id, lib)
    said = f"{len(applied)} file(s) applied, {len(refused)} refused"
    if rebuilt.get("broken"):
        said += f", {len(rebuilt['broken'])} broken entry file(s)"
    _close_queue(db, stored, ok=True)
    repo.finish_agent_run(
        db,
        str(result["job_id"]),
        state="done",
        reason=said + _moves(moved),
        events_path=events_path,
        files=sorted(readback.files),
        problems=[{"kind": "refused", "detail": r} for r in refused],
        usage=usage,
    )
    db.event(
        "library",
        f"librarian: {said}" + (f" — refused: {'; '.join(refused[:3])}" if refused else "") + _moves(moved),
        novel_id,
        chapter_id,
    )
    return {
        "ok": True,
        "job_id": result["job_id"],
        "applied": applied,
        "refused": refused,
        "index": rebuilt,
    }


#: The entry fields a librarian may propose on an entry nobody locked. `locked` is not in the list
#: and never will be: a caller that can lift a lock has no lock.
ENTRY_FIELDS = ("target", "literal", "aliases", "gender", "role", "kind")


def _apply_entry_patch(target, proposed, *, shown: str | None) -> str:
    """One proposed entry onto one file, through the same gate a UI edit goes through.

    Returns a short description of what was taken, for the event. An alias is *added* rather than
    replaced: an alias is a name the book has already used, and dropping one orphans every chapter
    that used it. Everything else the file does not already say is written, and `patch` refuses the
    parts a person locked — which arrives here as a refusal to report, not as a silent edit.
    """
    current, digest = entries.read(target)
    if proposed.term != current.term:
        raise entries.EntryError(
            f"{current.term}: the patch is about {proposed.term!r}, and a file is about one entry"
        )
    changes: dict = {}
    for field in ENTRY_FIELDS:
        got, want = getattr(current, field), getattr(proposed, field)
        if field == "aliases":
            want = tuple(dict.fromkeys(tuple(current.aliases) + tuple(proposed.aliases)))
        if want != got and want not in ("", (), None):
            changes[field] = want
    want_slots, have_slots = entries.body_slots(proposed.body), entries.body_slots(current.body)
    slots = {
        slot: want_slots[slot].strip()
        for slot in entries.AGENT_SLOTS
        if want_slots.get(slot, "").strip() and want_slots[slot].strip() != have_slots.get(slot, "").strip()
    }
    if not changes and not slots:
        return ""
    entries.patch(target, expect=shown or digest, slots=slots or None, **changes)
    said = ", ".join(sorted(changes))
    return f"{said}; sections: {', '.join(sorted(slots))}" if slots else said


def _append_new_lines(path, text: str, *, note: str) -> int:
    """Add the lines a proposed ledger or style card has that the real one does not. Never remove one.

    Written as a stamped block rather than merged into the file's own sections, for the same reason the
    `> new:` ledger is: an addition has to stay separable from what a person typed, or the next reader
    cannot tell a rule the operator wrote from one a model guessed in chapter 40.
    """
    try:
        have = path.read_text(encoding="utf-8") if path.exists() else ""
    except OSError:
        have = ""
    known = {line.strip() for line in have.splitlines() if line.strip()}
    added = [line for line in text.splitlines() if line.strip() and line.strip() not in known]
    if added:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"\n## {library_ledger.stamp()} — {note}\n")
            handle.write("\n".join(added).rstrip() + "\n")
    return len(added)


def _queue_librarian(db: DB, novel_id: int, chapter_id: int, *, from_agent: str) -> bool:
    """Ask the librarian to file what this chapter learned — once per chapter, and only once it is final.

    Not after every review round: a chapter still carrying blocking findings has names in it the fixer
    may rewrite, and the librarian files the book's names, not this candidate's. The dedupe is because
    the queue would otherwise run the same filing twice if a final chapter is ever re-reviewed, and a
    second pass would be measuring a library the first one changed — a librarian that sees its own last
    answer as the current state learns nothing and reports a quiet chapter forever.
    """
    # Once per final chapter, always: the librarian is the only thing that files a name a role
    # invented, and there is no second path that does it quietly instead.
    if db.conn.execute(
        "select 1 from jobs where type = 'library' and chapter_id = ? limit 1", (chapter_id,)
    ).fetchone():
        return False
    jobs.enqueue(db, "library", novel_id=novel_id, chapter_id=chapter_id, payload={"from_agent": from_agent})
    return True


def _review_number(db: DB, chapter_id: int) -> int:
    """Which review of this chapter this answer is, 1-based.

    Counted on the chapter and not on the translation, because every fix round stores a *new*
    candidate and a per-candidate counter restarts at 1 — which would make the fix-round bound
    unreachnable and the loop run until something was restarted. This run's own row is still
    `dispatched` while its answer is being applied, so the count of finished reviews is the number
    of reviews before this one.
    """
    prior = int(
        db.conn.execute(
            "select count(*) n from agent_runs where chapter_id = ? and role = 'reviewer' and state = 'done'",
            (chapter_id,),
        ).fetchone()["n"]
    )
    return prior + 1


def _store_fix(
    db: DB,
    store: Store,
    result: dict,
    stored,
    job,
    readback,
    usage: dict,
    events_path: str,
    moved: list[str],
) -> dict:
    """A fixer's edited draft is the next candidate, and the draft it edited stays readable.

    The object store is immutable and `chapters.current_translation` is the only thing that moves, so
    a fix round adds a row rather than editing one: the findings that prompted it still describe text
    that exists, and a reader who preferred the first draft can still be served it.

    The one answer that must not produce a candidate is *no edit at all*. The reviewer would report
    the same findings on it, the fixer would again change nothing, and the pair would loop until the
    round budget ran out — so "the fixer changed nothing" stalls the chapter with that sentence,
    which is what `loop.py` already does for the chat path after learning it the expensive way.
    """
    chapter_id = int(result["chapter_id"])
    chapter = repo.get_chapter(db, chapter_id)
    if chapter is None or not chapter["current_translation"]:
        return _refuse(db, result, stored, ["the chapter has no current translation to fix"], [])
    previous_id = int(chapter["current_translation"])
    previous = repo.get_translation(db, previous_id)
    novel_id = int(result["novel_id"] or 0) or int(chapter["novel_id"])
    text = readback.files["draft.md"]
    rounds = int(
        db.conn.execute(
            "select count(*) n from translations where chapter_id = ? and revision_id = ?",
            (chapter_id, int(stored["revision_id"])),
        ).fetchone()["n"]
    )

    if text.strip() == store.text_of(previous["target_path"]).strip():
        reason = "fixer made no change; the review would only repeat"
        repo.set_chapter_state(db, chapter_id, "stalled", reason)
        repo.finish_agent_run(
            db,
            str(result["job_id"]),
            state="done",
            reason=reason,
            events_path=events_path,
            translation_id=previous_id,
            files=sorted(readback.files),
            usage=usage,
        )
        _close_queue(db, stored, ok=True)
        db.event("fixer", reason, novel_id, chapter_id)
        return {"ok": True, "job_id": result["job_id"], "changed": False, "status": "stalled"}

    # Did the edit actually clear what the checker found? The finding is the checker's, so the checker
    # is what closes it: the same comparison over the edited text, and the findings stay open if the
    # characters are still there. A fixer's own assurance that it fixed something is not evidence.
    revision = (
        repo.get_revision(db, int(chapter["current_revision"])) if chapter["current_revision"] else None
    )
    source_text = (
        store.text_of(revision["extracted_text_path"])
        if revision is not None and revision["extracted_text_path"]
        else ""
    )
    residue = [
        p
        for p in (translate_contract.compare(source_text, text) if source_text else [])
        if p.get("kind") in translate_contract.EDITABLE_KINDS
    ]
    _, path = store.put_text("translations", novel_id, text)
    translation_id = repo.add_translation(
        db,
        chapter_id,
        int(stored["revision_id"]),
        model=f"pi:{result['role']}",
        prompt_version=f"agent:{str(stored['library_digest'])[:12]}",
        target_path=path,
        status="candidate",
        fix_rounds_used=rounds,
    )
    repo.set_current_translation(db, chapter_id, translation_id)
    if residue:
        # The characters are still in the text, so the finding is still true — now against this
        # candidate, which is the one a reader would be served. The checker's findings close when the
        # checker says they close, not when the fixer says the job is done.
        repo.add_findings(
            db,
            translation_id,
            0,
            [
                {
                    "severity": "blocking",
                    "kind": p["kind"],
                    "span": None,
                    "detail": p["detail"],
                    "source": "code",
                }
                for p in residue
            ],
        )
        repo.set_chapter_state(db, chapter_id, "fixer")
    else:
        repo.resolve_findings(db, previous_id, 0)
        repo.set_chapter_state(db, chapter_id, "reviewing")
    repo.set_translation_tokens(db, translation_id, usage["tokens_in"], usage["tokens_out"])
    repo.finish_agent_run(
        db,
        str(result["job_id"]),
        state="done",
        reason=f"edit accepted: candidate {translation_id} (was {previous_id})" + _moves(moved),
        events_path=events_path,
        translation_id=translation_id,
        files=sorted(readback.files),
        usage=usage,
    )
    # The chapter goes back to the reviewer, because a fix round that nobody re-reads is not a fix
    # round. `re_review` is in the payload so the queue says which reviews are verdicts and which are
    # checks on an edit.
    if residue:
        # Another round for the fixer rather than a review: the defect is the same one, it is exact, and
        # the reviewer would spend a whole model pass rediscovering what the comparison already knows.
        jobs.enqueue(
            db,
            "fix",
            novel_id=novel_id,
            chapter_id=chapter_id,
            payload={"from_agent": str(result["job_id"])[:12], "blocking": len(residue), "checker": True},
        )
    else:
        # The chapter goes back to the reviewer, because a fix round that nobody re-reads is not a fix
        # round. `re_review` is in the payload so the queue says which reviews are verdicts and which are
        # checks on an edit.
        jobs.enqueue(
            db,
            "review",
            novel_id=novel_id,
            chapter_id=chapter_id,
            payload={"from_agent": str(result["job_id"])[:12], "re_review": True},
        )
    _close_queue(db, stored, ok=True)
    db.event(
        "agent",
        f"fixer edited the draft: candidate {translation_id}, {usage['tokens_out']} tokens out"
        + ("; still untranslated: " + "; ".join(p["detail"] for p in residue[:2]) if residue else "")
        + _moves(moved),
        novel_id,
        chapter_id,
    )
    return {
        "ok": True,
        "job_id": result["job_id"],
        "changed": True,
        "translation_id": translation_id,
        "replaces": previous_id,
        "tokens": (usage["tokens_in"], usage["tokens_out"]),
    }


def _library_drift(store: Store, db: DB, novel_id: int | None, job) -> list[str]:
    """Library files the agent was shown that no longer say that, on the day the answer came back.

    Compared against the bytes in the *stored job*, which is the only record of what the agent was
    shown. Nothing here invalidates the draft: the decided spellings it was checked against came from
    the same snapshot, and a library that moved during a run is information about the run, not a
    defect in it. Silently re-checking a draft against a library that changed mid-flight is the
    failure this exists to prevent — the answer would be judged by rules the model never saw.
    """
    if novel_id is None:
        return []
    library = library_for(db, store, int(novel_id))
    moved = []
    for name, shown in sorted(job.files.items()):
        if not name.startswith(translate_contract.CAST_DIR):
            continue
        try:
            if library.text_of(name[len("library/") :]) != shown:
                moved.append(name)
        except OSError as e:  # a deleted entry is drift too, and saying why beats a stack trace
            moved.append(f"{name} ({type(e).__name__})")
    return moved


def _close_queue(db: DB, stored, *, ok: bool, reason: str = "") -> None:
    """Close the queue row the dispatch left open, if there was one.

    An agent run that never answers leaves its job `claimed`, and `jobs.release_stale` re-queues it —
    which is the intended failure. An answer that arrives must close it here, or the chapter is
    translated again on the next pass: the same 2 000 words, the same money, forever.
    """
    if stored["queue_job_id"] is None:
        return
    jobs.finish(db, int(stored["queue_job_id"]), ok=ok, error=reason or None)


def _thinking_note(usage: dict | None, problems: list) -> str:
    """The one refusal worth naming out loud: an answer that was all thinking.

    Measured on a real drafting run — 20 741 output tokens, `agent_settled`, and not one tool call: the
    model planned the adapter, ran out of room inside its own reasoning, and never wrote a file. The
    guest's refusal ("no out/adapter.py came back") is true but useless, because it does not distinguish
    a role that misunderstood its brief from one whose thinking ate the answer. `reasoning_tokens` does.
    """
    spent = int((usage or {}).get("reasoning_tokens") or 0)
    kinds = {p.get("kind") for p in problems if isinstance(p, dict)}
    if spent < 2000 or kinds - {"missing", "dispatch"}:
        return ""
    return (
        f" — the run spent {spent} tokens reasoning and wrote nothing, which is the shape of an answer"
        " eaten by its own thinking: lower this role's `--thinking`, or give it fewer pages"
    )


def _refuse(
    db: DB,
    result: dict,
    stored,
    problems: list,
    directives: list,
    *,
    events_path: str = "",
    usage: dict | None = None,
    kept: list[str] | None = None,
) -> dict:
    endpoint = str(result.get("model_error") or "").strip()
    if endpoint:
        # The box read this out of pi's own event stream: an endpoint that answers the model's call with a
        # 400 makes `pi` exit 0 having written nothing, so without it the whole account of a chapter that
        # was never asked anything is "no draft.md came back". It goes first, because it is the cause and
        # the missing files are its consequence — and it is a kind no fixer can edit, so it cannot be
        # mistaken for a draft with one thing to fix (rule 20's lesson).
        problems = [{"kind": "endpoint", "detail": endpoint[:400]}, *(problems or [])]
    detail = "; ".join(p["detail"] if isinstance(p, dict) else str(p) for p in (problems or ["refused"]))[
        :500
    ]
    novel_id = int(result.get("novel_id") or 0) or None
    chapter_id = int(result.get("chapter_id") or 0) or None
    repo.finish_agent_run(
        db,
        str(result["job_id"]),
        state="refused",
        reason=detail,
        events_path=events_path,
        files=kept or [],
        problems=[p if isinstance(p, dict) else {"kind": "dispatch", "detail": str(p)} for p in problems],
        directives=directives,
        usage=usage,
    )
    if chapter_id:
        repo.set_chapter_state(db, chapter_id, "failed", f"agent {result.get('role')}: {detail}"[:400])
    elif novel_id and result.get("role") in translate_contract.ADAPTER_ROLES:
        # A refused chapter keeps its previous text and its state; a refused *host* has nothing else to
        # be. This was measured, not guessed: a live drafting run spent 20 741 output tokens thinking,
        # wrote no file, and the guest refused it — the run was filed, the queue row closed, and the
        # novel sat in `drafting` forever, on a screen that said the system was still working on it.
        from app import adapter_loop  # local: adapter_result imports this module at load time

        keys = stored.keys() if hasattr(stored, "keys") else []
        queue_id = int(stored["queue_job_id"] or 0) if "queue_job_id" in keys else 0
        payload = dict((jobs.row(db, queue_id) or {}).get("payload") or {}) if queue_id else {}
        adapter_loop.park(
            db,
            novel_id,
            rounds=int(payload.get("round") or 1),
            findings=[{"kind": "missing", "detail": p} for p in problems if isinstance(p, dict)],
            site_id=str(payload.get("site_id") or ""),
            reason=f"{detail}{_thinking_note(usage, problems)}",
        )
    # `ok=True` closes the queue row even though the *draft* was refused: the run happened, was
    # judged, and its answer is filed. The chapter is `failed` and the operator re-queues it
    # deliberately; a refused draft going back to `ready` retries a model that already said no.
    _close_queue(db, stored, ok=True)
    db.event("agent", f"{result.get('role')} refused: {detail}", novel_id, chapter_id)
    return {"ok": False, "job_id": result["job_id"], "error": detail, "kept": kept or []}


def library_for(db: DB, store: Store, novel_id: int):
    """The novel's library, resolved by the same rule the UI uses.

    Kept here so the worker does not have to know that the root is `ARMARIUM_LIBRARY` or, failing
    that, a neighbour of the object store: two places deriving that path is two places that can
    disagree about where the cast lives, and the second one writes to a directory nobody reads.
    """
    novel = repo.get_novel(db, novel_id)
    return for_novel(
        _StoreRoot(store),
        novel_id,
        title=str(novel["title"]) if novel else "",
        recorded=repo.novel_library(db, novel_id),
    )


class _StoreRoot:
    """`layout.root_for(cfg)` wants a config; a Store is what the library root is derived from."""

    def __init__(self, store: Store) -> None:
        self.store_root = str(store.root)
        self.library_root = ""

    def __getattr__(self, _name: str) -> str:
        return ""


def _events_json(result: dict) -> str:
    return "\n".join(json.dumps(e, ensure_ascii=False, sort_keys=True) for e in result["events"]) + "\n"


def _keep(store: Store, novel_id: int | None, kind: str, text: str) -> str:
    if not text.strip():
        return ""
    _, path = store.put_text(kind, int(novel_id or 0), text, ext="jsonl")
    return path


def _moves(moved: list[str]) -> str:
    return "; " + "; ".join(moved) if moved else ""
