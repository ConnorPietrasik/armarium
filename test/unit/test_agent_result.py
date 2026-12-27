"""What a refusal is charged to: the chapter, or the router that stopped the run."""

from __future__ import annotations

import json

from app import agent_loop, agent_result, jobs, repo
from app.agent_result import endpoint_outage

#: What the router answers when the operator changes what it serves.
NOT_SERVED = (
    "the endpoint refused the model's call (model Qwen3.8-27B; 4 calls refused): 404: "
    "{'message': \"no model 'Qwen3.8-27B' is served here (serving: Qwen3.8-Flash-Next, default)\"}"
)


def _p(kind: str, detail: str = "x") -> dict:
    return {"kind": kind, "detail": detail}


def test_a_run_the_router_stopped_with_nothing_written_is_an_outage():
    """The router's sentence and the readback's "no draft.md came back" are one fact, not two."""
    assert endpoint_outage([_p("endpoint", NOT_SERVED), _p("missing", "no draft.md came back")])


def test_an_empty_file_alongside_the_refusal_is_still_an_outage():
    assert endpoint_outage([_p("endpoint", NOT_SERVED), _p("empty", "draft.md is empty")])


def test_a_refusal_of_a_draft_that_came_back_is_not_an_outage():
    """A model that answers badly is a real refusal of a real draft, and stays one."""
    assert not endpoint_outage([_p("endpoint", NOT_SERVED), _p("untranslated", "明野 is still Chinese")])
    assert not endpoint_outage([_p("endpoint", NOT_SERVED), _p("paragraphs", "3 vs 9")])


def test_a_refusal_with_no_endpoint_in_it_is_not_an_outage():
    assert not endpoint_outage([_p("missing", "no draft.md came back")])
    assert not endpoint_outage([])


def _filed_chapter(db, novel, chapter) -> tuple[int, int]:
    """A `final` chapter with its filing dispatched and the queue row closed, as a dispatch
    leaves it: the row `done`, the run out on the guest."""
    _, chapter_id = chapter
    db.write("update chapters set state = 'final' where id = ?", (chapter_id,))
    filing = jobs.enqueue(db, "library", novel_id=novel, chapter_id=chapter_id)
    jobs.claim(db, "w", ("library",))
    jobs.finish(db, filing, ok=True)
    return filing, chapter_id


def _stored(filing: int, novel: int, chapter_id: int) -> dict:
    return {"queue_job_id": filing, "novel_id": novel, "chapter_id": chapter_id}


def _draft(db, chapter_id: int) -> int:
    """Give a chapter a current translation, as a stored draft leaves it."""
    revision_id = int(repo.get_chapter(db, chapter_id)["current_revision"])
    translation_id = repo.add_translation(
        db, chapter_id, revision_id, model="pi:translator", prompt_version="agent:test", target_path="translations/x"
    )
    repo.set_current_translation(db, chapter_id, translation_id)
    return translation_id


def test_a_refused_filing_is_asked_again_not_charged_to_the_chapter(db, novel, chapter):
    """A bad filing is the model not understanding the job once: the filing is asked again, and
    the chapter — whose translation survived the filing that did not — stays `final`."""
    filing, chapter_id = _filed_chapter(db, novel, chapter)
    agent_result._library_again(db, _stored(filing, novel, chapter_id), "out/library/cast/明野.md is empty")
    row = jobs.row(db, filing)
    assert row["state"] == "ready", row
    assert "is empty" in str(row["last_error"]), row
    assert repo.get_chapter(db, chapter_id)["state"] == "final", "the filing was charged to the chapter"


def test_a_filing_that_keeps_coming_back_bad_parks_for_a_person(db, novel, chapter):
    """Past the bound the row parks and the chapter gate holds the novel on it: the same quiet
    window a stalled chapter holds, and `requeue_failed` is the lever out of it."""
    filing, chapter_id = _filed_chapter(db, novel, chapter)
    db.write("update jobs set attempts = ? where id = ?", (agent_result.LIBRARIAN_RETRIES + 1, filing))
    agent_result._library_again(db, _stored(filing, novel, chapter_id), "bad again")
    assert jobs.row(db, filing)["state"] == "parked"
    assert repo.get_chapter(db, chapter_id)["state"] == "final"


def test_the_retry_bound_is_the_operators_to_move(db, novel, chapter):
    filing, chapter_id = _filed_chapter(db, novel, chapter)
    db.set_setting("provider", {**(db.setting("provider") or {}), "librarian_retries": 0})
    agent_result._library_again(db, _stored(filing, novel, chapter_id), "bad")
    assert jobs.row(db, filing)["state"] == "parked", "a bound of 0 never re-asks"


