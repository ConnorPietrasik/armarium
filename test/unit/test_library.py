"""The library: entries as files, the index as a cache, and the rules that keep an agent honest."""

from __future__ import annotations

import threading
import time

import pytest

from app.db import DB
from app.env import Config
from app.library import entries
from app.library import index as lib_index
from app.library.entries import (
    ENTRY_WORDS,
    SLOT_WORDS,
    Entry,
    EntryError,
    patch,
    read,
    serialize,
    slug_of,
    write,
)
from app.library.layout import Library, LibraryPath, for_novel, root_for
from app.library.reconcile import main as reconcile_main
from app.library.reconcile import rebuild_novel


@pytest.fixture
def cfg(tmp_path) -> Config:
    return Config(db_path=str(tmp_path / "armarium.sqlite3"), store_root=str(tmp_path / "store"))


@pytest.fixture
def lib(tmp_path, novel) -> Library:
    out = Library(novel_id=novel, root=tmp_path / f"{novel}-ditou-mao")
    out.ensure()
    return out


def cast(lib: Library, **fields) -> Entry:
    entry = Entry(**fields)
    write(lib.entry_path(entry.slug), entry)
    return entry


# --- one entry, one file ---------------------------------------------------


def test_an_entry_survives_being_written_and_read(lib):
    entry = Entry(
        term="西稚",
        kind="person",
        target="Xi Zhi",
        aliases=("Xizhi", "小秋"),
        gender="female",
        role="classmate",
        first_seen=3,
        mentions=124,
        body="Roommate of the protagonist. Bouncy, talks to cats.",
        extra={"hair": "silver"},
    )
    path = lib.entry_path(entry.slug)
    write(path, entry)
    back, digest = read(path)
    assert back.target == "Xi Zhi" and back.gender == "female" and back.mentions == 124
    assert back.aliases == ("Xizhi", "小秋")
    assert back.first_seen == 3 and back.last_seen is None
    assert "talks to cats" in back.body
    assert back.extra == {"hair": "silver"}
    assert serialize(back) == serialize(entry)
    assert len(digest) == 64


def test_a_cjk_term_keeps_its_own_file_name(lib):
    assert slug_of("西稚") == "西稚"
    assert slug_of("国防生学院") == "国防生学院"
    assert slug_of("Li Wei") == "li-wei"
    assert lib.entry_path(slug_of("西稚")).name == "西稚.md"


def test_a_term_that_cannot_be_a_file_name_folds_and_digests():
    a, b = slug_of("../../etc/passwd"), slug_of("../..%2Fetc/passwd")
    assert a != b
    for slug in (a, b, slug_of("..."), slug_of("  ")):
        assert "/" not in slug and not slug.startswith(".") and slug.endswith(tuple("0123456789abcdef"))


def test_an_unparseable_file_is_reported_not_dropped(lib):
    """An invisible name is how a novel quietly loses consistency, so a corrupt entry surfaces."""
    (lib.cast_dir / "broken.md").write_text("---\ntarget: Nobody\n---\nbody\n", encoding="utf-8")
    cast(lib, term="明野", kind="person", target="Ming Ye", gender="male")
    found, broken = lib.read_all()
    assert [e.term for _p, e, _d in found] == ["明野"]
    assert broken and "broken.md" in broken[0]


# --- the locks and the races ------------------------------------------------


def test_there_is_no_unlock(lib):
    entry = cast(lib, term="容珏", kind="person", target="Rong Jue")
    path = lib.entry_path(entry.slug)
    with pytest.raises(EntryError, match="no unlock"):
        patch(path, unlock=True)
    assert read(path)[0].locked == ()


def test_a_decided_field_refuses_an_agent_write(lib):
    entry = cast(lib, term="例书", kind="person", target="Landlord Cat", role="pet", body="A fat orange cat.")
    path = lib.entry_path(entry.slug)
    patch(path, force=True, locked=["target", "gender"])
    with pytest.raises(EntryError, match="target"):
        patch(path, target="The Landlord Cat")
    with pytest.raises(EntryError, match="gender"):
        patch(path, gender="female")
    assert read(path)[0].target == "Landlord Cat"

    merged, _digest = patch(path, role="cat", slots={"who": "Sleeps on the freezer."})
    assert merged.role == "cat" and merged.slot("who") == "Sleeps on the freezer."
    assert merged.locked == ("target", "gender")


