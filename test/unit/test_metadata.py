"""Metadata translation: pending detection by stored rows, strict replies, one job type."""

from __future__ import annotations

import sqlite3
import threading

import pytest

from app import agent_result, jobs, metadata, repo
from app.library.layout import STYLE_SEED
from app.llm import LLM, Provider
from app.worker import POLL_META_BITS, Worker


def _seed(db, *, synopsis="这是一个简介。"):
    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书", author="示例作者")
    repo.set_novel_meta(db, novel_id, synopsis=synopsis)
    c1, _ = repo.upsert_chapter(db, novel_id, number=1, title="第1章 长路漫漫", url="u1")
    c2, _ = repo.upsert_chapter(db, novel_id, number=2, title="第2章", url="u2")
    c3, _ = repo.upsert_chapter(db, novel_id, number=3, title="第3章 孤独", url="u3")
    return novel_id, c1, c2, c3


def _script(router, novel_json, titles_json):
    router.script(radiance=[novel_json, titles_json])


def _stored_novel(db, novel_id):
    return metadata.stored_novel_metadata(db, repo.get_novel(db, novel_id))


def _stored_chapters(db, novel_id):
    return metadata.stored_chapter_metadata(db, novel_id, repo.chapters_in_order(db, novel_id))


def test_run_translates_novel_fields_and_titles_then_stops_calling(db, store, router, llm):
    novel_id, c1, _c2, c3 = _seed(db)
    _script(
        router,
        {"title": "Example Book", "author": "Sample Author", "synopsis": "A short introduction."},
        {"titles": [{"chapter_id": c1, "title": "The Long Road"}, {"chapter_id": c3, "title": "Loneliness"}]},
    )

    out = metadata.run(db, store, llm, novel_id)

    assert out["ok"] and out["translated"] == 5
    assert _stored_novel(db, novel_id) == {
        "title": "Example Book",
        "author": "Sample Author",
        "synopsis": "A short introduction.",
    }
    assert _stored_chapters(db, novel_id) == {c1: "The Long Road", c3: "Loneliness"}
    assert len(router.requests()) == 2, "one call for the novel, one batch for all titles"

    again = metadata.run(db, store, llm, novel_id)
    assert again["status"] == "metadata already up to date"
    assert len(router.requests()) == 2, "stored translations cost no model call"


def test_a_changed_source_is_not_retranslated_without_a_redo(db, store, router, llm):
    novel_id, _c1, _c2, _c3 = _seed(db)
    _script(
        router,
        {"title": "Example Book", "author": "Sample Author", "synopsis": "A short introduction."},
        {"titles": [{"chapter_id": 1, "title": "The Long Road"}, {"chapter_id": 3, "title": "Loneliness"}]},
    )
    metadata.run(db, store, llm, novel_id)

    # A stored translation is done, whatever the source now says: no pending, no calls.
    repo.set_novel_meta(db, novel_id, synopsis="改过的简介。")
    assert metadata.pending_novel_fields(db, novel_id) == []
    assert metadata.run(db, store, llm, novel_id)["translated"] == 0
    assert len(router.requests()) == 2, "a source edit alone spends no model call"
    assert _stored_novel(db, novel_id)["synopsis"] == "A short introduction.", "the stored translation stands until a redo"

    # A redo retranslates everything, including the changed field.
    router.script(
        radiance=[
            {"title": "Example Book", "author": "Sample Author", "synopsis": "A revised introduction."},
            {"titles": [{"chapter_id": 1, "title": "The Long Road"}, {"chapter_id": 3, "title": "Loneliness"}]},
        ]
    )
    assert metadata.run(db, store, llm, novel_id, force=True)["translated"] == 5
    assert _stored_novel(db, novel_id)["synopsis"] == "A revised introduction."


def test_bare_number_titles_are_not_translated(db):
    novel_id, _c1, c2, _c3 = _seed(db)
    pending = metadata.pending_chapter_titles(db, novel_id)
    assert [t["chapter_id"] for t in pending] == [1, 3], "第2章 alone is a number, not prose"
    assert metadata.translatable_title("第2章") is None
    assert metadata.translatable_title("第12章 孤独") == "孤独"
    assert metadata.translatable_title("Chapter 12. The Road") == "The Road"
    assert repo.metadata_translation(db, novel_id, c2, "title") is None


def test_a_special_prefixed_title_drops_the_number_label(db):
    assert metadata.translatable_title("番外 第1章 孤独") == "番外 孤独", "the label is numbering, the prefix is prose"
    assert metadata.translatable_title("前言 第2章 序") == "前言 序"
    assert metadata.translatable_title("番外 第1章") == "番外"
    assert metadata.translatable_title("番外") == "番外"
    assert metadata.translatable_title("番外：孤独") == "番外：孤独"
    # A digit / Chapter label after the prefix is numbering too, not prose.
    assert metadata.translatable_title("番外 12. 孤独") == "番外 孤独"
    assert metadata.translatable_title("番外 12、孤独") == "番外 孤独"
    assert metadata.translatable_title("番外 Chapter 2 孤独") == "番外 孤独"
    assert metadata.translatable_title("前言 3. 序") == "前言 序"
    assert metadata.translatable_title("番外：第1章：孤独") == "番外 孤独"
    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书")
    repo.upsert_chapter(db, novel_id, number=9, title="番外 第1章 孤独", url="u9", kind="extra")
    pending = metadata.pending_chapter_titles(db, novel_id)
    assert pending and pending[0]["source"] == "番外 孤独", "pending is on the label-free part"


def test_enqueue_metadata_dedups_ready_and_queues_behind_claimed(db):
    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书")
    first = metadata.enqueue_metadata(db, novel_id)
    assert first is not None
    assert metadata.enqueue_metadata(db, novel_id) == first, "a ready job is not duplicated: the waiting job is returned"
    db.write("update jobs set state = 'claimed' where id = ?", (first,))
    second = metadata.enqueue_metadata(db, novel_id)
    assert second is not None and second != first, "an ingest landing mid-run queues behind, not dropped"
    db.write("update jobs set state = 'done' where type = 'metadata'")
    assert metadata.enqueue_metadata(db, novel_id) is not None, "a finished job may be re-queued"


def test_metadata_follow_up_is_not_claimed_while_sibling_is_claimed(db):
    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书")
    other_id = repo.create_novel(db, "https://shape-a.example/read/27966/", title="他书")
    assert metadata.enqueue_metadata(db, novel_id) is not None
    assert metadata.enqueue_metadata(db, other_id) is not None
    first = jobs.claim(db, "w1", types=("metadata",))
    assert first is not None and first.novel_id == novel_id, "the first loop claims the first novel's job"
    follow_up = metadata.enqueue_metadata(db, novel_id)
    assert follow_up is not None and follow_up != first.id, "an ingest mid-run queues a follow-up"
    claimed = jobs.claim(db, "w2", types=("metadata",))
    assert claimed is not None and claimed.novel_id == other_id, (
        "the follow-up waits behind the claimed run, but another novel's job is still claimable"
    )
    assert jobs.claim(db, "w2", types=("metadata",)) is None, "no second run for the novel already in flight"
    jobs.finish(db, first.id, ok=True)
    claimed = jobs.claim(db, "w2", types=("metadata",))
    assert claimed is not None and claimed.id == follow_up, "the follow-up becomes claimable once the run finishes"