def test_a_missing_or_unusable_retry_bound_falls_back(db):
    provider = {k: v for k, v in (db.setting("provider") or {}).items() if k != "librarian_retries"}
    db.set_setting("provider", provider)
    assert agent_result.librarian_retries(db) == agent_result.LIBRARIAN_RETRIES
    db.set_setting("provider", {**provider, "librarian_retries": "not-a-number"})
    assert agent_result.librarian_retries(db) == agent_result.LIBRARIAN_RETRIES
    db.set_setting("provider", {**provider, "librarian_retries": float("inf")})
    assert agent_result.librarian_retries(db) == agent_result.LIBRARIAN_RETRIES
    db.set_setting("provider", {**provider, "librarian_retries": float("-inf")})
    assert agent_result.librarian_retries(db) == agent_result.LIBRARIAN_RETRIES
    db.set_setting("provider", {**provider, "librarian_retries": 4})
    assert agent_result.librarian_retries(db) == 4


def test_a_chapter_translated_again_is_filed_again(db, novel, chapter):
    """Dedup is per draft: held while a filing for this translation is pending or done,
    free for the draft a re-translation produced."""
    _, chapter_id = chapter
    db.write("update chapters set state = 'final' where id = ?", (chapter_id,))
    assert agent_result._queue_librarian(db, novel, chapter_id, from_agent="abc123", translation_id=101) is True
    assert agent_result._queue_librarian(db, novel, chapter_id, from_agent="abc123", translation_id=101) is False, (
        "a pending filing for this draft is not asked twice"
    )
    filing = db.conn.execute("select id from jobs where type = 'library' and chapter_id = ?", (chapter_id,)).fetchone()["id"]
    jobs.claim(db, "w", ("library",))
    jobs.finish(db, filing, ok=True)
    assert agent_result._queue_librarian(db, novel, chapter_id, from_agent="abc123", translation_id=101) is False, "this draft was filed"
    assert agent_result._queue_librarian(db, novel, chapter_id, from_agent="def456", translation_id=102) is True, (
        "the chapter is translated again and owed a filing for the new draft"
    )
    assert db.conn.execute("select count(*) from jobs where type = 'library' and chapter_id = ?", (chapter_id,)).fetchone()[0] == 2


def test_a_parked_filing_for_this_draft_is_revived_not_duplicated(db, novel, chapter):
    _, chapter_id = chapter
    db.write("update chapters set state = 'final' where id = ?", (chapter_id,))
    assert agent_result._queue_librarian(db, novel, chapter_id, from_agent="abc123", translation_id=101) is True
    filing = db.conn.execute("select id from jobs where type = 'library' and chapter_id = ?", (chapter_id,)).fetchone()["id"]
    db.write("update jobs set state = 'parked', attempts = 3 where id = ?", (filing,))
    assert agent_result._queue_librarian(db, novel, chapter_id, from_agent="def456", translation_id=101) is True
    assert db.conn.execute("select count(*) from jobs where type = 'library' and chapter_id = ?", (chapter_id,)).fetchone()[0] == 1
    row = jobs.row(db, filing)
    assert row["state"] == "ready" and row["attempts"] == 0, row
    assert row["payload"] == {"from_agent": "def456", "translation_id": 101}, row


def test_a_done_filing_holds_over_a_failed_one_for_the_same_draft(db, novel, chapter):
    """The done check runs first: a filing that already landed is not undone by
    reviving an older failed row for the same draft."""
    _, chapter_id = chapter
    db.write("update chapters set state = 'final' where id = ?", (chapter_id,))
    failed = jobs.enqueue(db, "library", novel_id=novel, chapter_id=chapter_id, payload={"from_agent": "a", "translation_id": 101})
    db.write("update jobs set state = 'failed' where id = ?", (failed,))
    done = jobs.enqueue(db, "library", novel_id=novel, chapter_id=chapter_id, payload={"from_agent": "b", "translation_id": 101})
    jobs.finish(db, done, ok=True)
    assert agent_result._queue_librarian(db, novel, chapter_id, from_agent="c", translation_id=101) is False
    assert jobs.row(db, failed)["state"] == "failed"


def test_a_filing_with_no_draft_named_is_not_revived_for_a_draft(db, novel, chapter):
    """A payload-less failed row names no draft, so it is left as it was and a fresh
    filing — whose payload names the draft — is queued instead."""
    _, chapter_id = chapter
    db.write("update chapters set state = 'final' where id = ?", (chapter_id,))
    old = jobs.enqueue(db, "library", novel_id=novel, chapter_id=chapter_id, payload={"from_agent": "old"})
    db.write("update jobs set state = 'failed' where id = ?", (old,))
    assert agent_result._queue_librarian(db, novel, chapter_id, from_agent="new", translation_id=102) is True
    assert jobs.row(db, old)["state"] == "failed", "a payload-less row must not be revived for a draft"
    fresh = db.conn.execute("select id from jobs where type = 'library' and chapter_id = ? and state = 'ready'", (chapter_id,)).fetchone()[
        "id"
    ]
    assert jobs.row(db, fresh)["payload"] == {"from_agent": "new", "translation_id": 102}
    jobs.claim(db, "w", ("library",))
    jobs.finish(db, fresh, ok=True)
    assert agent_result._queue_librarian(db, novel, chapter_id, from_agent="new", translation_id=102) is False, (
        "the landed filing's payload names its draft, so the re-ask holds"
    )


