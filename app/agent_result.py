"""What comes back from the guest, and what it costs the app to believe it."""

from __future__ import annotations

import json
import time
from dataclasses import replace

from app import adapter_result, jobs, repo, translate_contract
from app.db import DB
from app.library import entries, for_novel
from app.library import index as library_index
from app.library import ledger as library_ledger
from app.library.layout import STYLE as LAYOUT_STYLE
from app.library.layout import LibraryPath
from app.store import Store
from app.translate_contract import Contract, check_dispatch, check_result, stored_job

CAST_PREFIX = translate_contract.CAST_DIR


def accept(db: DB, store: Store, data: dict, vm=None, *, sleep: object = time.sleep) -> dict:
    """Take one agent result. Answers the machine listener and leaves an event row either way."""
    try:
        result = check_result(data)
    except Contract as e:
        db.event("agent", f"rejected an envelope: {e}")
        return {"ok": False, "error": str(e)}

    with db.lock:
        stored = repo.get_agent_run(db, str(result["job_id"]))
    if stored is None:
        db.event("agent", f"rejected: no dispatched job {str(result['job_id'])[:12]}")
        return {
            "ok": False,
            "error": "unknown job",
            "agent_runs": [{"job_id": str(r["job_id"])[:12], "role": r["role"], "state": r["state"]} for r in repo.agent_runs(db, limit=5)],
        }
    for field in ("role", "novel_id", "chapter_id"):
        if result[field] != stored[field]:
            db.event(
                "agent",
                f"rejected: {str(result['job_id'])[:12]} claims {field}={result[field]!r}, the dispatch said {stored[field]!r}",
            )
            return {"ok": False, "error": f"the result does not match the dispatch's {field}"}

    novel_id = int(result["novel_id"] or 0) or None
    chapter_roles = result["role"] not in translate_contract.ADAPTER_ROLES
    job, error = _job_of(db, store, stored, result, chapter=chapter_roles)
    if error:
        return _refuse(db, result, stored, [error], [])
    moved: list[str] = check_dispatch(stored, result)
    if job is not None and novel_id is not None:
        names = _library_drift(store, db, novel_id, job)
        if names:
            moved = [*moved, f"{translate_contract.LIBRARY_MOVED}: {', '.join(names)}"]
    fatal = [m for m in moved if not m.startswith(translate_contract.LIBRARY_MOVED)]
    if fatal:
        return _refuse(db, result, stored, fatal, [])

    try:
        readback = translate_contract.read_back(job, result["files"])
    except (Contract, ValueError, TypeError) as e:
        return _refuse(db, result, stored, [f"the result could not be checked: {e}"], [])
    usage = translate_contract.usage(result["events"])
    events_path = _keep(store, novel_id, "agent_events", _events_json(result))

    only_editable = bool(readback.problems) and all(p.get("kind") in translate_contract.EDITABLE_KINDS for p in readback.problems)
    if not readback.ok and not (result["role"] == "translator" and only_editable):
        kept = [f"{rel}:{store.put_text('model_output', novel_id or 0, text)[1]}" for rel, text in sorted(readback.files.items())]
        out = _refuse(
            db,
            result,
            stored,
            readback.problems,
            readback.directives,
            events_path=events_path,
            usage=usage,
            kept=kept,
            note=_moves(moved),
        )
        # The run's own stored problems, so the retry and the note the retry is given cannot disagree
        # about what the refusal was. `stored` is what the run said before it was refused, which is
        # why this is read again — and a run row that has gone is a refusal that did not stick, so
        # there is nothing to retry it against.
        run = repo.get_agent_run(db, str(result["job_id"])) or {}
        _translate_again(db, result, run.get("problems") or [], run_revision=run.get("revision_id"))
        # A refused filing retries from inside `_refuse`, after the queue row is closed —
        # the same place every other refusal path goes through.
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
        return adapter_result.apply_draft(db, store, vm, result, stored, job, readback, usage, events_path, sleep=sleep)
    if result["role"] == "adapter_reviewer":
        return adapter_result.apply_review(db, store, vm, result, stored, job, readback, usage, events_path)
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
    """The job the result answers to, from the directory stored when it was dispatched."""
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
        jobs.enqueue(
            db,
            "review",
            novel_id=novel_id,
            chapter_id=chapter_id,
            payload={"from_agent": str(result["job_id"])[:12]},
        )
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
        said += "; " + ", ".join(f"{n['term']} → {n['target']}" for n in ledger["created"]) + " added to the cast"
    if ledger["owned"]:
        said += f"; {len(ledger['owned'])} name(s) already owned by another entry, skipped"
    if ledger["unparsed"]:
        preview = "; ".join(ledger["unparsed"][:3])
        said += f"; {len(ledger['unparsed'])} `> new:` line(s) not filed as a name ({preview})"
    db.event("agent", f"translator draft accepted: {said}" + _moves(moved), novel_id, chapter_id)
    return {
        "ok": True,
        "job_id": result["job_id"],
        "translation_id": translation_id,
        "tokens": (usage["tokens_in"], usage["tokens_out"]),
        "notes": readback.notes,
        "directives": len(readback.directives),
        "new_entries": [n["term"] for n in ledger["created"]],
        "unfiled_names": ledger["unparsed"],
    }