def test_metadata_translations_reject_unknown_or_foreign_chapter_and_cascade_on_delete(db):
    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书")
    other_id = repo.create_novel(db, "https://shape-a.example/read/27966/", title="他书")
    chapter_id, _ = repo.upsert_chapter(db, novel_id, number=1, title="第1章 孤独", url="u1")
    repo.set_metadata_translation(db, novel_id, 0, "title", target_text="Example Book")
    repo.set_metadata_translation(db, novel_id, chapter_id, "title", target_text="Loneliness")
    with pytest.raises(sqlite3.IntegrityError, match="no such chapter"):
        repo.set_metadata_translation(db, novel_id, 999999, "title", target_text="Ghost")
    with pytest.raises(sqlite3.IntegrityError, match="no such chapter"):
        repo.set_metadata_translation(db, other_id, chapter_id, "title", target_text="Wrong novel")
    assert repo.metadata_translation(db, novel_id, chapter_id, "title")["target_text"] == "Loneliness"
    db.write("delete from chapters where id = ?", (chapter_id,))
    assert repo.metadata_translation(db, novel_id, chapter_id, "title") is None, "deleting a chapter clears its translation"
    assert repo.metadata_translation(db, novel_id, 0, "title") is not None, "the novel's own translation survives"


def test_enqueue_metadata_works_inside_a_write_transaction(db):
    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书")
    with db.write_transaction():
        first = metadata.enqueue_metadata(db, novel_id)
        assert metadata.enqueue_metadata(db, novel_id) == first, "dedup still holds inside the outer transaction"
    assert first is not None and jobs.row(db, first)["state"] == "ready"


def test_a_parked_metadata_job_is_not_resurrected_by_a_plain_enqueue(db):
    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书")
    first = metadata.enqueue_metadata(db, novel_id)
    assert first is not None
    jobs.park(db, first, "metadata: bad reply")
    assert metadata.enqueue_metadata(db, novel_id) is None, "a parked job is the operator's, not a fresh ingest's"
    assert jobs.counts(db) == {"parked": 1}
    # A force request (the redo) puts the same row back, as a force job.
    assert metadata.enqueue_metadata(db, novel_id, force=True) == first
    row = jobs.row(db, first)
    assert row["state"] == "ready" and row["payload"] == {"force": True} and row["last_error"] is None
    db.write("update jobs set state = 'failed' where id = ?", (first,))
    assert metadata.enqueue_metadata(db, novel_id) is None, "a failed job is likewise not resurrected plainly"


def test_a_reply_with_chinese_or_missing_keys_is_refused(db, store, router, llm):
    novel_id, _c1, _c2, _c3 = _seed(db)
    router.script(radiance=[{"title": "例书", "author": "Sample Author", "synopsis": "A short introduction."}])
    with pytest.raises(metadata.MetadataError, match="Chinese"):
        metadata.run(db, store, llm, novel_id)
    assert _stored_novel(db, novel_id) == {}, "a refused reply stores nothing"

    router.script(radiance=[{"title": "Example Book"}])
    with pytest.raises(metadata.MetadataError, match="keys"):
        metadata.run(db, store, llm, novel_id)
    assert _stored_novel(db, novel_id) == {}

    router.script(radiance=[{"title": "Example Book", "author": "Sample Author", "synopsis": "简介"}])
    with pytest.raises(metadata.MetadataError, match="Chinese"):
        metadata.run(db, store, llm, novel_id)
    assert _stored_novel(db, novel_id) == {}, "a bad later field must not leave earlier fields stored"


def test_a_title_reply_missing_a_chapter_is_refused(db, store, router, llm):
    novel_id, c1, _c2, _c3 = _seed(db)
    router.script(
        radiance=[
            {"title": "Example Book", "author": "Sample Author", "synopsis": "A short introduction."},
            {"titles": [{"chapter_id": c1, "title": "The Long Road"}]},
        ]
    )
    with pytest.raises(metadata.MetadataError, match="covers"):
        metadata.run(db, store, llm, novel_id)
    assert _stored_chapters(db, novel_id) == {}


def test_the_worker_runs_metadata_with_the_translator_model(db, store, router, monkeypatch):
    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", "mock-llm-key")
    db.set_setting(
        "provider",
        {
            "base_url": router.base_url,
            "model": "radiance",
            "api_key_env": "ARMARIUM_LLM_API_KEY",
            "retries": 0,
            "roles": {"translator": "translator-model"},
        },
    )
    novel_id, c1, _c2, c3 = _seed(db)
    router.faults(models=["radiance", "translator-model"])
    router.script(
        **{
            "translator-model": [
                {"title": "Example Book", "author": "Sample Author", "synopsis": "A short introduction."},
                {"titles": [{"chapter_id": c1, "title": "The Long Road"}, {"chapter_id": c3, "title": "Loneliness"}]},
            ]
        }
    )
    worker = Worker(db=db, store=store, name="host:1:1:agent:1", purpose="agent")
    assert jobs.enqueue(db, "metadata", novel_id=novel_id)
    assert jobs.enqueue(db, "metadata", novel_id=novel_id) is None, "a ready metadata job is not duplicated"

    out = worker.tick(max_jobs=1)

    assert out and "5 metadata" in out[0][1], out
    assert _stored_novel(db, novel_id)["title"] == "Example Book"
    assert router.requests(), "the job made a model call"
    assert all(r["model"] == "translator-model" for r in router.requests()), "the translator role's model, not the default"
    assert router.requests("radiance") == [], "no call went to the default model"
    assert jobs.counts(db).get("done") == 1


def test_a_router_failure_waits_instead_of_failing(db, store, router, monkeypatch):
    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", "mock-llm-key")
    db.set_setting(
        "provider",
        {"base_url": router.base_url, "model": "radiance", "api_key_env": "ARMARIUM_LLM_API_KEY", "retries": 0},
    )
    novel_id, _c1, _c2, _c3 = _seed(db)
    router.faults(status={"radiance": 500})
    worker = Worker(db=db, store=store, name="host:1:1:agent:1", purpose="agent")
    jobs.enqueue(db, "metadata", novel_id=novel_id)

    out = worker.tick(max_jobs=1)

    assert out and "metadata" in out[0][1] and jobs.counts(db)["ready"] == 1, "a router outage waits, it is not a refusal"