def test_a_filing_in_flight_holds_a_new_one_until_it_lands(db, novel, chapter):
    """One filing in flight per chapter: a claimed filing holds a new ask for a newer
    draft, and once it lands the new draft is owed its own filing."""
    _, chapter_id = chapter
    db.write("update chapters set state = 'final' where id = ?", (chapter_id,))
    assert agent_result._queue_librarian(db, novel, chapter_id, from_agent="abc123", translation_id=101) is True
    jobs.claim(db, "w", ("library",))
    assert agent_result._queue_librarian(db, novel, chapter_id, from_agent="def456", translation_id=102) is False, (
        "the filing in flight files the current draft when dispatched"
    )
    assert db.conn.execute("select count(*) from jobs where type = 'library' and chapter_id = ?", (chapter_id,)).fetchone()[0] == 1
    filing = db.conn.execute("select id from jobs where type = 'library' and chapter_id = ?", (chapter_id,)).fetchone()["id"]
    jobs.finish(db, filing, ok=True)
    assert agent_result._queue_librarian(db, novel, chapter_id, from_agent="def456", translation_id=102) is True
    assert db.conn.execute("select count(*) from jobs where type = 'library' and chapter_id = ?", (chapter_id,)).fetchone()[0] == 2


def test_a_run_out_on_the_guest_holds_a_new_filing(db, novel, chapter):
    """A dispatched filing's queue row is already `done`, so the run itself is what
    holds a second ask: the run in flight files the current draft when it answers."""
    _, chapter_id = chapter
    db.write("update chapters set state = 'final' where id = ?", (chapter_id,))
    db.insert(
        "insert into agent_runs(job_id, role, novel_id, chapter_id, state, dispatched_at) "
        "values('lib-out', 'librarian', ?, ?, 'dispatched', 1.0)",
        (novel, chapter_id),
    )
    assert agent_result._queue_librarian(db, novel, chapter_id, from_agent="abc123", translation_id=101) is False
    db.write("update agent_runs set state = 'done' where job_id = 'lib-out'")
    assert agent_result._queue_librarian(db, novel, chapter_id, from_agent="abc123", translation_id=101) is True


def _refused_run(db, novel, chapter_id, *, revision_id, problems, reason="refused") -> str:
    job_id = f"lib-{chapter_id}-{revision_id}-{len(problems)}"
    db.insert(
        "insert into agent_runs(job_id, role, novel_id, chapter_id, revision_id, library_digest, job_path, "
        "queue_job_id, state, reason, problems_json, dispatched_at) "
        "values(?, 'librarian', ?, ?, ?, 'dig', 'x', null, 'refused', ?, ?, 1.0)",
        (job_id, novel, chapter_id, revision_id, reason, json.dumps(problems)),
    )
    return job_id


def test_a_refused_librarian_from_refuse_retries_the_filing(db, novel, chapter):
    """Every refusal path goes through `_refuse`, so the filing retry lives there too."""
    _, chapter_id = chapter
    db.write("update chapters set state = 'final' where id = ?", (chapter_id,))
    filing = jobs.enqueue(db, "library", novel_id=novel, chapter_id=chapter_id)
    jobs.claim(db, "w", ("library",))
    jobs.finish(db, filing, ok=True)
    revision_id = int(repo.get_chapter(db, chapter_id)["current_revision"])
    _refused_run(db, novel, chapter_id, revision_id=revision_id, problems=[{"kind": "empty", "detail": "x is empty"}])
    stored = {
        "queue_job_id": filing,
        "novel_id": novel,
        "chapter_id": chapter_id,
        "job_id": f"lib-{chapter_id}-{revision_id}-1",
    }
    result = {"job_id": stored["job_id"], "role": "librarian", "novel_id": novel, "chapter_id": chapter_id}
    agent_result._refuse(db, result, stored, [{"kind": "empty", "detail": "x is empty"}], [])
    row = jobs.row(db, filing)
    assert row["state"] == "ready", row
    assert repo.get_chapter(db, chapter_id)["state"] == "final"