def _store_findings(db: DB, result: dict, stored, readback, usage: dict, events_path: str, novel_id: int | None) -> dict:
    """Findings from a reviewer agent, onto the chapter's current translation — and the verdict."""
    chapter_id = int(result["chapter_id"])
    chapter = repo.get_chapter(db, chapter_id)
    if chapter is None or not chapter["current_translation"]:
        return _refuse(db, result, stored, ["the chapter has no current translation to review"], [])
    novel_id = novel_id or int(chapter["novel_id"])
    translation_id = int(chapter["current_translation"])
    findings = translate_contract.findings_to_rows(readback.directives)
    # Scoped to the revision for the same reason the reviewer's posture is: the round budget is this
    # draft's to spend, and a chapter scraped into new text has spent none of it. No revision stored:
    # there is no text to scope to, and the chapter's whole history is the count.
    revision_id = int(chapter["current_revision"]) if chapter["current_revision"] else None
    iteration = review_number(db, chapter_id, revision_id)
    added = repo.add_findings(db, translation_id, iteration, findings) if findings else 0
    blocking = [f for f in findings if f["severity"] == "blocking"]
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
        # The state and the filing are one step: a crash between them leaves a `final` chapter
        # owed a librarian nobody queued, and the chapter gate holds the novel on exactly that.
        with db.write_transaction():
            repo.set_translation_status(db, translation_id, "final", verdict)
            repo.set_chapter_state(db, chapter_id, "final")
            queued = _queue_librarian(db, novel_id, chapter_id, from_agent=str(result["job_id"])[:12], translation_id=translation_id)
        status: str | None = "final"
    elif iteration - 1 >= rounds_allowed:
        status = "stalled"
        reason = f"{len(blocking)} blocking finding(s) after {iteration - 1} fix round(s)"
        repo.set_translation_status(db, translation_id, "stalled", verdict)
        repo.set_chapter_state(db, chapter_id, "stalled", reason)
    else:
        status = None
        repo.set_chapter_state(db, chapter_id, "fixer")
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
    """Apply a librarian's patch, one file at a time, and keep a record of every file not taken."""
    chapter_id = int(result["chapter_id"])
    chapter = repo.get_chapter(db, chapter_id)
    novel_id = int(result["novel_id"] or 0) or int(chapter["novel_id"])
    lib = library_for(db, store, novel_id)
    lib.ensure()
    applied: list[str] = []
    refused: list[str] = []
    unreadable = False

    for rel, text in sorted(readback.files.items()):
        inside = rel[len(translate_contract.LIBRARY_OUT) :] if rel.startswith(translate_contract.LIBRARY_OUT) else rel
        if not inside:
            continue
        try:
            target = lib.resolve(inside, write=True)
        except LibraryPath as e:
            refused.append(f"{rel}: {e}")
            continue
        # `resolve` takes the job's `library/` prefix off; judge the file by where it landed,
        # not by the doubled name a run that mirrored its input wrote.
        inside = lib.relative(target)
        if inside == LAYOUT_STYLE:
            added, lost = _append_new_lines(target, text, note=f"from the librarian, chapter {chapter['number']}")
            if lost:
                unreadable = True
                refused.append(
                    f"{rel}: an unpaired comment marker made {len(lost)} line(s) of this filing unreadable, and they are not on the card"
                )
            else:
                applied.append(f"{inside} (+{added} line(s))")
            continue
        try:
            proposed = entries.from_text(text)
        except (entries.EntryError, OSError, ValueError) as e:
            refused.append(f"{rel}: not an entry file ({e})")
            continue
        try:
            if target.exists():
                changed = _apply_entry_patch(target, proposed, shown=job.file_digests.get(f"{CAST_PREFIX}{target.name}"))
                applied.append(f"{inside} ({changed})" if changed else f"{inside} (already said)")
                continue
            owned = library_index.claims(db, novel_id, [proposed.term])
            if owned:
                refused.append(
                    f"{rel}: {proposed.term} belongs to {owned[proposed.term]}, and a second file is a second English name for one thing"
                )
                continue
            fresh = _agent_new_entry(proposed)
            digest = entries.write(target, fresh)
            library_index.sync(db, novel_id, fresh, digest=digest, path=lib.relative(target))
            applied.append(f"{inside} (new entry)")
        except (entries.EntryError, OSError, ValueError) as e:
            refused.append(f"{rel}: {e}")

    rebuilt = library_index.rebuild(db, novel_id, lib)
    # Two refusals go back to the queue. Every file refused, so nothing landed: let the retry bound
    # decide rather than mark the run `done` and let the gate call it settled — a filing with no
    # files at all is a no-op, not a refusal. And a comment marker that made lines unreadable, be it
    # the only file or not: the card is missing lines this chapter proved, and only a re-ask fills
    # them. The rest is recorded and left, because a lock a role cannot lift is not lifted twice.
    if refused and (not applied or unreadable):
        return _refuse(
            db,
            result,
            stored,
            [{"kind": "refused", "detail": r} for r in refused],
            [],
            events_path=events_path,
            usage=usage,
            note=_moves(moved) + (f"; {len(applied)} file(s) landed before this" if applied else ""),
        )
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
    fresh = repo.get_chapter(db, chapter_id)
    if fresh is not None and str(fresh["state"]) == "final" and fresh["current_translation"]:
        # The chapter may have been re-translated while this filing was out: the draft it
        # filed is then not the current one, and the current draft is owed its own filing.
        _queue_librarian(
            db,
            novel_id,
            chapter_id,
            from_agent=str(result["job_id"])[:12],
            translation_id=int(fresh["current_translation"]),
        )
    return {
        "ok": True,
        "job_id": result["job_id"],
        "applied": applied,
        "refused": refused,
        "index": rebuilt,
    }


