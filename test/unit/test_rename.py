"""Renaming a decided name: the one library write that reaches back into the book.

The interesting cases are the ones a rename can get quietly wrong: a two-word form that must not be
half-replaced, a stored object that must not be edited, an annotation whose span no longer exists.
"""

from __future__ import annotations

from app import repo
from app.env import Config
from app.library import index as lib_index
from app.library import rename
from app.library.entries import Entry, read, write
from app.library.layout import for_novel


def cast(db, cfg, novel_id, entry: Entry):
    lib = for_novel(cfg, novel_id, title="例书")
    lib.ensure()
    digest = write(lib.entry_path(entry.slug), entry)
    lib_index.sync(db, novel_id, entry, digest=digest, path=str(lib.entry_path(entry.slug)))
    return lib


def chapter_with_text(db, store, cfg, novel_id, chapter, text, *, state="final", annotations=()):
    """One chapter whose current translation is `text`, as the app leaves it after a clean review."""
    chapter_id, revision_id = chapter
    _digest, path = store.put_text("translations", novel_id, text)
    tid = repo.add_translation(
        db,
        chapter_id,
        revision_id,
        model="radiance",
        prompt_version="agent:000000000000",
        target_path=path,
        status=state,
        completeness_ratio=1.0,
    )
    repo.set_translation_tokens(db, tid, 400, 120)
    if annotations:
        repo.add_annotations(db, tid, list(annotations))
    repo.set_current_translation(db, chapter_id, tid)
    repo.set_chapter_state(db, chapter_id, state)
    return chapter_id, tid


def test_spellings_are_longest_first_and_in_a_stable_order():
    """The order is a correctness rule (a short form must never run over a long one) and the tie-break is
    a report rule: the same entry has to produce the same list twice."""
    entry = Entry(term="风", target="Feng", aliases=("Feng Lord", "Lord Feng"))
    assert rename.spellings(entry) == ["Feng Lord", "Lord Feng", "Feng"]
    assert rename.spellings(entry) == rename.spellings(entry)


def test_a_rename_stores_a_new_object_and_moves_the_pointer(db, store, tmp_path, novel, chapter):
    cfg = Config(db_path=str(db.path), store_root=str(store.root))
    text = "Xi Zhi met Feng Lord at the gate.  Xi Zhi said nothing to Ming Ye.\n"
    chapter_id, old_id = chapter_with_text(db, store, cfg, novel, chapter, text)
    lib = cast(
        db,
        cfg,
        novel,
        Entry(
            term="西稚",
            target="Xi Zhi",
            aliases=("Xizhi",),
            gender="female",
            locked=("target",),
            body="## who\nRoommate.",
        ),
    )

    out = rename.rename_target(db, store, lib, "西稚", "Sai")
    assert out["ok"] and out["re_rendered"] == [1] and out["requeued"] == [] and out["unchanged"] == []

    now = repo.get_chapter(db, chapter_id)
    new_id = int(now["current_translation"])
    assert new_id != old_id, "a rename is a new candidate, not an edit"
    assert store.text_of(repo.get_translation(db, new_id)["target_path"]) == (
        "Sai met Feng Lord at the gate.  Sai said nothing to Ming Ye.\n"
    )
    # the object the rename replaced is untouched: the store is immutable, and a rename is not a licence
    assert store.text_of(repo.get_translation(db, old_id)["target_path"]).count("Xi Zhi") == 2
    row = repo.get_translation(db, new_id)
    assert row["status"] == "final" and row["model"] == "re-render"
    assert (row["tokens_in"], row["tokens_out"]) == (400, 120), "a re-render costs no tokens"
    assert read(lib.entry_path("西稚"))[0].target == "Sai"
    assert [r["target"] for r in lib_index.rows(db, novel) if r["term"] == "西稚"] == ["Sai"]


def test_a_two_word_name_is_not_left_half_renamed(db, store, tmp_path, novel, chapter):
    """`Feng` inside `Feng Lord` is the failure: the book ends up with `Sai Lord` where a two-word
    decision was made, and nothing downstream can tell that it happened."""
    cfg = Config(db_path=str(db.path), store_root=str(store.root))
    chapter_id, _tid = chapter_with_text(
        db, store, cfg, novel, chapter, "Feng Lord greeted Feng at the gate. Feng Lord again.\n"
    )
    cast(db, cfg, novel, Entry(term="风", target="Feng", aliases=("Feng Lord",)))

    rename.re_render(
        db, store, novel, rename.spellings(Entry(term="风", target="Feng", aliases=("Feng Lord",))), "Vane"
    )
    new_id = int(repo.get_chapter(db, chapter_id)["current_translation"])
    text = store.text_of(repo.get_translation(db, new_id)["target_path"])
    assert text == "Vane greeted Vane at the gate. Vane again.\n", text
    assert "Vane Lord" not in text