def test_a_write_that_races_a_human_is_refused(lib):
    entry = cast(lib, term="杜杰", kind="person", target="Du Jie", gender="male")
    path = lib.entry_path(entry.slug)
    _old, digest = read(path)
    write(path, patch(path, role="senior disciple")[0])
    with pytest.raises(EntryError, match="changed since it was read"):
        patch(path, expect=digest, gender="female")
    assert read(path)[0].role == "senior disciple"


# --- the index --------------------------------------------------------------


def seeded(db, novel, *entries: Entry) -> None:
    for e in entries:
        lib_index.sync(db, novel, e, digest="0" * 64, path=e.slug + ".md")


def test_the_index_says_who_is_in_a_chapter(db, novel):
    seeded(
        db,
        novel,
        Entry(term="西稚", kind="person", target="Xi Zhi", aliases=("Xizhi",), gender="female", mentions=40),
        Entry(term="明野", kind="person", target="Ming Ye", gender="male", mentions=80),
        Entry(term="never", kind="person", target="Nobody Here", gender="unknown"),
    )
    text = "明野 watched Xi Zhi wave. 西稚 waved, and 西稚 laughed."
    hits = lib_index.occurring(db, novel, text)
    assert [h["term"] for h in hits] == ["明野", "西稚"], "most-mentioned first"
    assert hits[0]["count"] == 1 and hits[1]["count"] == 2, "aliases and targets count once each"
    assert "never" not in [h["term"] for h in hits]


def test_a_latin_alias_is_matched_whole_not_as_a_substring(db, novel):
    """No word boundaries in CJK, but "Al" must not be sighted inside "Alice"."""
    lib_index.sync(db, novel, Entry(term="阿良", kind="person", target="Al", gender="male"), digest="0" * 64)
    assert lib_index.occurring(db, novel, "Alice looked up.") == []
    assert len(lib_index.occurring(db, novel, "Al looked up.")) == 1


def test_the_index_block_is_an_index_not_the_library(db, novel):
    seeded(
        db,
        novel,
        Entry(
            term="西稚",
            kind="person",
            target="Xi Zhi",
            gender="female",
            role="classmate",
            first_seen=3,
            mentions=40,
        ),
        Entry(term="明野", kind="person", target="Ming Ye", gender="male", mentions=80),
    )
    block = lib_index.index_block(lib_index.occurring(db, novel, "明野 and 西稚"), limit=1)
    assert "明野 → Ming Ye · he" in block
    assert "read cast/明野.md" in block
    assert "1 more name in this novel" in block, "the agent is told the cast is bigger than what it was shown"
    assert "Xi Zhi" not in block


def test_counters_stay_out_of_locked_files(lib, db, novel):
    entry = cast(lib, term="西稚", kind="person", target="Xi Zhi", gender="female")
    path = lib.entry_path(entry.slug)
    patch(path, force=True, locked=["gender"])
    lib_index.sync(db, novel, entry, digest="0" * 64, path=path)
    before = path.read_bytes()
    touched = lib_index.bump(db, novel, "西稚 and 西稚 and 明野", 12)
    assert touched == ["西稚"]
    assert path.read_bytes() == before, "a locked file is not opened for writing at all"
    row = lib_index.get(db, novel, "西稚")
    assert row["mentions"] == 2 and row["last_seen"] == 12


def test_rebuild_is_the_files_talking(lib, db, novel):
    """The index is a cache: delete every row, or move to a new machine, and the files rebuild it."""
    cast(lib, term="西稚", kind="person", target="Xi Zhi", gender="female")
    cast(lib, term="明野", kind="person", target="Ming Ye", gender="male")
    lib_index.rebuild(db, novel, lib)
    assert sorted(r["term"] for r in lib_index.rows(db, novel)) == ["明野", "西稚"]

    lib.entry_path("明野").unlink()
    out = lib_index.rebuild(db, novel, lib)
    assert out["stale_removed"] == ["明野"] and out["entries"] == 1
    assert [r["term"] for r in lib_index.rows(db, novel)] == ["西稚"]


# --- what an agent may write -------------------------------------------------


def test_the_library_refuses_to_be_anywhere_else(lib):
    assert lib.resolve("cast/西稚.md").name == "西稚.md"
    assert lib.resolve("style.md").name == "style.md"
    assert lib.resolve("open-questions.md").name == "open-questions.md"

    for bad in (
        "../../.ssh/authorized_keys",
        "/etc/passwd",
        "cast/../style.md",
        "cast/deep/nested.md",
        "synopsis/0002.md",
        "synopsis/notes.md",
        "secrets.env",
        "",
    ):
        with pytest.raises(LibraryPath):
            lib.resolve(bad)