def _agent_new_entry(proposed) -> entries.Entry:
    """A new card as an agent may write it: `## who` only, and no locks — a proposal is not a decision.

    Counters and unknown frontmatter go too: the agent has seen one chapter, so it cannot
    have counted mentions, and a key the format does not know is not its to write."""
    who = entries.body_slots(proposed.body).get("who", "").strip()
    return replace(
        proposed,
        locked=(),
        first_seen=None,
        last_seen=None,
        mentions=0,
        extra={},
        body=f"## who\n{who}" if who else "",
    )


ENTRY_FIELDS = ("target", "literal", "aliases", "gender", "role", "kind")


def _apply_entry_patch(target, proposed, *, shown: str | None) -> str:
    """One proposed entry onto one file, through the same gate a UI edit goes through."""
    current, digest = entries.read(target)
    if proposed.term != current.term:
        raise entries.EntryError(f"{current.term}: the patch is about {proposed.term!r}, and a file is about one entry")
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


def _closes_at(text: str, opener: int) -> int:
    """Where the `-->` that closes the comment opened at `opener` is, or -1.

    A closer counts on the opener's own line, or wherever it ends one: `<!-- stamp -->` and a stamp
    whose `-->` closes a later line are comments, and 金丹期 --> Golden Core stage is an arrow — a
    closer that runs on into a rule is closing nothing, and taking it for one would eat the rule
    above it and append the half that followed as a line nobody wrote.
    """
    line_end = text.find("\n", opener)
    at = opener
    while (at := text.find("-->", at)) >= 0:
        if line_end < 0 or at < line_end or not text[at + len("-->") :].split("\n", 1)[0].strip():
            return at
        at += len("-->")
    return -1