def test_a_chapter_still_being_worked_on_is_queued_not_rewritten(db, store, tmp_path, novel, chapter):
    from app import jobs

    cfg = Config(db_path=str(db.path), store_root=str(store.root))
    chapter_id, tid = chapter_with_text(db, store, cfg, novel, chapter, "Xi Zhi waited.\n", state="candidate")
    lib = cast(db, cfg, novel, Entry(term="西稚", target="Xi Zhi"))

    out = rename.rename_target(db, store, lib, "西稚", "Sai")
    assert out["requeued"] == [1] and out["re_rendered"] == []
    assert int(repo.get_chapter(db, chapter_id)["current_translation"]) == tid, "the candidate stands"
    claimed = jobs.claim(db, "test", types=("review",))
    assert claimed is not None and int(claimed.chapter_id) == chapter_id


def test_annotations_follow_the_rename(db, store, tmp_path, novel, chapter):
    """A note written on the renamed name has to move with it, and a note written anywhere else comes
    across untouched. A footnote left pointing at the wrong word is worse than a missing one."""
    cfg = Config(db_path=str(db.path), store_root=str(store.root))
    text = "Xi Zhi met Ming Ye.  Xi Zhi said nothing.\n"
    chapter_id, tid = chapter_with_text(
        db,
        store,
        cfg,
        novel,
        chapter,
        text,
        annotations=[
            {
                "span_start": text.index("Xi Zhi"),
                "span_end": text.index("Xi Zhi") + 6,
                "kind": "idiom",
                "note": "name",
            },
            {
                "span_start": text.index("said nothing"),
                "span_end": text.index("said nothing") + 12,
                "kind": "note",
                "note": "flat",
            },
        ],
    )
    lib = cast(db, cfg, novel, Entry(term="西稚", target="Xi Zhi", aliases=("Xi-Zhi",)))

    out = rename.rename_target(db, store, lib, "西稚", "Sai")
    assert out["re_rendered"] == [1]
    new_id = int(repo.get_chapter(db, chapter_id)["current_translation"])
    new_text = store.text_of(repo.get_translation(db, new_id)["target_path"])
    notes = {a["note"]: a for a in repo.annotations_for(db, new_id)}
    assert set(notes) == {"name", "flat"}, notes
    assert new_text[notes["name"]["span_start"] : notes["name"]["span_end"]] == "Sai"
    assert new_text[notes["flat"]["span_start"] : notes["flat"]["span_end"]] == "said nothing"


def test_an_annotation_that_cannot_follow_is_dropped_and_counted(db, store, tmp_path, novel, chapter):
    """The other half of the promise: nothing is left pointing at the wrong word, and the report says
    how many were lost."""
    copied, dropped = rename._reanchor(
        db,
        1,
        "Xi Zhi stood where the gate had been.\n",
        "the wall stood where the gate had been.\n",
        [{"span_start": 0, "span_end": 6, "kind": "idiom", "note": "name"}],
        ["Xi Zhi"],
        "Sai",
    )
    assert (copied, dropped) == (0, 1)
    assert repo.annotations_for(db, 1) == [], "a dropped annotation is not copied onto the new object"


def test_a_rename_that_changes_nothing_is_refused(db, store, tmp_path, novel, chapter):
    cfg = Config(db_path=str(db.path), store_root=str(store.root))
    chapter_id, tid = chapter_with_text(db, store, cfg, novel, chapter, "Xi Zhi waited.\n")
    lib = cast(db, cfg, novel, Entry(term="西稚", target="Xi Zhi"))

    assert not rename.rename_target(db, store, lib, "西稚", "")["ok"]
    assert not rename.rename_target(db, store, lib, "西稚", "Xi Zhi")["ok"]
    assert not rename.rename_target(db, store, lib, "无此名", "Nobody")["ok"]
    assert int(repo.get_chapter(db, chapter_id)["current_translation"]) == tid, "nothing moved"