def test_translator_role_override_uses_the_role_model(db, store, router, monkeypatch):
    """`role="translator"` resolves through Provider.for_role, as every other role does."""
    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", "mock-llm-key")
    provider = Provider.from_settings(
        {
            "base_url": router.base_url,
            "model": "radiance",
            "api_key_env": "ARMARIUM_LLM_API_KEY",
            "retries": 0,
            "roles": {"translator": "translator-model"},
        }
    )
    client = LLM(provider)
    try:
        client.chat([{"role": "user", "content": "hi"}], role="translator")
        client.chat([{"role": "user", "content": "hi again"}])
    finally:
        client.close()
    assert [r["model"] for r in router.requests()] == ["translator-model", "radiance"], (
        "the role override changes the model; a call without a role keeps the default"
    )


def test_titles_are_translated_in_chunks_and_a_failed_chunk_keeps_the_earlier_ones(db, store, router, llm):
    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书", author="示例作者")
    ids = [repo.upsert_chapter(db, novel_id, number=n, title=f"第{n}章 标题{n}", url=f"u{n}")[0] for n in range(1, 31)]
    first, second = ids[: metadata.TITLES_PER_CALL], ids[metadata.TITLES_PER_CALL :]
    router.script(
        radiance=[
            {"title": "Example Book", "author": "Sample Author"},
            {"titles": [{"chapter_id": i, "title": f"Title {i}"} for i in first]},
            {"titles": [{"chapter_id": i, "title": f"Title {i}"} for i in second[:-1]]},
        ]
    )

    with pytest.raises(metadata.MetadataError, match="covers"):
        metadata.run(db, store, llm, novel_id)

    assert len(router.requests()) == 3, "one call for the novel, one per chunk"
    assert _stored_chapters(db, novel_id) == {i: f"Title {i}" for i in first}, "the landed chunk stays landed"
    assert second[0] not in _stored_chapters(db, novel_id), "the failed chunk stored nothing"


def test_parse_json_accepts_fences_with_or_without_a_language_tag():
    for text in (
        '```json\n{"a": 1}\n```',
        '```json {"a": 1}```',
        '```json{"a": 1}```',
        '```json{"a":1}```',
        '```\n{"a": 1}\n```',
        '```{"a": 1}```',
        '{"a": 1}\n```',
        '{"a": 1}',
        # Trailing prose after the value is manners, not a refusal.
        '```json\n{"a": 1}\n```\nNote: done',
        '{"a": 1} trailing words',
        '```\n{"a": 1}\n```\nSome explanation follows.',
        # Leading prose and a BOM are manners too: decode from the first object.
        'Here is the JSON: {"a": 1}',
        'Note:\n```json\n{"a": 1}\n```',
        '\ufeff{"a": 1}',
    ):
        assert metadata._parse_json(text) == {"a": 1}, text
    with pytest.raises(metadata.MetadataError, match="not a JSON object"):
        metadata._parse_json("[1, 2]")
    with pytest.raises(metadata.MetadataError, match="not JSON"):
        metadata._parse_json("no json here")


def test_translatable_title_strips_trailing_and_second_labels():
    assert metadata.translatable_title("孤独 1.") == "孤独"
    assert metadata.translatable_title("孤独 Chapter 1") == "孤独"
    assert metadata.translatable_title("第1章 1. 孤独") == "孤独"
    assert metadata.translatable_title("第1章 Chapter 2 孤独") == "孤独"
    assert metadata.translatable_title("番外 1 孤独") == "番外 孤独"
    assert metadata.translatable_title("番外 1") == "番外"
    assert metadata.translatable_title("1 孤独") == "孤独"
    assert metadata.translatable_title("1") is None
    assert metadata.translatable_title("孤独") == "孤独"


def test_translatable_title_keeps_chapter_references_in_prose():
    # A `第N章` inside the title is a reference to that chapter, not numbering:
    # only edge labels are stripped, and only when delimited from the prose.
    assert metadata.translatable_title("回忆第一章的往事") == "回忆第一章的往事"
    assert metadata.translatable_title("第1章 回忆第一章") == "回忆第一章", "leading label off, interior reference kept"
    assert metadata.translatable_title("第一章的回忆") == "第一章的回忆", "a particle after the marker keeps the whole title"
    assert metadata.translatable_title("第一章前的故事") == "第一章前的故事"
    assert metadata.translatable_title("番外 第1章的往事") == "番外 第1章的往事"
    assert metadata.translatable_title("孤独 第1章") == "孤独", "a delimited trailing label is numbering"
    assert metadata.translatable_title("孤独第1章") == "孤独第1章", "an attached trailing label is kept whole"
    assert metadata.translatable_title("第1章第2章 孤独") == "孤独", "stacked leading labels all go"
    assert metadata.translatable_title("第1章 前的回忆") == "第1章 前的回忆", "a particle after a separator still keeps the whole title"
    assert metadata.translatable_title("第1章：的回忆") == "第1章：的回忆"


def test_translatable_title_handles_case_and_full_width_digits():
    assert metadata.translatable_title("Bonus Chapter 1 孤独") == "Bonus 孤独", "Latin SPECIALS prefixes match in any case"
    assert metadata.translatable_title("Extras 2. 孤独") == "Extras 孤独"
    assert metadata.translatable_title("第１章 孤独") == "孤独", "full-width digits are numbering too"
    assert metadata.translatable_title("第１２章") is None
    assert metadata.translatable_title("１２. 孤独") == "孤独"


def test_a_title_reply_with_a_boolean_chapter_id_is_refused(db, store, router, llm):
    novel_id, _c1, _c2, _c3 = _seed(db)
    router.script(
        radiance=[
            {"title": "Example Book", "author": "Sample Author", "synopsis": "A short introduction."},
            {"titles": [{"chapter_id": True, "title": "The Long Road"}]},
        ]
    )
    with pytest.raises(metadata.MetadataError, match="unexpected chapter"):
        metadata.run(db, store, llm, novel_id)
    assert _stored_chapters(db, novel_id) == {}


def test_context_falls_back_to_seed_on_undecodable_style_but_keeps_spellings(db, store):
    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书", author="示例作者")
    library = agent_result.library_for(db, store, novel_id)
    library.root.mkdir(parents=True, exist_ok=True)
    library.style_path.write_bytes(b"\xff\xfe not utf-8")
    db.write(
        "insert into library_index(novel_id, term, target, kind, slug, updated_at) values(?,?,?,?,?,?)",
        (novel_id, "示例作者", "Sample Author", "person", "sample", repo.now()),
    )

    ctx = metadata._context(db, store, novel_id, "示例作者")

    assert STYLE_SEED in ctx, "an undecodable style.md falls back to the seed instead of crashing the job"
    assert "- 示例作者 → Sample Author" in ctx, "the decided spellings are still given"