def _strip_html_comments(text: str) -> tuple[str, list[str]]:
    """The text with every HTML comment taken out, and the lines a comment marker made unreadable.

    A comment goes wherever it sits — a stamp glued to the end of a rule is still a stamp. What
    comes back second is what the app cannot vouch for: the lines under an opener nothing closes,
    and the text a `-->` with no `<!--` to open took with it. Nothing a rule says starts with a
    closing tag, and mid-line one is an arrow, so a leftover is only ever at the head of a line.

    The remainder of the line an unclosed opener sat on is not among them: that is the comment's own
    text, an inline stamp that ran past its `-->`, not a line the agent started.
    """
    out: list[str] = []
    untaken: list[str] = []
    pos = 0
    while True:
        opener = text.find("<!--", pos)
        if opener < 0:
            out.append(text[pos:])
            break
        closer = _closes_at(text, opener)
        if closer < 0:
            out.append(text[pos:opener])
            _, sep, rest = text[opener + len("<!--") :].partition("\n")
            if sep:
                for line in rest.splitlines():
                    if line.strip():
                        untaken.append(line.strip())
            break
        out.append(text[pos:opener])
        pos = closer + len("-->")
    clean: list[str] = []
    for line in "".join(out).splitlines(keepends=True):
        head = line.lstrip()
        if not head.startswith("-->"):
            clean.append(line)
            continue
        after = head[len("-->") :].split("\n", 1)[0].strip()
        if after:
            untaken.append(after)
    return "".join(clean), untaken


def _append_new_lines(path, text: str, *, note: str) -> tuple[int, list[str]]:
    """Add the lines a proposed ledger or style card has that the real one does not. Never remove one.

    An HTML comment is not a line of a card, and a line keeps the shape the filing gave it: the
    indent under a rule is what makes its second line part of it.

    Returns the lines added, and the lines an unpaired comment marker made unreadable. Those are not
    taken either: one the card does not have is a line that went missing, and the caller refuses the
    file for it rather than file a card with a hole in it and call the filing applied.
    """
    content, untaken = _strip_html_comments(text)
    try:
        have = path.read_text(encoding="utf-8") if path.exists() else ""
    except OSError:
        have = ""
    known = {line.strip() for line in have.splitlines() if line.strip()}
    added = []
    for line in content.splitlines():
        stripped = line.strip()
        if stripped and stripped not in known:
            added.append(line.rstrip())
    lost = [line for line in untaken if line not in known]
    if lost:
        return 0, lost
    if added:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"\n## {library_ledger.stamp()} — {note}\n")
            handle.write("\n".join(added) + "\n")
    return len(added), []


def _queue_librarian(db: DB, novel_id: int, chapter_id: int, *, from_agent: str, translation_id: int | None = None) -> bool:
    """Ask the librarian to file what this chapter learned — once it is final, one filing
    in flight per chapter. A filing already queued or claimed, or a librarian run already
    out on the guest, holds the ask: the brief is built from the chapter's current draft
    at dispatch, so the filing in flight files whatever draft the chapter then has, and
    its completion re-asks for the draft the chapter has then. A done filing for this
    draft holds, checked first; a failed or parked filing for this draft is then revived
    in place, re-stamped to this draft, not duplicated. A filing with no draft named in
    its payload is never revived for a draft: it is left as it was and a fresh filing is
    queued, so the new row's payload names the draft it files."""

    def _for_translation(row) -> int | None:
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except ValueError:
            return None
        value = payload.get("translation_id") if isinstance(payload, dict) else None
        return int(value) if isinstance(value, int) and not isinstance(value, bool) else None

    rows = list(
        db.conn.execute(
            "select id, state, payload_json from jobs where type = 'library' and chapter_id = ? order by id desc",
            (chapter_id,),
        )
    )
    if any(row["state"] in ("ready", "claimed") for row in rows):
        return False
    if db.conn.execute(
        "select 1 from agent_runs where chapter_id = ? and role = 'librarian' and state in ('dispatched', 'running') limit 1",
        (chapter_id,),
    ).fetchone():
        return False
    if translation_id is not None and any(row["state"] == "done" and _for_translation(row) == translation_id for row in rows):
        return False
    if translation_id is not None:
        for row in rows:
            if row["state"] in ("failed", "parked") and _for_translation(row) == translation_id:
                payload = {"from_agent": from_agent, "translation_id": int(translation_id)}
                revived = db.changed(
                    "update jobs set state = 'ready', claimed_by = null, claimed_at = null, finished_at = null, "
                    "last_error = null, not_before = null, attempts = 0, payload_json = ? "
                    "where id = ? and state in ('failed', 'parked')",
                    (json.dumps(payload, ensure_ascii=False), int(row["id"])),
                )
                return revived == 1
    payload: dict = {"from_agent": from_agent}
    if translation_id is not None:
        payload["translation_id"] = int(translation_id)
    queued = jobs.enqueue(db, "library", novel_id=novel_id, chapter_id=chapter_id, payload=payload)
    return queued is not None