def test_a_refused_filing_without_a_queue_row_enqueues_a_fresh_one(db, novel, chapter):
    _, chapter_id = chapter
    agent_result._library_again(db, {"queue_job_id": None, "novel_id": novel, "chapter_id": chapter_id, "job_id": "run-1"}, "bad")
    assert db.conn.execute("select count(*) from jobs where type = 'library' and chapter_id = ?", (chapter_id,)).fetchone()[0] == 1


def test_a_refused_filing_without_a_queue_row_names_the_current_draft(db, novel, chapter):
    """The fresh filing's payload names the chapter's current draft, so the done check
    can hold on it once it lands instead of asking again."""
    _, chapter_id = chapter
    draft = _draft(db, chapter_id)
    agent_result._library_again(db, {"queue_job_id": None, "novel_id": novel, "chapter_id": chapter_id, "job_id": "run-1"}, "bad")
    row = db.conn.execute("select * from jobs where type = 'library' and chapter_id = ?", (chapter_id,)).fetchone()
    assert json.loads(row["payload_json"]) == {"from_agent": "run-1", "translation_id": draft}, row
    jobs.claim(db, "w", ("library",))
    jobs.finish(db, row["id"], ok=True)
    assert agent_result._queue_librarian(db, novel, chapter_id, from_agent="run-1", translation_id=draft) is False


def test_a_refused_filing_without_a_queue_row_past_the_bound_parks_a_row(db, novel, chapter):
    """Past the bound, with no queue row to park, a parked row is left as the lever
    out — `requeue_failed` revives it, and the gate holds until then."""
    _, chapter_id = chapter
    revision_id = int(repo.get_chapter(db, chapter_id)["current_revision"])
    _refused_run(db, novel, chapter_id, revision_id=revision_id, problems=[{"kind": "empty", "detail": "x is empty"}])
    db.set_setting("provider", {**(db.setting("provider") or {}), "librarian_retries": 0})
    agent_result._library_again(db, {"queue_job_id": None, "novel_id": novel, "chapter_id": chapter_id, "job_id": "run-1"}, "bad")
    counts = jobs.counts(db)
    assert counts.get("parked") == 1 and not counts.get("ready"), counts
    assert jobs.requeue_failed(db, novel_id=novel) == 1, "the parked row is the lever out"


def test_the_no_queue_bound_counts_only_this_revision(db, novel, chapter):
    """Refusals of an older revision are a different text's filing: they do not spend
    the current revision's retries."""
    _, chapter_id = chapter
    revision_id = int(repo.get_chapter(db, chapter_id)["current_revision"])
    _refused_run(db, novel, chapter_id, revision_id=revision_id + 1, problems=[{"kind": "empty", "detail": "old text"}])
    db.set_setting("provider", {**(db.setting("provider") or {}), "librarian_retries": 0})
    agent_result._library_again(db, {"queue_job_id": None, "novel_id": novel, "chapter_id": chapter_id, "job_id": "run-1"}, "bad")
    assert jobs.counts(db).get("ready") == 1, "an older revision's refusal must not park this one"


def test_the_librarian_note_only_names_a_refusal_of_this_text(db, novel, chapter):
    _, chapter_id = chapter
    chapter_row = repo.get_chapter(db, chapter_id)
    novel_row = repo.get_novel(db, novel)
    revision_id = int(chapter_row["current_revision"])
    _refused_run(db, novel, chapter_id, revision_id=revision_id, problems=[{"kind": "empty", "detail": "x is empty"}])
    assert "last filing" in agent_loop._task_note("librarian", novel_row, chapter_row, db)
    db.write("delete from agent_runs")
    _refused_run(db, novel, chapter_id, revision_id=revision_id + 1, problems=[{"kind": "empty", "detail": "x is empty"}])
    assert "last filing" not in agent_loop._task_note("librarian", novel_row, chapter_row, db)
    db.write("delete from agent_runs")
    _refused_run(db, novel, chapter_id, revision_id=revision_id, problems=[])
    assert "last filing" not in agent_loop._task_note("librarian", novel_row, chapter_row, db)
    db.write("delete from agent_runs")
    _refused_run(
        db,
        novel,
        chapter_id,
        revision_id=revision_id,
        problems=[{"kind": "endpoint", "detail": "router down"}, {"kind": "missing", "detail": "nothing"}],
    )
    assert "last filing" not in agent_loop._task_note("librarian", novel_row, chapter_row, db)
    db.write("delete from agent_runs")
    _refused_run(
        db,
        novel,
        chapter_id,
        revision_id=revision_id,
        problems=[{"kind": "dispatch", "detail": "the stored job is for a different chapter"}],
    )
    assert "last filing" not in agent_loop._task_note("librarian", novel_row, chapter_row, db), (
        "a dispatch failure is not advice about the filing"
    )