def test_stored_helpers_show_stored_translations_and_hide_bare_numbers(db):
    novel_id, c1, c2, c3 = _seed(db)
    repo.set_metadata_translation(db, novel_id, 0, "title", target_text="Example Book")
    repo.set_metadata_translation(db, novel_id, 0, "author", target_text="Sample Author")
    assert metadata.stored_novel_metadata(db, repo.get_novel(db, novel_id)) == {
        "title": "Example Book",
        "author": "Sample Author",
    }
    repo.set_metadata_translation(db, novel_id, c1, "title", target_text="The Long Road")
    repo.set_metadata_translation(db, novel_id, c2, "title", target_text="Loneliness")
    repo.set_metadata_translation(db, novel_id, c3, "title", target_text="Loneliness")
    # A non-title field on a chapter is never a chapter title.
    repo.set_metadata_translation(db, novel_id, c1, "synopsis", target_text="Not a title")
    chapters = repo.chapters_in_order(db, novel_id)
    assert metadata.stored_chapter_metadata(db, novel_id, chapters) == {c1: "The Long Road", c3: "Loneliness"}, (
        "every stored title shows; the bare-number chapter (c2) has no translatable part"
    )
    assert metadata.stored_chapter_title(db, novel_id, chapters[1]) is None

    # A field emptied since its translation was stored shows nothing, though the row stays
    # until a redo clears it.
    db.write("update novels set synopsis = '' where id = ?", (novel_id,))
    repo.set_metadata_translation(db, novel_id, 0, "synopsis", target_text="A short introduction.")
    assert "synopsis" not in metadata.stored_novel_metadata(db, repo.get_novel(db, novel_id))
    assert repo.metadata_translation(db, novel_id, 0, "synopsis") is not None, "the row is hidden, not deleted"


def test_check_refuses_non_latin_scripts_and_number_label_titles():
    for bad in ("ｱｲｳ", "한글", "孤独"):
        with pytest.raises(metadata.MetadataError, match="Chinese"):
            metadata._check("title", bad)
    for bad in ("12", "Chapter 1", "12. The Road", "The Road Chapter 2"):
        with pytest.raises(metadata.MetadataError, match="number or label"):
            metadata._check("chapter title", bad, chapter_title=True)
    assert metadata._check("chapter title", "The Long Road", chapter_title=True) == "The Long Road"
    assert metadata._check("chapter title", "Bonus The Road", chapter_title=True) == "Bonus The Road"


def test_a_title_reply_that_is_only_a_number_is_refused(db, store, router, llm):
    novel_id, c1, _c2, c3 = _seed(db)
    router.script(
        radiance=[
            {"title": "Example Book", "author": "Sample Author", "synopsis": "A short introduction."},
            {"titles": [{"chapter_id": c1, "title": "Chapter 1"}, {"chapter_id": c3, "title": "Loneliness"}]},
        ]
    )
    with pytest.raises(metadata.MetadataError, match="number or label"):
        metadata.run(db, store, llm, novel_id)
    assert _stored_chapters(db, novel_id) == {}, "a label reply stores nothing for the chunk"


def test_pruning_old_terminal_metadata_jobs_unblocks_plain_enqueue(db):
    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书")
    first = metadata.enqueue_metadata(db, novel_id)
    jobs.park(db, first, "metadata: bad reply")
    follow = jobs.enqueue(db, "metadata", novel_id=novel_id)
    jobs.finish(db, follow, ok=True)
    db.write(
        "update jobs set finished_at = ? where state in ('parked', 'done')",
        (repo.now() - 90 * 86400,),
    )
    db.prune_history(ts=repo.now())
    assert jobs.counts(db) == {}, "both terminal rows go, not just the done one"
    assert metadata.enqueue_metadata(db, novel_id) is not None, "no stale parked row blocks a fresh ingest"


def test_a_non_retryable_router_error_parks_instead_of_waiting(db, store, router, monkeypatch):
    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", "mock-llm-key")
    db.set_setting(
        "provider",
        {"base_url": router.base_url, "model": "radiance", "api_key_env": "ARMARIUM_LLM_API_KEY", "retries": 0},
    )
    novel_id, _c1, _c2, _c3 = _seed(db)
    router.faults(status={"radiance": 401})
    worker = Worker(db=db, store=store, name="host:1:1:agent:1", purpose="agent")
    jobs.enqueue(db, "metadata", novel_id=novel_id)

    out = worker.tick(max_jobs=1)

    assert out and "metadata" in out[0][1]
    assert jobs.counts(db).get("parked") == 1 and not jobs.counts(db).get("ready"), "a refused key is parked, not retried forever"


def test_a_bad_reply_parks_instead_of_failing(db, store, router, monkeypatch):
    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", "mock-llm-key")
    db.set_setting(
        "provider",
        {"base_url": router.base_url, "model": "radiance", "api_key_env": "ARMARIUM_LLM_API_KEY", "retries": 0},
    )
    novel_id, _c1, _c2, _c3 = _seed(db)
    router.script(radiance=[{"title": "例书", "author": "Sample Author", "synopsis": "A short introduction."}])
    worker = Worker(db=db, store=store, name="host:1:1:agent:1", purpose="agent")
    jobs.enqueue(db, "metadata", novel_id=novel_id)

    out = worker.tick(max_jobs=1)

    assert out and "metadata" in out[0][1]
    assert jobs.counts(db).get("parked") == 1 and not jobs.counts(db).get("failed"), (
        "a bad reply is parked for a human, not silently failed"
    )


def test_backfill_refuses_a_missing_or_archived_novel(db):
    with pytest.raises(ValueError, match="no such non-archived novel"):
        metadata.backfill(db, novel_id=999)
    novel_id = repo.create_novel(db, "https://shape-a.example/read/1/", title="例书")
    db.write("update novels set archived = 1 where id = ?", (novel_id,))
    with pytest.raises(ValueError, match="no such non-archived novel"):
        metadata.backfill(db, novel_id=novel_id)


def test_force_retranslates_everything_even_when_stored(db, store, router, llm):
    novel_id, c1, _c2, c3 = _seed(db)
    _script(
        router,
        {"title": "Example Book", "author": "Sample Author", "synopsis": "A short introduction."},
        {"titles": [{"chapter_id": c1, "title": "The Long Road"}, {"chapter_id": c3, "title": "Loneliness"}]},
    )
    metadata.run(db, store, llm, novel_id)
    assert len(router.requests()) == 2

    # A normal run is a no-op now; a forced one spends calls again and replaces the rows.
    router.script(
        radiance=[
            {"title": "Example Book, Revised", "author": "Sample Author", "synopsis": "A short introduction."},
            {
                "titles": [
                    {"chapter_id": c1, "title": "The Long Road, Revised"},
                    {"chapter_id": c3, "title": "Loneliness"},
                ]
            },
        ]
    )
    out = metadata.run(db, store, llm, novel_id, force=True)
    assert out["translated"] == 5 and len(router.requests()) == 4
    assert _stored_novel(db, novel_id)["title"] == "Example Book, Revised"
    assert _stored_chapters(db, novel_id)[c1] == "The Long Road, Revised"
    assert metadata.run(db, store, llm, novel_id)["status"] == "metadata already up to date", "a force run leaves nothing pending"