def review_number(db: DB, chapter_id: int, revision_id: int | None = None) -> int:
    """Which review of this chapter this answer is, 1-based.

    Also the number of the review about to be dispatched: the run being answered is not `done`
    yet, so the count is the same before and after.

    `revision_id` scopes the count to one text. A chapter re-scraped into a new revision is a new
    draft owed a strict first review, and the chapter's whole history would tell it otherwise.
    """
    sql = "select count(*) n from agent_runs where chapter_id = ? and role = 'reviewer' and state = 'done'"
    args: tuple = (chapter_id,)
    if revision_id is not None:
        sql += " and revision_id = ?"
        args += (int(revision_id),)
    prior = int(db.conn.execute(sql, args).fetchone()["n"])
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
    """A fixer's edited draft is the next candidate, and the draft it edited stays readable."""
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

    revision = repo.get_revision(db, int(chapter["current_revision"])) if chapter["current_revision"] else None
    source_text = store.text_of(revision["extracted_text_path"]) if revision is not None and revision["extracted_text_path"] else ""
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
    if residue:
        jobs.enqueue(
            db,
            "fix",
            novel_id=novel_id,
            chapter_id=chapter_id,
            payload={"from_agent": str(result["job_id"])[:12], "blocking": len(residue), "checker": True},
        )
    else:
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
    if novel_id is None:
        return []
    library = library_for(db, store, int(novel_id))
    moved = []
    for name, shown in sorted(job.files.items()):
        if not name.startswith(translate_contract.CAST_DIR):
            continue
        try:
            if library.text_of(name) != shown:
                moved.append(name)
        except OSError as e:
            moved.append(f"{name} ({type(e).__name__})")
    return moved


def _close_queue(db: DB, stored, *, ok: bool, reason: str = "") -> None:
    """Close the queue row the dispatch left open, if there was one."""
    if stored["queue_job_id"] is None:
        return
    jobs.finish(db, int(stored["queue_job_id"]), ok=ok, error=reason or None)


# A draft refused for its *shape* — the paragraph count, or a length far under the source — is one
# more draft away from being a chapter, and the chapter is not lost to it. Anything else (a name left
# Chinese, a marker that leaked, a title that will not settle) is the model not understanding the
# job, and a second attempt at the same misunderstanding costs a run and buys nothing.
SHAPE_KINDS = frozenset({"paragraphs", "short"})
#: The default for the `shape_retries` setting. A bound on how many drafts a chapter gets is the
#: operator's to move, so it is read from the settings and this is only the floor.
SHAPE_RETRIES = 2


def _retry_bound(db: DB, key: str, default: int) -> int:
    """A retry bound from the provider setting, or `default` when it is absent or unusable."""
    provider = db.setting("provider")
    if not isinstance(provider, dict):
        return default
    value = provider.get(key)
    if value is None or isinstance(value, bool):
        return default
    try:
        return max(0, int(value))
    except TypeError, ValueError, OverflowError:
        return default


def shape_retries(db: DB) -> int:
    """How many more drafts a chapter refused for its shape gets. 0 never re-asks."""
    return _retry_bound(db, "shape_retries", SHAPE_RETRIES)


#: The default for the `librarian_retries` setting: how many more filings a refused librarian is
#: asked for. A filing that comes back bad twice is the model not understanding the job — the
#: same bet `shape_retries` makes about a draft — so the bound is the operator's to move.
LIBRARIAN_RETRIES = 2


def librarian_retries(db: DB) -> int:
    """How many more filings a refused librarian gets. 0 never re-asks."""
    return _retry_bound(db, "librarian_retries", LIBRARIAN_RETRIES)


#: What a draft refused for its shape is told, one sentence per thing it got wrong. The advice has to
#: match the refusal: a draft that was short is not going to learn anything about paragraph breaks.
SHAPE_ADVICE = {
    "paragraphs": "One paragraph of chapter.md is one paragraph of draft.md, and a line as short as "
    "哞！ is still a paragraph: two of them side by side stay two paragraphs.",
    "short": "The draft is the whole chapter: every paragraph of chapter.md is translated in full, and none of them is summarised away.",
}


