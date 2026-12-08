"""The convergence loop: translate -> review -> fix (as edits) -> review.

Terminates on "no blocking findings" or on the configured fix_rounds (a setting; raise it
as far as you like). When rounds run out with findings left, the chapter is `stalled`: it
keeps its best translation and stores the reviewer's residual findings verbatim, surfaced
in the UI and never dropped.

Every accepted candidate is an immutable translation row; the chapter's
`current_translation` pointer moves. That is what makes a bad round recoverable and a
"rename this name everywhere" a pointer move plus a re-render.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from app import repo
from app.db import DB
from app.llm import LLModelError
from app.pipeline import anomaly as anomaly_mod
from app.pipeline import glossary as glossary_mod
from app.pipeline import prompts
from app.pipeline.fixer import apply_edits
from app.pipeline.parse import ParseError, parse_fix, parse_review, parse_translation, resolve_spans
from app.pipeline.prompts import Context
from app.pipeline.pronouns import attribute, attribute_english, conflicts
from app.store import Store
from app.text import chunks

log_none: Callable[[str], None] = lambda _m: None  # noqa: E731


@dataclass
class LoopResult:
    chapter_id: int
    status: str = "failed"  # final | stalled | rejected | failed
    translation_id: int | None = None
    rounds: int = 0
    blocking: int = 0
    findings: list[dict] = field(default_factory=list)
    annotations: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    anomalies: list[dict] = field(default_factory=list)
    reason: str | None = None
    verdicts: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "chapter_id": self.chapter_id,
            "status": self.status,
            "translation_id": self.translation_id,
            "rounds": self.rounds,
            "blocking": self.blocking,
            "annotations": self.annotations,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "anomalies": self.anomalies,
            "reason": self.reason,
            "verdicts": self.verdicts,
        }


def build_context(
    db: DB,
    store: Store,
    novel_id: int,
    chapter_id: int,
    source_text: str,
    *,
    previous: int = prompts.PREV_CHAPTERS,
) -> Context:
    novel = repo.get_novel(db, novel_id)
    chapter = repo.get_chapter(db, chapter_id)
    prev: list[tuple[str, str]] = []
    for row in repo.chapters_in_order(db, novel_id, states=("final", "stalled")):
        if chapter["number"] is None or row["number"] is None or row["id"] == chapter_id:
            continue
        if row["number"] >= chapter["number"]:
            break
        src = store.text_of(_extract_path(db, row))
        tgt = store.text_of(_translation_path(db, row))
        if src or tgt:
            prev.append((src, tgt))
    prev = prev[-previous:]
    syn = [r["summary"] for r in repo.recent_synopses(db, novel_id, limit=3)]
    evidence = [dict(r) for r in repo.pronoun_index(db, novel_id)]
    return Context(
        source_text=source_text,
        novel_title=novel["title"] if novel else None,
        chapter_number=chapter["number"],
        chapter_title=chapter["title"],
        glossary=prompts.glossary_block(repo.glossary_rows(db, novel_id)),
        synopses=syn,
        previous=prev,
        pronoun_evidence=evidence or None,
        # None unless the operator sets `context_chars`: previous chapters go in whole.
        neighbour_chars=db.setting("context_chars"),
    )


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


def _keep_raw(db: DB, store: Store, novel_id: int, chapter_id: int, role: str, raw: str) -> str:
    """Keep a model answer we could not read, and say where it went.

    The rule for this whole system is that nothing is thrown away: an answer that will not
    parse is the one piece of evidence an operator needs, and re-asking changes the subject.
    """
    if not raw.strip():
        return ""
    try:
        _, path = store.put_text("model_output", novel_id, f"role: {role}\n\n{raw}")
    except OSError:
        return " (and its raw output could not be stored)"
    db.event("parse", f"{role} output kept unparsed at {path}", novel_id, chapter_id)
    return f" — raw output kept at {path}"


FORMAT_REMINDER = (
    "Your previous answer could not be read: {reason} Send the same content again as "
    "exactly one JSON object and nothing else — no prose, no code fences — and escape "
    'every double quote and newline inside a string (", \n).'
)


def _ask_json(db, store, llm, role, lang, ctx, result, log, parse_fn, novel_id, chapter_id) -> dict:
    """One model call whose answer must be JSON, with exactly one repair attempt.

    Real answers break in ways no parser can promise to cover — an unescaped double quote
    inside a quoted source span desynchronises any scanner you care to write, and a model
    that notices its own JSON looks wrong tends to append a second JSON object. One
    mechanically worded re-ask fixes nearly all of it. If the second answer is also
    unreadable, both are stored and the chapter says so: a chapter is never published on a
    guess, and never published without its reviewer having been read.
    """
    raw = _chat(llm, role, lang, ctx, result, log)
    try:
        data = parse_fn(raw)
    except ParseError as first:
        log(f"{role}: answer was unreadable ({str(first)[:90]}); re-asking for strict JSON")
        kept = _keep_raw(db, store, novel_id, chapter_id, role, raw)
        again = _chat(
            llm,
            role,
            lang,
            ctx,
            result,
            log,
            extra_user=FORMAT_REMINDER.format(reason=str(first)[:200] + "."),
        ).strip()
        try:
            data = parse_fn(again)
        except ParseError as second:
            raise ParseError(
                f"{second} (re-asked once for strict JSON and it failed again; first answer{kept})"
            ) from second
        log(f"{role}: second answer parsed — this candidate came from a re-ask, not the first write")
        return data
    _note(log, role, data)
    return data


def _note(log, role: str, data: dict) -> None:
    """A parse rescue (fences, control characters, a cut-off tail) goes on the chapter:
    the answer was readable, but not as written."""
    if data.get("parse_note"):
        log(f"{role}: {data['parse_note']}")


def _chat(
    llm, role: str, lang: str, ctx: Context, result: LoopResult, log, *, extra_user: str | None = None
) -> str:
    msgs = prompts.messages(role, lang, ctx)
    if extra_user:
        msgs = msgs + [{"role": "user", "content": extra_user}]
    # No per-role output cap: the transport asks for everything the model's own context
    # window leaves free. A cap here is what turns a long review into a clipped JSON
    # document, and clipping the answer is a capability cut.
    c = llm.chat(msgs, role=role)
    result.tokens_in += c.tokens_in
    result.tokens_out += c.tokens_out
    extra = f", {c.reasoning_tokens} reasoning" if c.reasoning_tokens else ""
    # name the model only when a role override moved it off the configured default, so the
    # log never reads as though four roles ran on four models when they did not
    base = getattr(llm.provider, "model", "")
    via = f" via {c.model}" if c.model and c.model != base else ""
    log(f"{role}: {c.tokens_in} in / {c.tokens_out} out{extra}{via} ({c.latency_ms} ms)")
    if getattr(c, "note", ""):
        # e.g. it had to be translated without reasoning after the model spent its whole
        # output budget thinking: a different model behaviour, so it goes on the record
        log(c.note)
    if c.finish_reason == "length":
        # Every role answers with one JSON document; a cut-off one is not parseable. With
        # the budget set to the whole window this means the model itself stopped early
        # (or the window is smaller than it claims), so name the number.
        raise ParseError(
            f"model output was cut off at {c.budget} output tokens (finish_reason=length): "
            f"the {role}'s answer did not fit the context window"
        )
    return c.text


def _translate(
    db: DB,
    store: Store,
    llm,
    lang: str,
    ctx: Context,
    source: str,
    result: LoopResult,
    log,
    novel_id: int,
    chapter_id: int,
) -> tuple[str, dict]:
    """Render the chapter, in one call or several.

    A whole chapter in one answer is the biggest ask the system makes and the one models
    handle worst — output length, not input length, is what makes a translation drift. On
    the real router a 128-paragraph chapter asked for in one go cost 125 000 output tokens
    over four fix rounds and parked anyway. So a long chapter is rendered in segments: each
    call still receives the entire chapter and the previous chapters, and is asked for one
    delimited span, plus the English produced so far so names and register carry over.

    `translate_chunk_words` is the size of the ask (0 = one call, the whole chapter, which
    is what a short chapter gets anyway). Annotations are span text rather than offsets, so
    the pieces merge by concatenation; the reviewer and fixer still see the whole chapter,
    because they answer with findings and edits, not with prose.
    """
    target = int(db.setting("translate_chunk_words") or 0)
    plan = chunks.plan(source, target_words=target)
    if len(plan) > 1:
        log(
            f"translating in {len(plan)} segment(s) of ~{target} words "
            f"({', '.join(str(c.words) for c in plan)} estimated)"
        )
    paragraphs = source.split("\n\n")
    pieces: list[str] = []
    anns: list[dict] = []
    candidates: list[dict] = []
    notes: list[str] = []
    for chunk in plan:
        if len(plan) > 1:
            ctx.segment = chunk.text
            ctx.marked_source = prompts.mark(paragraphs, chunk.first, chunk.last)
            ctx.segment_label = chunk.label
            ctx.translated = "\n\n".join(pieces) or None
        parsed = _ask_json(
            db, store, llm, "translator", lang, ctx, result, log, parse_translation, novel_id, chapter_id
        )
        piece = parsed["text"].strip()
        got = len([p for p in piece.split("\n\n") if p.strip()])
        want = len([p for p in chunk.text.split("\n\n") if p.strip()])
        if got != want:
            # The contract says 1:1. When it comes back otherwise the chapter will read as
            # merged or split prose, and that has to be on the record where the reader will
            # look at it, not discovered later by comparing paragraph counts.
            log(f"segment {chunk.label}: {want} paragraphs came back as {got}")
        pieces.append(piece)
        anns.extend(parsed["annotations"])
        candidates.extend(parsed["glossary_candidates"])
        if parsed.get("notes_for_reviewer"):
            notes.append(str(parsed["notes_for_reviewer"]))
    ctx.segment = ctx.marked_source = ctx.translated = None
    ctx.segment_label = ""
    joined = "\n\n".join(pieces)
    return joined, {
        "text": joined,
        "annotations": anns,
        "glossary_candidates": candidates,
        "notes_for_reviewer": " ".join(notes),
    }


def translate_chapter(
    db: DB,
    store: Store,
    llm,
    *,
    novel_id: int,
    chapter_id: int,
    fix_rounds: int | None = None,
    summarize: bool = False,
    log: Callable[[str], None] = log_none,
) -> LoopResult:
    novel = repo.get_novel(db, novel_id)
    chapter = repo.get_chapter(db, chapter_id)
    result = LoopResult(chapter_id)
    if novel is None or chapter is None or not chapter["current_revision"]:
        result.reason = "chapter has no stored revision"
        repo.set_chapter_state(db, chapter_id, "failed", result.reason)
        return result

    lang = str(novel["source_lang"])  # the target language is the contract's, not per-novel yet
    rounds_allowed = int(novel["fix_rounds"] if fix_rounds is None else fix_rounds)
    rev = repo.get_revision(db, int(chapter["current_revision"]))
    source = store.text_of(rev["extracted_text_path"])
    word_count = int(chapter["word_count"] or len(source))

    # --- anomaly gate (before spending any model time) ---------------------
    history = [
        r["word_count"] or 0
        for r in repo.chapters_in_order(db, novel_id)
        if r["id"] != chapter_id and r["word_count"]
    ]
    others = [
        (int(r["id"]), r["content_hash"]) for r in repo.chapters_in_order(db, novel_id) if r["content_hash"]
    ]
    anoms = anomaly_mod.check_chapter(
        source,
        word_count=word_count,
        content_hash=str(rev["content_hash"]),
        chapter_id=chapter_id,
        history=history,
        others=others,
        known_names=glossary_mod.known_names(db, novel_id),
    )
    if anoms:
        anomaly_mod.park(db, chapter_id, novel_id, anoms)
        result.status, result.anomalies, result.reason = "rejected", [a.as_dict() for a in anoms], "anomaly"
        return result

    ctx = build_context(db, store, novel_id, chapter_id, source)
    repo.set_chapter_state(db, chapter_id, "translating")

    # --- translate ---------------------------------------------------------
    try:
        text, parts = _translate(db, store, llm, lang, ctx, source, result, log, novel_id, chapter_id)
    except (LLModelError, ParseError) as e:
        result.reason = f"translator: {e}"
        repo.set_chapter_state(db, chapter_id, "failed", result.reason)
        _tokens(db, novel_id, result)
        return result

    parsed = parts
    model = getattr(llm.provider, "model", "unknown")
    # Annotation spans are kept as raw (span-text) records and re-resolved against the
    # current text every round: fix edits move the offsets, and a footnote that drifted
    # onto the wrong word is worse than a missing one.
    raw_anns = list(parsed["annotations"])
    anns = resolve_spans(raw_anns, text)
    for d in anns.dropped:
        db.event("annotation", f"dropped annotation span: {d.get('drop_reason')}", novel_id, chapter_id)
    translation_id = _store_candidate(
        db,
        store,
        novel_id,
        chapter_id,
        int(rev["id"]),
        text,
        anns.items,
        model=model,
        prompt_version=prompts.prompt_version(lang),
        glossary_version=repo.glossary_version(db, novel_id),
    )
    result.translation_id, result.annotations = translation_id, len(anns.items)
    repo.set_current_translation(db, chapter_id, translation_id)
    glossary_mod.merge_candidates(
        db, novel_id, parsed["glossary_candidates"], chapter["number"], source=f"model:{model}"
    )

    # pronoun evidence: record the CN side, and check the EN side in code (the target
    # text must not alternate genders for one name — that is a defect, not a judgement)
    hits = attribute(source, glossary_mod.terms_map(db, novel_id))
    glossary_mod.store_pronoun_evidence(db, novel_id, chapter_id, hits)
    cn_conflicts = conflicts(hits)
    if cn_conflicts:
        glossary_mod.mark_gender_evidence(db, novel_id, cn_conflicts, chapter_id)
        for c in cn_conflicts:
            db.event("pronoun", f"source conflict {c.detail}", novel_id, chapter_id)

    # --- converge ---------------------------------------------------------
    repo.set_chapter_state(db, chapter_id, "reviewing")
    iteration = 0
    review = None
    while True:
        anns = resolve_spans(raw_anns, text)
        ctx.translation, ctx.annotations = text, anns.items
        result.annotations = len(anns.items)
        ctx.pronoun_evidence = [
            {"term": c.term, "counts": c.counts, "citations": c.excerpts[:2]} for c in cn_conflicts
        ] or ctx.pronoun_evidence
        try:
            review = _ask_json(
                db, store, llm, "reviewer", lang, ctx, result, log, parse_review, novel_id, chapter_id
            )
        except (LLModelError, ParseError) as e:
            result.reason = f"reviewer: {e}"
            repo.set_chapter_state(db, chapter_id, "failed", result.reason)
            repo.set_translation_status(db, translation_id, "candidate")
            _tokens(db, novel_id, result)
            return result

        resolved = resolve_spans(review["findings"], text, allow_null=True)
        repo.add_findings(db, translation_id, iteration, resolved.items)
        for d in resolved.dropped:
            db.event(
                "finding",
                f"unlocatable finding span: {d.get('drop_reason')} ({d.get('kind')})",
                novel_id,
                chapter_id,
            )
        verdict = {
            "verdict": review["verdict"],
            "completeness_ratio": review["completeness_ratio"],
            "blocking": review["blocking"],
            "iteration": iteration,
        }
        db.event(
            "review",
            f"iteration {iteration}: {review['verdict']}, "
            f"{review['blocking']} blocking, ratio {review['completeness_ratio']}",
            novel_id,
            chapter_id,
        )
        result.verdicts.append(verdict)
        repo.set_translation_status(db, translation_id, "candidate", verdict)
        db.write(
            "update translations set completeness_ratio = ? where id = ?",
            (review["completeness_ratio"], translation_id),
        )

        en_conflicts = conflicts(attribute_english(text, glossary_mod.targets(db, novel_id)))
        code_findings = [
            {
                "severity": "blocking",
                "kind": "wrong_gender",
                "span": None,
                "detail": f"translation alternates gender: {c.detail}",
                "source": "code",
            }
            for c in en_conflicts
        ]
        model_blocking = [f for f in resolved.items if f["severity"] == "blocking"]
        blocking = model_blocking + code_findings
        if code_findings:
            repo.add_findings(db, translation_id, iteration, code_findings)
            for c in code_findings:
                db.event("pronoun", c["detail"], novel_id, chapter_id)
        result.findings = blocking
        result.blocking = len(blocking)
        result.rounds = iteration

        # Convergence is the reviewer's verdict, not the code checker's. Attribution here is
        # proximity-based and demonstrably wrong sometimes — a real chapter reported
        # "National Defense Student college: pronouns he×3, it×1" and the fixer answered every
        # such finding with "false positive from proximity-based detection" — so a blocking
        # finding nobody can edit turns every chapter with an ambiguous name into a guaranteed
        # stall. These findings are recorded, counted and shown to the reader all the same.
        if not model_blocking:
            result.status = "final"
            break
        if iteration >= rounds_allowed:
            # Stalled: keep the best translation, keep the findings verbatim.
            result.status = "stalled"
            result.reason = f"{len(blocking)} blocking finding(s) after {iteration} fix round(s)"
            break
        iteration += 1
        repo.set_chapter_state(db, chapter_id, "fixer")
        ctx.findings = model_blocking
        try:
            fix = _ask_json(db, store, llm, "fixer", lang, ctx, result, log, parse_fix, novel_id, chapter_id)
        except (LLModelError, ParseError) as e:
            result.reason = f"fixer: {e}"
            repo.set_chapter_state(db, chapter_id, "failed", result.reason)
            _tokens(db, novel_id, result)
            return result
        applied = apply_edits(text, fix["edits"])
        for s in applied.skipped:
            db.event(
                "fixer", f"skipped edit: {s.get('skip_reason')} ({s.get('kind', '?')})", novel_id, chapter_id
            )
        for u in fix["unfixable"]:
            db.event("fixer", f"unfixable finding {u.get('finding')}: {u.get('why')}", novel_id, chapter_id)
        if not applied.changed:
            result.status = "stalled"
            result.reason = "fixer made no change; loop would not converge"
            break
        text = applied.text
        raw_anns.extend(fix["annotations_added"])
        translation_id = _store_candidate(
            db,
            store,
            novel_id,
            chapter_id,
            int(rev["id"]),
            text,
            resolve_spans(raw_anns, text).items,
            model=model,
            prompt_version=prompts.prompt_version(lang),
            glossary_version=repo.glossary_version(db, novel_id),
            fix_rounds_used=iteration,
        )
        result.translation_id = translation_id
        repo.set_current_translation(db, chapter_id, translation_id)
        repo.set_chapter_state(db, chapter_id, "reviewing")

    verdict = result.verdicts[-1] if result.verdicts else {}
    repo.set_translation_status(
        db, translation_id, result.status, {**verdict, "findings_open": result.blocking}
    )
    repo.set_chapter_state(db, chapter_id, result.status, result.reason)
    if summarize:
        _summarize(db, store, llm, lang, novel_id, chapter_id, source, text, result, log)
    _tokens(db, novel_id, result)
    return result


def _store_candidate(
    db: DB,
    store: Store,
    novel_id: int,
    chapter_id: int,
    revision_id: int,
    text: str,
    annotations: list[dict],
    *,
    model: str,
    prompt_version: str,
    glossary_version: int,
    fix_rounds_used: int = 0,
) -> int:
    _, path = store.put_text("translations", novel_id, text)
    tid = repo.add_translation(
        db,
        chapter_id,
        revision_id,
        model=model,
        prompt_version=prompt_version,
        glossary_version=glossary_version,
        target_path=path,
        status="candidate",
        fix_rounds_used=fix_rounds_used,
    )
    if annotations:
        repo.add_annotations(db, tid, annotations)
    return tid


def _summarize(
    db: DB,
    store: Store,
    llm,
    lang: str,
    novel_id: int,
    chapter_id: int,
    source: str,
    translation: str,
    result: LoopResult,
    log,
) -> None:
    """Rolling synopsis row (continuity context for the next chapters)."""
    try:
        raw = _chat(llm, "synopsis", lang, Context(source_text=source, translation=translation), result, log)
        summary = raw.strip().splitlines()[0][:600] if raw.strip() else ""
    except (LLModelError, ParseError, IndexError) as e:
        db.event("synopsis", f"skipped: {e}", novel_id, chapter_id)
        return
    if summary:
        repo.add_synopsis(db, novel_id, chapter_id, summary)


def _tokens(db: DB, novel_id: int, result: LoopResult) -> None:
    """Counters only: the novel's total, and what this candidate cost to get here."""
    repo.add_tokens(db, novel_id, result.tokens_in, result.tokens_out)
    if result.translation_id:
        repo.set_translation_tokens(db, int(result.translation_id), result.tokens_in, result.tokens_out)