def test_force_upgrades_a_ready_job_and_queues_behind_a_claimed_one(db):
    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书")
    first = metadata.enqueue_metadata(db, novel_id)
    assert first is not None
    assert metadata.enqueue_metadata(db, novel_id, force=True) == first, "a ready job is upgraded, not duplicated"
    assert jobs.row(db, first)["payload"] == {"force": True}
    db.write("update jobs set state = 'claimed' where id = ?", (first,))
    second = metadata.enqueue_metadata(db, novel_id, force=True)
    assert second is not None and second != first, "a force job queues behind the claimed one"
    assert jobs.row(db, second)["payload"] == {"force": True}


def test_force_queues_behind_claimed_even_when_a_parked_job_exists(db):
    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书")
    first = metadata.enqueue_metadata(db, novel_id)
    assert first is not None
    jobs.park(db, first, "metadata: bad reply")
    claimed = jobs.enqueue(db, "metadata", novel_id=novel_id)
    assert claimed is not None and claimed != first
    db.write("update jobs set state = 'claimed' where id = ?", (claimed,))
    second = metadata.enqueue_metadata(db, novel_id, force=True)
    assert second is not None and second not in (first, claimed), (
        "a redo queues behind the claimed run, it does not resurrect the parked job beside it"
    )
    assert jobs.row(db, first) is None, "the follow-up supersedes the parked row; keeping it would block later plain enqueues"
    assert jobs.row(db, second)["payload"] == {"force": True}


def test_a_parked_job_superseded_by_a_successful_follow_up_does_not_block_new_ingests(db):
    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书")
    first = metadata.enqueue_metadata(db, novel_id)
    assert first is not None
    claimed = jobs.claim(db, "w1", types=("metadata",))
    assert claimed.id == first
    follow = metadata.enqueue_metadata(db, novel_id)
    assert follow is not None and follow != first, "an ingest mid-run queues a follow-up"
    jobs.park(db, first, "metadata: bad reply")
    claimed = jobs.claim(db, "w2", types=("metadata",))
    assert claimed.id == follow
    jobs.finish(db, follow, ok=True)
    nxt = metadata.enqueue_metadata(db, novel_id)
    assert nxt is not None and nxt not in (first, follow), "a stale parked row must not block a fresh ingest"
    assert jobs.row(db, first) is None
    assert jobs.counts(db) == {"done": 1, "ready": 1}


def test_a_ready_job_drops_a_parked_duplicate_beside_it(db):
    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书")
    first = metadata.enqueue_metadata(db, novel_id)
    assert first is not None
    claimed = jobs.claim(db, "w1", types=("metadata",))
    assert claimed.id == first
    follow = metadata.enqueue_metadata(db, novel_id)
    assert follow is not None and follow != first
    jobs.park(db, first, "metadata: bad reply")
    assert metadata.enqueue_metadata(db, novel_id) == follow, "the ready follow-up is the waiting job"
    assert jobs.row(db, first) is None, "the parked duplicate beside a ready job is stale"


def test_a_done_job_supersedes_an_older_parked_job_but_not_a_newer_one(db):
    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书")
    first = metadata.enqueue_metadata(db, novel_id)
    assert first is not None
    jobs.park(db, first, "metadata: bad reply")
    later = jobs.enqueue(db, "metadata", novel_id=novel_id)
    assert later is not None and later != first
    claimed = jobs.claim(db, "w1", types=("metadata",))
    assert claimed.id == later
    jobs.finish(db, later, ok=True)
    nxt = metadata.enqueue_metadata(db, novel_id)
    assert nxt is not None and nxt not in (first, later), "the successful run replaced the parked row"
    assert jobs.row(db, first) is None
    # A failure after the successful run is the newest record again.
    jobs.park(db, nxt, "metadata: bad reply")
    assert metadata.enqueue_metadata(db, novel_id) is None, "a parked job newer than any done job is still the operator's"


def test_force_upgrade_of_a_waiting_ready_job_clears_the_wait(db):
    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书")
    first = metadata.enqueue_metadata(db, novel_id)
    assert first is not None
    db.write("update jobs set not_before = ?, last_error = 'metadata: router 500' where id = ?", (repo.now() + 3600, first))
    assert metadata.enqueue_metadata(db, novel_id, force=True) == first
    row = jobs.row(db, first)
    assert row["payload"] == {"force": True} and row["not_before"] is None and row["last_error"] is None, (
        "a redo asked for now must not wait out the previous retry delay"
    )


def test_enqueue_metadata_queues_nothing_for_a_missing_or_archived_novel(db):
    assert metadata.enqueue_metadata(db, 999) is None
    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书")
    db.write("update novels set archived = 1 where id = ?", (novel_id,))
    assert metadata.enqueue_metadata(db, novel_id) is None
    assert metadata.enqueue_metadata(db, novel_id, force=True) is None
    assert jobs.counts(db) == {}, "an archived novel gets no metadata job to park on claim"


def test_force_resurrects_only_one_parked_metadata_job(db):
    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书")
    first = metadata.enqueue_metadata(db, novel_id)
    assert first is not None
    jobs.park(db, first, "metadata: bad reply")
    second = jobs.enqueue(db, "metadata", novel_id=novel_id)
    assert second is not None and second != first
    jobs.park(db, second, "metadata: bad reply")
    assert metadata.enqueue_metadata(db, novel_id, force=True) == first
    row = jobs.row(db, first)
    assert row["state"] == "ready" and row["payload"] == {"force": True}, "the oldest parked row comes back, as a force job"
    assert jobs.row(db, second) is None, "duplicate parked rows are removed, not resurrected as a second force run"
    assert jobs.counts(db) == {"ready": 1}


def test_enqueue_metadata_collapses_duplicate_ready_jobs(db):
    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书")
    first = metadata.enqueue_metadata(db, novel_id)
    assert first is not None
    # A duplicate ready row `jobs.enqueue` would never create (it dedups), e.g. left by a direct insert.
    db.insert(
        "insert into jobs(type, novel_id, chapter_id, payload_json, priority, state, created_at) values(?,?,?,?,?,'ready',?)",
        ("metadata", novel_id, None, "{}", jobs.METADATA_PRIORITY, repo.now()),
    )
    assert metadata.enqueue_metadata(db, novel_id) == first, "a ready job is not duplicated: the waiting job is returned"
    assert jobs.counts(db) == {"ready": 1}, "the duplicate ready row collapses onto the oldest"
    assert jobs.row(db, first) is not None