def shape_problems(problems: list) -> bool:
    """Was every refusal about the draft's shape? One question, asked by the retry and by the note."""
    kinds = {str(p.get("kind") or "") for p in problems if isinstance(p, dict)}
    return bool(kinds) and kinds <= SHAPE_KINDS


def shape_note(problems: list) -> str:
    """The advice for exactly the shape problems in `problems`, in a fixed order so it reads the same."""
    kinds = {str(p.get("kind") or "") for p in problems if isinstance(p, dict)}
    return " ".join(SHAPE_ADVICE[k] for k in ("paragraphs", "short") if k in kinds)


#: A run the router stopped wrote no file at all, so the readback's "nothing came back" is the
#: refusal's consequence and not a second, independent verdict on the chapter.
NO_OUTPUT_KINDS = frozenset({"missing", "empty"})


def endpoint_outage(problems: list) -> bool:
    """Was this run stopped by the model router rather than by anything about the chapter?

    The router's own sentence arrives as an `endpoint` problem beside whatever the readback found
    missing: a model that is not served refuses every call, the run writes nothing, and the
    readback reports that too. It is one fact about the provider. Charging it to the chapter is how
    a router that changes what it serves turns a whole novel into failed chapters it did nothing to
    earn — and a chapter marked `failed` is a chapter a person has to go and click.

    Only a run that produced *nothing* is an outage. An endpoint refusal beside a draft that came
    back and was refused for its own reasons is a real refusal of a real draft, and stays one.
    """
    kinds = {str(p.get("kind") or "") for p in problems if isinstance(p, dict)}
    return "endpoint" in kinds and kinds <= {"endpoint", *NO_OUTPUT_KINDS}


def dispatch_failure(problems: list) -> bool:
    """Was this refusal a dispatch or envelope failure rather than anything about the filing?

    `_refuse` stamps every non-dict problem — a stored job for another chapter, a readback
    that would not check — as kind `dispatch`. Such a refusal says nothing about the filing
    the retry is being given, and naming it as advice would send the retry after the wrong
    thing."""
    return any(str(p.get("kind") or "") == "dispatch" for p in problems if isinstance(p, dict))


#: How long a chapter waits before the queue asks again after the router stopped its run. Short:
#: the loop's own gate is what decides whether to dispatch, and this is only what keeps a router
#: that answers `ok` to the app and `404` to the guest from being asked twice a second.
OUTAGE_RETRY_S = 60.0


def _hand_back(db: DB, stored, reason: str) -> None:
    """Give a chapter's queued work back after the router stopped its run, bounded like a silent one.

    From the queue's side this is the same event `drain.reap` handles: a run was sent and produced
    no answer. So it is the same bound — `agent_redispatch` more tries, then a person — and a
    provider that is never coming back ends up parked with the router's sentence as the reason,
    rather than a novel's chapters each written off for it.
    """
    if stored["queue_job_id"] is None:
        return
    queue_id = int(stored["queue_job_id"])
    # One transaction, as `drain.reap` runs the same sequence: the state check and the hand-back
    # are one decision, and between the two an answer or another actor deciding the row must not
    # be clobbered — `jobs.park` carries no state guard of its own.
    with db.write_transaction():
        job = jobs.row(db, queue_id)
        if job is None or job["state"] not in ("done", "claimed"):
            return
        again = translate_contract.redispatches(db.setting("provider"))
        if int(job["attempts"] or 0) > again:
            jobs.park(db, queue_id, reason)
            return
        jobs.redo(db, queue_id, reason=reason, not_before=repo.now() + OUTAGE_RETRY_S)