def review_chapter(
    db: DB, store: Store, llm, *, novel_id: int, chapter_id: int, log: Callable[[str], None] = log_none
) -> dict:
    """Re-review a chapter's current translation (the glossary-rename path, the retried
    review job). Never re-translates: findings land on the existing translation row and
    the chapter moves between final and stalled."""
    novel, chapter = repo.get_novel(db, novel_id), repo.get_chapter(db, chapter_id)
    result = LoopResult(chapter_id)
    if novel is None or chapter is None or not chapter["current_translation"]:
        return {"ok": False, "reason": "chapter has no current translation"}
    t = repo.get_translation(db, int(chapter["current_translation"]))
    result.translation_id = int(t["id"])  # re-review tokens belong to this candidate
    rev = repo.get_revision(db, int(t["revision_id"]))
    source = store.text_of(rev["extracted_text_path"])
    text = store.text_of(t["target_path"])
    lang = str(novel["source_lang"])

    ctx = build_context(db, store, novel_id, chapter_id, source)
    ctx.translation = text
    ctx.annotations = [dict(a) for a in repo.annotations_for(db, int(t["id"]))]
    repo.set_chapter_state(db, chapter_id, "reviewing")
    try:
        review = _ask_json(
            db, store, llm, "reviewer", lang, ctx, result, log, parse_review, novel_id, chapter_id
        )
    except (LLModelError, ParseError) as e:
        reason = f"reviewer: {e}"
        repo.set_chapter_state(db, chapter_id, "failed", reason)
        _tokens(db, novel_id, result)
        return {"ok": False, "reason": reason}

    resolved = resolve_spans(review["findings"], text, allow_null=True)
    iteration = int(
        db.conn.execute(
            "select coalesce(max(iteration), 0) + 1 i from review_findings where translation_id = ?",
            (t["id"],),
        ).fetchone()["i"]
    )
    repo.add_findings(db, int(t["id"]), iteration, resolved.items)
    blocking = [f for f in resolved.items if f["severity"] == "blocking"]
    status = "final" if not blocking else "stalled"
    if not blocking:
        for prev in range(iteration):
            repo.resolve_findings(db, int(t["id"]), prev)
    verdict = {
        "verdict": review["verdict"],
        "completeness_ratio": review["completeness_ratio"],
        "blocking": len(blocking),
        "iteration": iteration,
        "re_review": True,
    }
    repo.set_translation_status(db, int(t["id"]), status, verdict)
    repo.set_chapter_state(
        db, chapter_id, status, None if not blocking else f"{len(blocking)} blocking finding(s) on re-review"
    )
    db.event("review", f"re-review iteration {iteration}: {len(blocking)} blocking", novel_id, chapter_id)
    _tokens(db, novel_id, result)
    return {
        "ok": True,
        "status": status,
        "blocking": len(blocking),
        "tokens_in": result.tokens_in,
        "tokens_out": result.tokens_out,
    }