def test_backfill_counts_a_follow_up_behind_a_claimed_job_once(db):
    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书")
    first = metadata.enqueue_metadata(db, novel_id)
    assert first is not None
    db.write("update jobs set state = 'claimed' where id = ?", (first,))
    assert metadata.backfill(db, novel_id=novel_id) == 1, "the follow-up behind the claimed job is newly queued"
    assert metadata.backfill(db, novel_id=novel_id) == 0, "the ready follow-up is already waiting"
    assert jobs.counts(db) == {"claimed": 1, "ready": 1}


def test_force_run_clears_translations_whose_source_is_gone(db, store, router, llm):
    novel_id, c1, _c2, c3 = _seed(db)
    _script(
        router,
        {"title": "Example Book", "author": "Sample Author", "synopsis": "A short introduction."},
        {"titles": [{"chapter_id": c1, "title": "The Long Road"}, {"chapter_id": c3, "title": "Loneliness"}]},
    )
    metadata.run(db, store, llm, novel_id)
    assert _stored_novel(db, novel_id)["synopsis"] == "A short introduction."
    # The synopsis is emptied and chapter 1's title becomes a bare number: a
    # redo must drop both stored translations, not leave them on display.
    db.write("update novels set synopsis = '' where id = ?", (novel_id,))
    repo.upsert_chapter(db, novel_id, number=1, title="第1章", url="u1")
    router.script(
        radiance=[
            {"title": "Example Book, Revised", "author": "Sample Author"},
            {"titles": [{"chapter_id": c3, "title": "Loneliness, Revised"}]},
        ]
    )
    metadata.run(db, store, llm, novel_id, force=True)
    assert _stored_novel(db, novel_id) == {"title": "Example Book, Revised", "author": "Sample Author"}, (
        "an emptied field's translation is cleared, not kept"
    )
    assert repo.metadata_translation(db, novel_id, c1, "title") is None, "a bare-number title's translation is cleared"
    assert _stored_chapters(db, novel_id) == {c3: "Loneliness, Revised"}