def test_a_card_a_job_shows_under_its_own_directory_is_the_same_card(lib):
    """A job ships the cards it was shown under `library/cast/`, so a run that keeps "the same
    relative paths" names them `library/cast/x.md`. That one level is the job's, not the library's."""
    assert lib.resolve("library/cast/西稚.md") == lib.resolve("cast/西稚.md")
    assert lib.resolve("library/style.md") == lib.resolve("style.md")
    assert lib.resolve("library/open-questions.md") == lib.resolve("open-questions.md")

    lib.write_text("library/cast/西稚.md", "---\nterm: 西稚\n---\n\n## who\nA roommate.\n")
    assert lib.text_of("cast/西稚.md").startswith("---")
    assert not (lib.root / "library").exists(), "the doubled path became a directory of its own"

    for bad in (
        "library/library/cast/西稚.md",
        "library/cast/deep/nested.md",
        "library/secrets.env",
        "library",
        "library/cast/../../style.md",
    ):
        with pytest.raises(LibraryPath):
            lib.resolve(bad)


def test_a_symlink_out_of_the_library_is_refused(lib, tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text("---\nterm: X\n---\n", encoding="utf-8")
    (lib.cast_dir / "link.md").symlink_to(outside)
    with pytest.raises(LibraryPath):
        lib.resolve("cast/link.md")


def test_writing_through_the_library_is_atomic(lib):
    lib.write_text("cast/西稚.md", "---\nterm: 西稚\n---\n\n## who\nA roommate.\n")
    assert lib.text_of("cast/西稚.md").startswith("---")
    assert not list(lib.cast_dir.glob("*.tmp")), "a temp file left behind means a crash mid-write"


# --- the files are the only place a name lives --------------------------------


def two_names(cfg, novel) -> Library:
    """A novel with a cast: two entry files and the index rows that cache them."""
    lib = for_novel(cfg, int(novel), title="例书")
    lib.ensure()
    db = DB.open(cfg.db_path)
    for entry in (
        Entry(
            term="西稚",
            kind="person",
            target="Xi Zhi",
            aliases=("Xizhi",),
            gender="female",
            role="classmate",
            body="## who\nRoommate. The one who laughs first.",
        ),
        Entry(
            term="明野",
            kind="person",
            target="Ming Ye",
            gender="male",
            body="## who\nThe protagonist. Never, ever she.",
        ),
    ):
        digest = write(lib.entry_path(entry.slug), entry)
        lib_index.sync(db, int(novel), entry, digest=digest, path=str(lib.entry_path(entry.slug)))
    return lib


def test_rebuild_is_idempotent_and_a_decision_survives_it(cfg, novel):
    lib = two_names(cfg, novel)
    db = DB.open(cfg.db_path)
    first = rebuild_novel(db, lib)
    assert first["entries"] == 2 and first["broken"] == [] and first["stale_removed"] == []
    before = lib.entry_path("明野").read_text(encoding="utf-8")
    assert "The protagonist" in before

    again = rebuild_novel(db, lib)
    assert again["entries"] == 2 and again["stale_removed"] == []
    patch(
        lib.entry_path("西稚"),
        force=True,
        locked=["gender"],
        body="Roommate. Decided: she.\n",
    )
    third = rebuild_novel(db, lib)
    assert third["entries"] == 2
    assert lib.entry_path("明野").read_text(encoding="utf-8") == before, "a rebuild writes nothing"
    assert read(lib.entry_path("西稚"))[0].locked == ("gender",)
    assert "Decided: she" in lib.entry_path("西稚").read_text(encoding="utf-8")


def test_rebuild_reports_an_entry_it_cannot_read(cfg, novel):
    lib = two_names(cfg, novel)
    (lib.cast_dir / "西稚.md").write_text("target: [unclosed\n", encoding="utf-8")
    out = rebuild_novel(DB.open(cfg.db_path), lib)
    assert out["entries"] == 1
    assert len(out["broken"]) == 1 and "西稚.md" in out["broken"][0]


def test_a_row_with_no_file_behind_it_is_dropped_not_invented(cfg, novel):
    lib = two_names(cfg, novel)
    db = DB.open(cfg.db_path)
    lib.entry_path("明野").unlink()
    out = rebuild_novel(db, lib)
    assert out["entries"] == 1 and out["stale_removed"] == ["明野"]
    assert [r["term"] for r in lib_index.rows(db, lib.novel_id)] == ["西稚"]


def test_the_library_path_follows_the_database_not_the_title(cfg):
    lib = for_novel(cfg, 7, title="例书")
    lib.ensure()
    assert lib.root.name == "7-例书"
    again = for_novel(cfg, 7, title="The Landlord Cat", recorded=str(lib.root))
    assert again.root == lib.root


def test_the_library_lives_beside_the_store_unless_told_otherwise(cfg, tmp_path):
    assert root_for(cfg) == (tmp_path / "library")
    named = Config(store_root=cfg.store_root, library_root=str(tmp_path / "cast-room"))
    assert root_for(named) == tmp_path / "cast-room"


def test_a_decided_field_still_answers_to_the_human_who_decided_it(lib):
    entry = cast(lib, term="容珏", kind="person", target="Rong Jue", body="## who\nElder brother.")
    path = lib.entry_path(entry.slug)
    patch(path, force=True, locked=["gender"])
    merged, _digest = patch(path, force=True, gender="male", slots={"who": "Elder brother. Settled: he/him."})
    assert merged.locked == ("gender",) and merged.gender == "male"
    assert "he/him" in merged.slot("who")
    with pytest.raises(EntryError, match="gender"):
        patch(path, gender="female")


# --- the operator command ----------------------------------------------------


def test_the_cli_rebuilds_every_novel_and_says_what_it_read(monkeypatch, novel, cfg, capsys):
    lib = two_names(cfg, novel)
    monkeypatch.setenv("ARMARIUM_DB", cfg.db_path)
    monkeypatch.setenv("ARMARIUM_STORE", cfg.store_root)
    monkeypatch.setenv("ARMARIUM_LIBRARY", str(lib.root.parent))
    assert reconcile_main(["--all"]) == 0
    printed = capsys.readouterr().out
    assert f"{lib.novel_id}: 2 entries" in printed and "cache agrees with the files" in printed

    capsys.readouterr()
    assert reconcile_main(["--novel", str(novel)]) == 0
    assert "2 entries" in capsys.readouterr().out, "the second run says the same thing, changes nothing"


def test_the_cli_fails_loudly_on_an_unreadable_entry(monkeypatch, novel, cfg, capsys):
    lib = two_names(cfg, novel)
    (lib.cast_dir / "西稚.md").write_text("target: [unclosed\n", encoding="utf-8")
    monkeypatch.setenv("ARMARIUM_DB", cfg.db_path)
    monkeypatch.setenv("ARMARIUM_STORE", cfg.store_root)
    monkeypatch.setenv("ARMARIUM_LIBRARY", str(lib.root.parent))
    assert reconcile_main(["--all"]) == 1
    err = capsys.readouterr().err
    assert "unreadable" in err and "西稚.md" in err


def test_the_cli_refuses_without_the_paths_it_needs(monkeypatch, capsys):
    monkeypatch.delenv("ARMARIUM_DB", raising=False)
    monkeypatch.delenv("ARMARIUM_STORE", raising=False)
    assert reconcile_main(["--all"]) == 2
    assert "ARMARIUM_DB" in capsys.readouterr().err


def test_the_cli_says_so_when_there_is_nothing_to_do(monkeypatch, cfg, capsys):
    monkeypatch.setenv("ARMARIUM_DB", cfg.db_path)
    monkeypatch.setenv("ARMARIUM_STORE", cfg.store_root)
    DB.open(cfg.db_path)
    assert reconcile_main(["--all"]) == 1
    assert "no novels" in capsys.readouterr().err


# --- sections, budgets, and what a lock actually covers ----------------------


def test_sections_replace_and_do_not_append(lib):
    """A librarian that appends turns every entry into a log of agreement. It replaces a heading."""
    entry = cast(lib, term="西稚", kind="person", target="Xi Zhi", body="## who\nRoommate.")
    path = lib.entry_path(entry.slug)
    merged, _digest = patch(path, slots={"who": "Roommate of 明野, at National Defense Student College."})
    assert merged.slot("who").startswith("Roommate of 明野")
    assert merged.body.count("Roommate") == 1, "the old sentence is gone, not stacked under the new one"

    patch(path, force=True, slots={"note": "Called 妹妹 in ch 1 — an address, not a stated age."})
    fresh = read(path)[0]
    assert fresh.slot("note").startswith("Called 妹妹") and fresh.slot("who")
    assert fresh.body.count("## who") == 1, "sections keep their order and their single heading"


def test_a_note_the_preamble_and_an_unknown_heading_are_a_humans(lib):
    body = "Written by hand.\n\n## habits\nTall, quiet.\n\n## note\nShe/her from ch 4 evidence."
    entry = cast(lib, term="西稚", kind="person", target="Xi Zhi", body=body)
    path = lib.entry_path(entry.slug)
    for name in ("note", "habits", "preamble", "voice", "ties"):
        with pytest.raises(EntryError, match="not yours to write"):
            patch(path, slots={name: "agent was here"})
    with pytest.raises(EntryError, match="not yours to write"):
        patch(path, slots={"who": "fine", "note": "but not this"})
    assert "ch 4 evidence" in path.read_text(encoding="utf-8") and "agent was here" not in path.read_text()

    patch(path, force=True, slots={"note": "She/her: ch 4, not ch 1's premise."})
    assert "not ch 1" in read(path)[0].slot("note")


def test_an_agents_write_is_measured(lib):
    """A long write is a fact about the card, not a refusal: nothing in the translation path is capped."""
    entry = cast(lib, term="吴敏", kind="person", target="Wu Min", body="## who\nTall.")
    path = lib.entry_path(entry.slug)
    long = " ".join("word" for _ in range(ENTRY_WORDS + 1))
    merged, _ = patch(path, slots={"who": long})
    assert merged.slot("who") == long, "an agent's long write lands instead of being refused"
    assert merged.words > ENTRY_WORDS > SLOT_WORDS, "and the numbers the UI reports are the ones that say so"
    patch(path, force=True, slots={"note": " ".join("human" for _ in range(400))})
    assert read(path)[0].slot("note")


def test_only_a_human_changes_what_is_decided(lib):
    """An agent that can lift a lock has no lock."""
    entry = cast(lib, term="明野", kind="person", target="Ming Ye", gender="male")
    path = lib.entry_path(entry.slug)
    patch(path, force=True, locked=["gender"])
    with pytest.raises(EntryError, match="only a human"):
        patch(path, locked=[])
    with pytest.raises(EntryError, match="not a lockable field"):
        patch(path, force=True, locked=["genger"])
    assert read(path)[0].locked == ("gender",)


def test_a_sect_is_not_introduced_as_a_person_without_a_gender(db, novel):
    seeded(
        db,
        novel,
        Entry(
            term="青云宗",
            kind="org",
            target="Qingyun Sect",
            role="the protagonist's sect",
            first_seen=2,
            mentions=12,
        ),
        Entry(term="天材阁", kind="org", target="Heavenly Material Pavilion", literal="Heavenly Material", mentions=3),
        Entry(term="控鹤功", kind="technique", target="Crane-Control Art", mentions=5),
        Entry(term="玄天剑", kind="item", target="Xuantian Sword", mentions=9),
        Entry(term="明野", kind="person", target="Ming Ye", gender="male", mentions=80),
    )
    block = lib_index.index_block(lib_index.occurring(db, novel, "青云宗 and 天材阁 and 控鹤功 and 玄天剑 and 明野"))
    assert "gender" not in block.split("明野")[0], block
    assert "- 青云宗 → Qingyun Sect · organisation · the protagonist's sect" in block
    assert '- 天材阁 → Heavenly Material Pavilion (lit. "Heavenly Material") · organisation' in block
    assert "- 控鹤功 → Crane-Control Art · technique" in block
    assert "- 玄天剑 → Xuantian Sword · item — read" in block, "every non-person kind gets its label"
    assert "明野 → Ming Ye · he" in block

    rendered = lib_index.index_block(lib_index.rows(db, novel, order="mentions"))
    assert rendered.splitlines()[0].startswith("- 明野 → Ming Ye · he"), rendered
    assert {r["kind"] for r in lib_index.rows(db, novel)} == {"person", "org", "technique", "item"}


def test_the_other_form_of_a_name_is_recorded_and_indexed(db, novel, lib):
    entry = cast(lib, term="天材阁", kind="org", target="Heavenly Material Pavilion", literal="Heavenly Material", role="shop")
    path = lib.entry_path(entry.slug)
    assert 'literal: "Heavenly Material"' in path.read_text(encoding="utf-8")
    assert read(path)[0].literal == "Heavenly Material"
    lib_index.sync(db, novel, entry, digest="0" * 64, path=path)
    row = lib_index.get(db, novel, entry.slug)
    assert row["literal"] == "Heavenly Material" and row["kind"] == "org"

    hits = lib_index.annotations(db, novel, "He bought a pill at the Heavenly Material Pavilion.")
    assert len(hits) == 1 and hits[0]["term"] == "天材阁"
    assert hits[0]["literal"] == "Heavenly Material" and hits[0]["kind"] == "org"
    assert lib_index.annotations(db, novel, "nothing pinned here") == []


def test_two_surface_forms_of_one_name_cannot_become_two_entries(db, novel, lib):
    sect = cast(lib, term="青云宗", kind="org", target="Qingyun Sect", aliases=("青云门",))
    write(lib.entry_path(sect.slug), sect)
    lib_index.rebuild(db, novel, lib)
    assert lib_index.claims(db, novel, ["青云门", "Qingyun Sect", "青云派"]) == {
        "青云门": "青云宗",
        "Qingyun Sect": "青云宗",
    }
    assert lib_index.claims(db, novel, ["青云宗"], except_slug="青云宗") == {}
    assert lib_index.claims(db, novel, ["落霞谷"]) == {}


def test_the_public_name_survives_being_lazy():
    """`app.library.note_new_names` is resolved on purpose, not imported at module level."""
    import app.library as library

    assert "note_new_names" in library.__all__
    from app.library import note_new_names

    assert callable(note_new_names) and note_new_names.__module__.endswith("library.ledger")
    assert not hasattr(library, "no_such_name_here"), "__getattr__ must not invent attributes"
    with pytest.raises(AttributeError):
        library.no_such_name_here  # noqa: B018


def test_a_bare_alias_is_one_name_and_not_one_name_per_character():
    assert entries.from_text("---\nterm: 明野\nkind: person\naliases: 青云门\n---\n").aliases == ("青云门",)
    assert entries.from_text('---\nterm: 明野\nkind: person\naliases: 老明, "Old Zhou"\n---\n').aliases == (
        "老明",
        "Old Zhou",
    )
    assert entries.from_text("---\nterm: 明野\nkind: person\naliases: [老明, 老明]\n---\n").aliases == ("老明",)
    assert entries.name_list(None) == () and entries.name_list("") == ()
    assert entries.name_list(["青云门"]) == ("青云门",)


def test_a_kind_is_coerced_to_lower_case_not_rejected():
    """`Person` names a person: the kind is normalised, not a bad body."""
    assert Entry(term="明野", kind="Person").kind == "person"
    assert Entry(term="青云宗", kind=" ORG ").kind == "org"
    assert entries.from_text("---\nterm: 青云宗\nkind: Org\n---\n").kind == "org"
    with pytest.raises(EntryError):
        Entry(term="色厉内荏", kind="Term")


# --- one connection, many threads ---------------------------------------------


def test_a_library_write_waits_for_an_open_transaction_and_does_not_commit_it(db, novel):
    """The UI process shares one connection, and a sqlite transaction belongs to the
    connection, not the thread: a bare execute+commit here would commit whatever
    transaction is open — the retranslate act's wipe, half-applied — and the owner's own
    COMMIT would then fail. `sync` goes through `db.write`, so it waits for the hold
    instead, and the act commits whole."""
    started = threading.Event()
    release = threading.Event()
    errors: list[BaseException] = []

    def owner():
        try:
            with db.write_transaction():
                db.write("update novels set state = 'paused' where id = ?", (novel,))
                started.set()
                release.wait(10)
        except BaseException as e:
            errors.append(e)

    def writer():
        try:
            started.wait(10)
            lib_index.sync(db, novel, Entry(term="明野", kind="person", target="Ming Ye"))
        except BaseException as e:
            errors.append(e)

    threads = [threading.Thread(target=owner), threading.Thread(target=writer)]
    for t in threads:
        t.start()
    assert started.wait(10)
    time.sleep(0.25)
    # The writer is blocked on the connection lock while the act holds its transaction:
    # none of it is visible, and none of the act is committed behind its back.
    assert db.conn.execute("select count(*) from library_index where novel_id = ?", (novel,)).fetchone()[0] == 0
    release.set()
    for t in threads:
        t.join(10)
    assert not errors
    assert db.conn.execute("select state from novels where id = ?", (novel,)).fetchone()["state"] == "paused"
    assert db.conn.execute("select count(*) from library_index where novel_id = ?", (novel,)).fetchone()[0] == 1