def _library_again(db: DB, stored, detail: str) -> None:
    """Give a refused filing back to the queue, bounded like a silent run.

    The chapter's translation is final and stays final — a bad filing is not a verdict on the
    chapter — so unlike every other refusal this marks nothing failed. The filing is re-asked
    with the refusal as the row's reason, and the brief reads it back (see `agent_loop._task_note`),
    up to `librarian_retries` times; past the bound the row parks and the chapter gate holds the
    novel on it until a person resumes — the same quiet window a stalled chapter holds.
    """
    said = f"the librarian's filing was refused: {detail}" if detail else "the librarian's filing was refused"
    if stored["queue_job_id"] is None:
        # No queue row to hand back: enqueue a fresh filing, bounded by refused runs so a
        # dispatch with no row cannot retry for ever.
        chapter_id, novel_id = int(stored["chapter_id"] or 0), int(stored["novel_id"] or 0)
        if not chapter_id or not novel_id:
            return
        chapter = repo.get_chapter(db, chapter_id)
        if chapter is None:
            return
        translation_id = int(chapter["current_translation"]) if chapter["current_translation"] else None
        revision_id = int(chapter["current_revision"]) if chapter["current_revision"] else None
        # Bound this source text, not the chapter's whole history: refusals of an older
        # revision are a different text's filing, and counting them would spend a new
        # draft's retries before it ever went out.
        tried = int(
            db.conn.execute(
                "select count(*) from agent_runs where chapter_id = ? and role = 'librarian' and state = 'refused'"
                + (" and revision_id = ?" if revision_id else ""),
                (chapter_id, revision_id) if revision_id else (chapter_id,),
            ).fetchone()[0]
        )
        if tried > librarian_retries(db):
            # Leave a parked row as the lever out: with no queue row, the bound has
            # nowhere to park, and the gate would hold the novel with nothing to resume.
            if _queue_librarian(db, novel_id, chapter_id, from_agent=str(stored.get("job_id") or "")[:12], translation_id=translation_id):
                row = db.conn.execute(
                    "select id from jobs where type = 'library' and chapter_id = ? and state = 'ready' order by id desc limit 1",
                    (chapter_id,),
                ).fetchone()
                if row is not None:
                    db.changed(
                        "update jobs set state = 'parked', last_error = ?, finished_at = ? where id = ? and state = 'ready'",
                        (said, repo.now(), int(row["id"])),
                    )
                db.event("library", f"{said}; parked for a person after {tried} refusals", novel_id, chapter_id)
            else:
                db.event("library", f"{said}; no queue row to park after {tried} refusals", novel_id, chapter_id)
            return
        if _queue_librarian(db, novel_id, chapter_id, from_agent=str(stored.get("job_id") or "")[:12], translation_id=translation_id):
            db.event("library", f"{said}; filing again", novel_id, chapter_id)
        return
    queue_id = int(stored["queue_job_id"])
    # One transaction, as `_hand_back` runs the same sequence: the state check and the re-ask are
    # one decision, and between the two an answer or another actor deciding the row must not be
    # clobbered.
    with db.write_transaction():
        job = jobs.row(db, queue_id)
        if job is None or job["state"] not in ("done", "claimed"):
            return
        bound = librarian_retries(db)
        tried = int(job["attempts"] or 0)
        if tried > bound:
            jobs.park(db, queue_id, said)
            db.event("library", f"{said}; parked for a person after {bound} re-asks", stored["novel_id"], stored["chapter_id"])
            return
        jobs.redo(db, queue_id, reason=said)
        db.event("library", f"{said}; filing again, {tried + 1} of {bound + 1}", stored["novel_id"], stored["chapter_id"])