def test_context_falls_back_when_library_or_spellings_fail(db, store, monkeypatch):
    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书", author="示例作者")
    db.write(
        "insert into library_index(novel_id, term, target, kind, slug, updated_at) values(?,?,?,?,?,?)",
        (novel_id, "示例作者", "Sample Author", "person", "sample", repo.now()),
    )

    def broken_library(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(agent_result, "library_for", broken_library)
    ctx = metadata._context(db, store, novel_id, "示例作者")
    assert STYLE_SEED in ctx, "a library lookup failure falls back to the seed, not a crashed job"
    assert "- 示例作者 → Sample Author" in ctx, "the decided spellings are still given"

    monkeypatch.undo()

    def broken_spellings(*args, **kwargs):
        raise RuntimeError("index unavailable")

    monkeypatch.setattr(metadata.library_index, "occurring", broken_spellings)
    ctx = metadata._context(db, store, novel_id, "示例作者")
    assert STYLE_SEED in ctx and "Decided spellings" not in ctx, "a spellings failure degrades to no spellings"


def test_a_database_error_in_metadata_waits_and_bad_provider_config_parks(db, store, router, monkeypatch):
    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", "mock-llm-key")
    db.set_setting(
        "provider",
        {"base_url": router.base_url, "model": "radiance", "api_key_env": "ARMARIUM_LLM_API_KEY", "retries": 0},
    )
    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书")

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(metadata, "run", locked)
    assert jobs.enqueue(db, "metadata", novel_id=novel_id)
    worker = Worker(db=db, store=store, name="host:1:1:agent:1", purpose="agent")
    out = worker.tick(max_jobs=1)
    assert out and "metadata database" in out[0][1]
    assert jobs.counts(db) == {"ready": 1}, "a locked database waits, it is not parked"

    monkeypatch.undo()
    db.write("update jobs set not_before = null where type = 'metadata'")
    db.set_setting("provider", {"base_url": "http://router.example/v1", "model": "radiance", "retries": "bogus"})
    assert jobs.enqueue(db, "metadata", novel_id=novel_id) is None, "the waiting job is not duplicated"
    out = worker.tick(max_jobs=1)
    assert out and "provider config" in out[0][1]
    assert jobs.counts(db).get("parked") == 1, "unusable provider settings park with the reason named"


def test_backfill_force_upgrade_of_a_ready_job_is_not_counted_as_queued(db):
    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书")
    first = metadata.enqueue_metadata(db, novel_id)
    assert first is not None
    assert metadata.backfill(db, novel_id=novel_id, force=True) == 0, "an upgraded ready job was already queued"
    assert jobs.row(db, first)["payload"] == {"force": True}
    jobs.park(db, first, "metadata: bad reply")
    assert metadata.backfill(db, novel_id=novel_id, force=True) == 1, "a resurrected parked job is newly queued"


class _FakeVM:
    def __init__(self, probe_result):
        self._probe = probe_result

    def healthz(self):
        return {}

    def probe(self, url):
        return self._probe


def _poll(db, store, novel_id, probe_result):
    db.set_setting("site_request_gap_s", 0)
    worker = Worker(db=db, store=store, vm=_FakeVM(probe_result), purpose="scrape")
    return worker.handle_poll(jobs.Job(1, "poll", novel_id, None, {}))


def test_metadata_is_claimed_before_chapter_work(db):
    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书")
    chapter_id, _ = repo.upsert_chapter(db, novel_id, number=1, title="第1章 孤独", url="u1")
    jobs.enqueue(db, "translate", novel_id=novel_id, chapter_id=chapter_id)
    metadata_id = metadata.enqueue_metadata(db, novel_id)
    assert metadata_id is not None
    assert jobs.row(db, metadata_id)["priority"] == jobs.METADATA_PRIORITY
    claimed = jobs.claim(db, "test-worker", types=("translate", "metadata"))
    assert claimed is not None and claimed.type == "metadata", "metadata goes first: it is quick"


def test_a_second_poll_records_no_source_fields_but_still_marks_completion(db, store):
    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书", author="示例作者")
    repo.set_novel_meta(db, novel_id, synopsis="这是一个简介。", status="连载中")
    db.write("update novels set state = 'up-to-date' where id = ?", (novel_id,))
    first = {"title": "改过的书名", "author": "示例作者", "synopsis": "改过的简介。", "status": "连载中", "chapters": []}
    assert "no new chapters" in _poll(db, store, novel_id, first)["status"]
    assert repo.get_novel(db, novel_id)["synopsis"] == "改过的简介。", "the first probe records the source"
    second = {"title": "又改过的书名", "author": "另一个作者", "synopsis": "又改过的简介。", "status": "连载中", "chapters": []}
    assert "no new chapters" in _poll(db, store, novel_id, second)["status"]
    row = repo.get_novel(db, novel_id)
    assert (row["title"], row["synopsis"]) == ("改过的书名", "改过的简介。"), "a later probe must not overwrite the first probe's fields"
    done = {"title": "又改过的书名", "author": "另一个作者", "synopsis": "又改过的简介。", "status": "已完结", "chapters": []}
    assert "no new chapters" in _poll(db, store, novel_id, done)["status"]
    row = repo.get_novel(db, novel_id)
    assert row["complete"] == 1 and row["status"] == "已完结", "completion between polls is still recorded"
    assert row["synopsis"] == "改过的简介。"


def test_first_poll_records_fields_even_after_ingest_stamped_last_poll(db, store):
    # Ingest stamps `last_poll` on every scrape, so `last_poll` cannot say whether a
    # poll probe has recorded the source fields: the first poll must still record them.
    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书", author="示例作者")
    repo.set_novel_meta(db, novel_id, synopsis="旧简介。", status="连载中")
    db.write("update novels set last_poll = ? where id = ?", (repo.now(), novel_id))
    db.write("update novels set state = 'up-to-date' where id = ?", (novel_id,))
    first = {"title": "改过的书名", "author": "示例作者", "synopsis": "改过的简介。", "status": "连载中", "chapters": []}
    assert "no new chapters" in _poll(db, store, novel_id, first)["status"]
    row = repo.get_novel(db, novel_id)
    assert (row["title"], row["synopsis"]) == ("改过的书名", "改过的简介。"), "the first poll records, ingest's stamp notwithstanding"
    assert row["poll_meta_recorded"] == sum(POLL_META_BITS.values()), "all three fields recorded"
    second = {"title": "又改过的书名", "author": "另一个作者", "synopsis": "又改过的简介。", "status": "连载中", "chapters": []}
    assert "no new chapters" in _poll(db, store, novel_id, second)["status"]
    row = repo.get_novel(db, novel_id)
    assert (row["title"], row["synopsis"]) == ("改过的书名", "改过的简介。"), "and the second poll still freezes"


def test_a_poll_that_extracts_nothing_does_not_spend_the_first_recording(db, store):
    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书", author="示例作者")
    repo.set_novel_meta(db, novel_id, synopsis="旧简介。", status="连载中")
    db.write("update novels set state = 'up-to-date' where id = ?", (novel_id,))
    assert "no new chapters" in _poll(db, store, novel_id, {"chapters": []})["status"]
    assert repo.get_novel(db, novel_id)["poll_meta_recorded"] == 0, (
        "an empty probe leaves the first recording for a probe that finds something"
    )
    first = {"title": "改过的书名", "author": "示例作者", "synopsis": "改过的简介。", "status": "连载中", "chapters": []}
    assert "no new chapters" in _poll(db, store, novel_id, first)["status"]
    assert repo.get_novel(db, novel_id)["synopsis"] == "改过的简介。"


def test_a_status_only_probe_records_no_fields(db, store):
    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书", author="示例作者")
    repo.set_novel_meta(db, novel_id, synopsis="旧简介。", status="连载中")
    db.write("update novels set state = 'up-to-date' where id = ?", (novel_id,))
    assert "no new chapters" in _poll(db, store, novel_id, {"status": "连载中", "chapters": []})["status"]
    row = repo.get_novel(db, novel_id)
    assert row["poll_meta_recorded"] == 0, "status alone is not a source field"
    assert row["synopsis"] == "旧简介。"
    first = {"title": "改过的书名", "author": "示例作者", "synopsis": "改过的简介。", "status": "连载中", "chapters": []}
    assert "no new chapters" in _poll(db, store, novel_id, first)["status"]
    assert repo.get_novel(db, novel_id)["synopsis"] == "改过的简介。"


def test_a_blank_probe_records_nothing_and_wipes_nothing(db, store):
    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书", author="示例作者")
    repo.set_novel_meta(db, novel_id, synopsis="旧简介。", status="连载中")
    db.write("update novels set state = 'up-to-date' where id = ?", (novel_id,))
    blank = {"title": "  ", "author": "", "synopsis": "   ", "status": "  ", "chapters": []}
    assert "no new chapters" in _poll(db, store, novel_id, blank)["status"]
    row = repo.get_novel(db, novel_id)
    assert (row["title"], row["author"], row["synopsis"], row["status"]) == ("例书", "示例作者", "旧简介。", "连载中"), (
        "blank probe values are not yields and must not overwrite what is stored"
    )
    assert row["poll_meta_recorded"] == 0, "blank values spend no bits"
    first = {"title": "改过的书名", "author": "示例作者", "synopsis": "改过的简介。", "status": "连载中", "chapters": []}
    assert "no new chapters" in _poll(db, store, novel_id, first)["status"]
    assert repo.get_novel(db, novel_id)["synopsis"] == "改过的简介。"


def test_a_partial_probe_records_only_the_fields_it_has(db, store):
    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书", author="示例作者")
    repo.set_novel_meta(db, novel_id, synopsis="旧简介。", status="连载中")
    db.write("update novels set state = 'up-to-date' where id = ?", (novel_id,))
    assert "no new chapters" in _poll(db, store, novel_id, {"title": "改过的书名", "status": "连载中", "chapters": []})["status"]
    row = repo.get_novel(db, novel_id)
    assert row["title"] == "改过的书名" and row["synopsis"] == "旧简介。", "only the field the probe had is recorded"
    assert row["poll_meta_recorded"] == POLL_META_BITS["title"]
    second = {"title": "又改过的书名", "author": "另一个作者", "synopsis": "改过的简介。", "status": "连载中", "chapters": []}
    assert "no new chapters" in _poll(db, store, novel_id, second)["status"]
    row = repo.get_novel(db, novel_id)
    assert (row["title"], row["author"], row["synopsis"]) == ("改过的书名", "另一个作者", "改过的简介。"), (
        "the recorded title freezes; the fields the first probe missed are still filled"
    )
    assert row["poll_meta_recorded"] == sum(POLL_META_BITS.values())


def test_opening_a_pre_existing_db_adds_poll_meta_recorded(tmp_path):
    from app.db import DB

    path = tmp_path / "old.db"
    old = DB.open(path)
    old.conn.execute("alter table novels drop column poll_meta_recorded")
    old.close()
    reopened = DB.open(path)
    try:
        cols = {r[1] for r in reopened.conn.execute("pragma table_info(novels)")}
        assert "poll_meta_recorded" in cols
        novel_id = repo.create_novel(reopened, "https://shape-a.example/read/27965/", title="例书")
        assert repo.get_novel(reopened, novel_id)["poll_meta_recorded"] == 0
    finally:
        reopened.close()


def test_concurrent_open_of_a_legacy_db_adds_the_column_once(tmp_path):
    from app.db import DB

    path = tmp_path / "legacy.db"
    old = DB.open(path)
    old.conn.execute("alter table novels drop column poll_meta_recorded")
    old.close()
    errors: list[str] = []

    def open_it() -> None:
        try:
            DB.open(path).close()
        except Exception as e:
            errors.append(f"{type(e).__name__}: {e}")

    threads = [threading.Thread(target=open_it) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not errors, errors[:3]
    cols = {r[1] for r in DB.open(path).conn.execute("pragma table_info(novels)")}
    assert "poll_meta_recorded" in cols


def _finish_only_chapter(db, novel_id):
    chapter_id = repo.chapters_in_order(db, novel_id)[0]["id"]
    revision_id = repo.get_chapter(db, chapter_id)["current_revision"]
    db.write(
        "insert into translations(chapter_id, revision_id, created_at, target_path, status) values(?, ?, ?, 'x.md', 'final')",
        (chapter_id, revision_id, repo.now()),
    )
    db.write("update chapters set state = 'final', current_translation = 1 where id = ?", (chapter_id,))
    return chapter_id


def test_ingest_state_counts_only_this_novels_pending_jobs(db, store):
    from app.ingest import ScrapePayload
    from app.ingest import apply as ingest_apply

    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书")
    other_id = repo.create_novel(db, "https://shape-a.example/read/27966/", title="他书")
    payload = ScrapePayload(novel_id=novel_id, chapters=[{"number": 1, "title": "第1章 孤独", "url": "u1", "text": "第一章正文内容。"}])
    ingest_apply(db, store, payload)
    # Park this novel's metadata job: ingest must not queue a fresh one, so
    # only this novel's own remaining work decides the state.
    meta = [j for j in jobs.queue(db, 10) if j["type"] == "metadata"][0]
    jobs.park(db, meta["id"], "metadata: bad reply")
    jobs.enqueue(db, "scrape", novel_id=other_id, payload={"url": "https://shape-a.example/read/27966/", "mode": "bulk"})
    _finish_only_chapter(db, novel_id)
    ingest_apply(db, store, payload)
    assert repo.get_novel(db, novel_id)["state"] == "up-to-date", "another novel's ready job is not this novel's pending work"
    assert "1 done, 0 queued" in repo.get_novel(db, novel_id)["progress"]


def test_ingest_state_counts_a_claimed_job_as_pending(db, store):
    from app.ingest import ScrapePayload
    from app.ingest import apply as ingest_apply

    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书")
    payload = ScrapePayload(novel_id=novel_id, chapters=[{"number": 1, "title": "第1章 孤独", "url": "u1", "text": "第一章正文内容。"}])
    ingest_apply(db, store, payload)
    meta = [j for j in jobs.queue(db, 10) if j["type"] == "metadata"][0]
    db.write("update jobs set state = 'claimed' where id = ?", (meta["id"],))
    db.write("delete from jobs where type = 'translate'")
    _finish_only_chapter(db, novel_id)
    ingest_apply(db, store, payload)
    # The claimed metadata job queues a ready follow-up: both are pending.
    assert repo.get_novel(db, novel_id)["state"] == "translating"
    assert "1 done, 2 queued" in repo.get_novel(db, novel_id)["progress"], "the claimed job counts as pending, not only the follow-up"


def _ingest_with_claimed_dispatcher(db, store, dispatch_type):
    """Ingest a finished novel while its dispatching job is still claimed, as a live submit does."""
    from app.ingest import ScrapePayload
    from app.ingest import apply as ingest_apply

    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书")
    payload = ScrapePayload(novel_id=novel_id, chapters=[{"number": 1, "title": "第1章 孤独", "url": "u1", "text": "第一章正文内容。"}])
    ingest_apply(db, store, payload)
    meta = [j for j in jobs.queue(db, 10) if j["type"] == "metadata"][0]
    jobs.park(db, meta["id"], "metadata: bad reply")
    db.write("delete from jobs where type = 'translate'")
    _finish_only_chapter(db, novel_id)
    jobs.enqueue(db, dispatch_type, novel_id=novel_id, payload={"url": "https://shape-a.example/read/27965/", "mode": "bulk"})
    assert jobs.claim(db, "w1", types=(dispatch_type,)) is not None
    ingest_apply(db, store, payload)
    return novel_id


def test_ingest_state_ignores_the_claimed_scrape_that_dispatched_it(db, store):
    novel_id = _ingest_with_claimed_dispatcher(db, store, "scrape")
    assert repo.get_novel(db, novel_id)["state"] == "up-to-date", "the dispatching claim is this ingest, not outstanding work"
    assert "1 done, 0 queued" in repo.get_novel(db, novel_id)["progress"]


def test_ingest_state_ignores_the_claimed_poll_that_dispatched_it(db, store):
    novel_id = _ingest_with_claimed_dispatcher(db, store, "poll")
    assert repo.get_novel(db, novel_id)["state"] == "up-to-date", "the dispatching claim is this ingest, not outstanding work"
    assert "1 done, 0 queued" in repo.get_novel(db, novel_id)["progress"]


def test_ingest_state_counts_the_metadata_job_it_just_queued(db, store):
    from app.ingest import ScrapePayload
    from app.ingest import apply as ingest_apply

    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书")
    payload = ScrapePayload(novel_id=novel_id, chapters=[{"number": 1, "title": "第1章 孤独", "url": "u1", "text": "第一章正文内容。"}])
    ingest_apply(db, store, payload)
    chapter_id = repo.chapters_in_order(db, novel_id)[0]["id"]
    # The chapter is done and its text is unchanged: the second ingest queues
    # nothing but metadata, and that is still work outstanding.
    db.write("delete from jobs")
    revision_id = repo.get_chapter(db, chapter_id)["current_revision"]
    db.write(
        "insert into translations(chapter_id, revision_id, created_at, target_path, status) values(?, ?, ?, 'x.md', 'final')",
        (chapter_id, revision_id, repo.now()),
    )
    db.write("update chapters set state = 'final', current_translation = 1 where id = ?", (chapter_id,))
    ingest_apply(db, store, payload)
    assert repo.get_novel(db, novel_id)["state"] == "translating", "metadata pending is not up-to-date"
    assert [j for j in jobs.queue(db, 10) if j["type"] == "metadata" and j["state"] == "ready"]


def test_a_poll_never_queues_metadata(db, store):
    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书", author="示例作者")
    repo.set_novel_meta(db, novel_id, synopsis="这是一个简介。", status="连载中")
    db.write("update novels set state = 'up-to-date' where id = ?", (novel_id,))
    changed = {"title": "改过的书名", "author": "示例作者", "synopsis": "改过的简介。", "status": "连载中", "chapters": []}
    assert "no new chapters" in _poll(db, store, novel_id, changed)["status"]
    assert repo.get_novel(db, novel_id)["synopsis"] == "改过的简介。", "the probe still records the new source"
    assert jobs.counts(db).get("ready", 0) == 0, "even a changed synopsis queues no metadata job; the redo does that"