def _translate_again(db: DB, result: dict, problems: list, *, run_revision: int | None = None) -> None:
    """Queue one more translation of a chapter whose draft was refused for its shape.

    Called after the refusal is recorded, so the queue row is already closed and the draft is already
    in the store. The budget counts the translate jobs of this chapter's *current* revision made since
    its last accepted translation — the same scope the redraft note is read in, so a re-scrape or a
    re-translation starts a fresh budget. Every refusal is still an event, and the chapter goes back to
    `extracted` rather than sitting `failed` behind a queued job; past the bound it stays failed and the
    events say how many times and why.

    A refusal for a revision the chapter has left is not retried: it is advice about the text the run
    was dispatched for, and a chapter re-scraped since has its own text and its own queue.
    """
    if str(result.get("role") or "") != "translator":
        return
    if not shape_problems(problems):
        return
    chapter_id = int(result.get("chapter_id") or 0)
    novel_id = int(result.get("novel_id") or 0)
    if not chapter_id or not novel_id:
        return
    row = db.conn.execute("select current_revision, failure_reason from chapters where id = ?", (chapter_id,)).fetchone()
    if row is None:
        return
    revision = int(row["current_revision"] or 0)
    if run_revision is not None and int(run_revision) != revision:
        return
    # The count is the queue rows and not `agent_runs`: a retry of an identical brief carries the
    # same job identity, and the run row it replaces takes the refusal it answers with it. A job that
    # never said which revision it was for counts too, because it is an attempt at this chapter's text
    # whatever it claims and not counting it is how the bound quietly becomes one retry longer.
    # Only the jobs since this revision's last accepted translation count: a job that stored a draft is
    # the chapter's history, not an attempt at the draft being refused now, and counting it would leave
    # a chapter translated once one retry shorter.
    stored = db.conn.execute("select max(created_at) from translations where revision_id = ?", (revision,)).fetchone()[0]
    query = (
        "select count(*) from jobs where type = 'translate' and chapter_id = ? "
        "and (json_extract(payload_json, '$.revision') is null or json_extract(payload_json, '$.revision') = ?)"
    )
    args: list = [chapter_id, revision]
    if stored is not None:
        query += " and created_at > ?"
        args.append(stored)
    tried = int(db.conn.execute(query, tuple(args)).fetchone()[0])
    bound = shape_retries(db)
    if tried > bound:
        return
    detail = "; ".join(d for d in (str(p.get("detail") or "").strip() for p in problems if isinstance(p, dict)) if d)
    said = f"translator refused a draft for its shape ({detail})" if detail else "translator refused a draft for its shape"
    queued = jobs.enqueue(
        db,
        "translate",
        novel_id=novel_id,
        chapter_id=chapter_id,
        payload={"retry_of": str(result["job_id"]), "revision": revision},
    )
    if queued is None:
        # `enqueue` is idempotent, and re-stating a chapter that is already in the queue as
        # `extracted` leaves it waiting on a job nobody queued.
        return
    # The refusal is why the chapter is not final, and this call runs a moment after the one that
    # wrote it: the row keeps that and gains what happens next, rather than being told only that
    # something is happening.
    prior = str(row["failure_reason"] or "").strip()
    repo.set_chapter_state(db, chapter_id, "extracted", reason=f"{prior}; translating again" if prior else said)
    db.event(
        "agent",
        f"{said}; translating again, {tried + 1} of {bound + 1}",
        novel_id,
        chapter_id,
    )


def _thinking_note(usage: dict | None, problems: list) -> str:
    """The one refusal worth naming out loud: an answer that was all thinking."""
    spent = int((usage or {}).get("reasoning_tokens") or 0)
    kinds = {p.get("kind") for p in problems if isinstance(p, dict)}
    if spent < 2000 or kinds - {"missing", "dispatch"}:
        return ""
    return (
        f" — the run spent {spent} tokens reasoning and wrote nothing: give it fewer pages, or a model that answers inside the output limit"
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
    note: str = "",
) -> dict:
    endpoint = str(result.get("model_error") or "").strip()
    if endpoint:
        problems = [{"kind": "endpoint", "detail": endpoint}, *(problems or [])]
    detail = "; ".join(p["detail"] if isinstance(p, dict) else str(p) for p in (problems or ["refused"]))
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
    outage = endpoint_outage(problems)
    if outage:
        # The router stopped the run, so the chapter is left exactly as it was and the work goes
        # back to the queue. Nothing here is a verdict on the chapter, and writing one is how a
        # router outage becomes two hundred chapters a person has to retry by hand.
        _hand_back(db, stored, f"the model router stopped this run: {detail}")
    elif chapter_id and str(result.get("role") or "") != "librarian":
        repo.set_chapter_state(db, chapter_id, "failed", f"agent {result.get('role')}: {detail}")
    # A refused librarian skips both: the chapter's translation is final and stays final.
    # `_library_again` gives the filing its retries, and a filing that gives up parks for a
    # person — the chapter gate holds the novel on it exactly as it holds on a stalled chapter.
    elif novel_id and result.get("role") in translate_contract.ADAPTER_ROLES:
        from app import adapter_loop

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
    if not outage:
        _close_queue(db, stored, ok=True)
        # A refused filing retries the filing, not the chapter, and this is the one place
        # every refusal path passes through — the early returns included.
        if str(result.get("role") or "") == "librarian":
            _library_again(db, stored, detail)
    db.event(
        "agent",
        (
            f"{result.get('role')} stopped by the model router, chapter left as it was: {detail}"
            if outage
            else f"{result.get('role')} refused: {detail}"
        )
        + note,
        novel_id,
        chapter_id,
    )
    return {"ok": False, "job_id": result["job_id"], "error": detail, "kept": kept or []}


def library_for(db: DB, store: Store, novel_id: int):
    """The novel's library, resolved by the same rule the UI uses."""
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
