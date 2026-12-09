"""The library: entries as files, the index as a cache, and the rules that keep an agent honest.

There is no name table any more, which is what these tests are for: the files hold the decisions,
the index is a cache rebuilt from them, and nothing here needs a second place a name can live.
"""

from __future__ import annotations

import pytest

from app.db import DB
from app.env import Config
from app.library import entries, migrate
from app.library import index as lib_index
from app.library.entries import (
    AGENT_SLOTS,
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
    """The file is the knowledge, so the round trip has to be exact — including a key nothing in
    the code knows about, because a human's note is not the librarian's to delete."""
    entry = Entry(
        term="西稚",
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
    """`西稚.md` is a valid path, greppable, and the name a human would look for. Folding CJK to
    a digest would make the cast directory unreadable to the only person who can fix it."""
    assert slug_of("西稚") == "西稚"
    assert slug_of("国防生学院") == "国防生学院"
    assert slug_of("Li Wei") == "li-wei"
    assert lib.entry_path(slug_of("西稚")).name == "西稚.md"


def test_a_term_that_cannot_be_a_file_name_folds_and_digests():
    """A term with a slash or a leading dot cannot be a file. Folding the words and appending a
    digest of the term keeps the name stable across runs and collision-free."""
    a, b = slug_of("../../etc/passwd"), slug_of("../..%2Fetc/passwd")
    assert a != b
    for slug in (a, b, slug_of("..."), slug_of("  ")):
        assert "/" not in slug and not slug.startswith(".") and slug.endswith(tuple("0123456789abcdef"))


def test_an_unparseable_file_is_reported_not_dropped(lib):
    """An invisible name is how a novel quietly loses consistency, so a corrupt entry surfaces."""
    (lib.cast_dir / "broken.md").write_text("---\ntarget: Nobody\n---\nbody\n", encoding="utf-8")
    cast(lib, term="明野", target="Ming Ye", gender="male")
    found, broken = lib.read_all()
    assert [e.term for _p, e, _d in found] == ["明野"]
    assert broken and "broken.md" in broken[0]


# --- the locks and the races ------------------------------------------------


def test_there_is_no_unlock(lib):
    """A lock is a list of fields now, so "unlock" has no meaning: you pass the fields you want to
    keep decided, or an empty list. A caller that sends the old word gets told, not guessed for."""
    entry = cast(lib, term="容珏", target="Rong Jue")
    path = lib.entry_path(entry.slug)
    with pytest.raises(EntryError, match="no unlock"):
        patch(path, unlock=True)
    assert read(path)[0].locked == ()


def test_a_decided_field_refuses_an_agent_write(lib):
    """`locked: [gender, target]` is how an operator says "I decided these". The veto is absolute
    for those fields; the rest of the entry stays open, because freezing a whole file over one
    settled pronoun is friction with no point behind it."""
    entry = cast(lib, term="例书", target="Landlord Cat", role="pet", body="A fat orange cat.")
    path = lib.entry_path(entry.slug)
    patch(path, force=True, locked=["target", "gender"])
    with pytest.raises(EntryError, match="target"):
        patch(path, target="The Landlord Cat")
    with pytest.raises(EntryError, match="gender"):
        patch(path, gender="female")
    assert read(path)[0].target == "Landlord Cat"

    # and the rest of the entry is still writable, because nothing was decided about it
    merged, _digest = patch(path, role="cat", slots={"who": "Sleeps on the freezer."})
    assert merged.role == "cat" and merged.slot("who") == "Sleeps on the freezer."
    assert merged.locked == ("target", "gender")


def test_a_write_that_races_a_human_is_refused(lib):
    """The digest read earlier is what makes a stale write fail instead of silently winning. Two
    librarian passes and an editor open on the same entry is a normal Tuesday."""
    entry = cast(lib, term="杜杰", target="Du Jie", gender="male")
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
        Entry(term="西稚", target="Xi Zhi", aliases=("Xizhi",), gender="female", mentions=40),
        Entry(term="明野", target="Ming Ye", gender="male", mentions=80),
        Entry(term="never", target="Nobody Here", gender="unknown"),
    )
    text = "明野 watched Xi Zhi wave. 西稚 waved, and 西稚 laughed."
    hits = lib_index.occurring(db, novel, text)
    assert [h["term"] for h in hits] == ["明野", "西稚"], "most-mentioned first"
    assert hits[0]["count"] == 1 and hits[1]["count"] == 2, "aliases and targets count once each"
    assert "never" not in [h["term"] for h in hits]


def test_a_latin_alias_is_matched_whole_not_as_a_substring(db, novel):
    """No word boundaries in CJK, but "Al" must not be sighted inside "Alice"."""
    lib_index.sync(db, novel, Entry(term="阿良", target="Al", gender="male"), digest="0" * 64)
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
    """Bookkeeping must never have to write through a lock — which is why mentions live in the
    index and an entry's bytes are only ever changed by an edit someone meant."""
    entry = cast(lib, term="西稚", target="Xi Zhi", gender="female")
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
    """The index is a cache: delete every row, or move to a new machine, and the files rebuild it.
    A file that disappeared takes its row with it, so a deleted name stops being enforced."""
    cast(lib, term="西稚", target="Xi Zhi", gender="female")
    cast(lib, term="明野", target="Ming Ye", gender="male")
    lib_index.rebuild(db, novel, lib)
    assert sorted(r["term"] for r in lib_index.rows(db, novel)) == ["明野", "西稚"]

    lib.entry_path("明野").unlink()
    out = lib_index.rebuild(db, novel, lib)
    assert out["stale_removed"] == ["明野"] and out["entries"] == 1
    assert [r["term"] for r in lib_index.rows(db, novel)] == ["西稚"]


# --- what an agent may write -------------------------------------------------


def test_the_library_refuses_to_be_anywhere_else(lib):
    """An agent's prompt body is scraped text. `resolve()` is where "write this file" stops being
    a suggestion — the whitelist is the library's own files and nothing else."""
    assert lib.resolve("cast/西稚.md").name == "西稚.md"
    assert lib.resolve("synopsis/0002.md").name == "0002.md"
    assert lib.resolve("style.md").name == "style.md"
    assert lib.resolve("open-questions.md").name == "open-questions.md"

    for bad in (
        "../../.ssh/authorized_keys",
        "/etc/passwd",
        "cast/../style.md",
        "cast/deep/nested.md",
        "synopsis/notes.md",
        "secrets.env",
        "",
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
    lib.write_text("synopsis/0001.md", "Chapter 1 ends with the cat on the wall.\n")
    assert lib.text_of("synopsis/0001.md").startswith("Chapter 1")
    assert not list(lib.synopsis_dir.glob("*.tmp")), "a temp file left behind means a crash mid-write"


# --- the files are the only place a name lives --------------------------------


def two_names(cfg, novel) -> Library:
    """A novel with a cast: two entry files and the index rows that cache them.

    This helper used to fill a `glossary` table, and the tests around it watched names cross from
    the table into files. The table is deleted, so the fixture writes what a librarian or a human
    writes now, and what is under test is the card and its row in the cache.
    """
    lib = for_novel(cfg, int(novel), title="例书")
    lib.ensure()
    db = DB.open(cfg.db_path)
    for entry in (
        Entry(
            term="西稚",
            target="Xi Zhi",
            aliases=("Xizhi",),
            gender="female",
            role="classmate",
            body="## who\nRoommate. The one who laughs first.",
        ),
        Entry(
            term="明野",
            target="Ming Ye",
            gender="male",
            body="## who\nThe protagonist. Never, ever she.",
        ),
    ):
        digest = write(lib.entry_path(entry.slug), entry)
        lib_index.sync(db, int(novel), entry, digest=digest, path=str(lib.entry_path(entry.slug)))
    return lib


def test_rebuild_is_idempotent_and_a_decision_survives_it(cfg, novel):
    """The rebuild runs before every dispatch, so running it twice must write no bytes, and a
    decided field must not move because a stale cache row said something else."""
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
    """An invisible name is how a novel loses consistency, so an unreadable file is named and the
    run fails: the count of the good ones is not allowed to be the whole report."""
    lib = two_names(cfg, novel)
    (lib.cast_dir / "西稚.md").write_text("target: [unclosed\n", encoding="utf-8")
    out = rebuild_novel(DB.open(cfg.db_path), lib)
    assert out["entries"] == 1
    assert len(out["broken"]) == 1 and "西稚.md" in out["broken"][0]


def test_a_row_with_no_file_behind_it_is_dropped_not_invented(cfg, novel):
    """Files in, rows out — the one direction that is allowed. A deleted card means the name is
    gone, and the cache must stop telling chapters otherwise."""
    lib = two_names(cfg, novel)
    db = DB.open(cfg.db_path)
    lib.entry_path("明野").unlink()
    out = rebuild_novel(db, lib)
    assert out["entries"] == 1 and out["stale_removed"] == ["明野"]
    assert [r["term"] for r in lib_index.rows(db, lib.novel_id)] == ["西稚"]


def test_the_migrate_bridge_gives_a_legacy_row_a_card_and_then_refuses_to_drop_it(cfg, novel):
    """A database that predates the library still has a `glossary` table with names in it.

    `--import` gives each row a card; `--retire` refuses while a row has no card, because "the
    migration just worked" on the machine it was written on is how a name decided in October
    disappears in December.
    """
    lib = for_novel(cfg, int(novel), title="例书")
    lib.ensure()
    db = DB.open(cfg.db_path)
    db.conn.execute(
        "create table glossary (novel_id integer, term text, target text, aliases_json text,"
        " gender text, role text, notes text, locked integer, gender_evidence_chapter integer,"
        " source text)"
    )
    db.conn.execute(
        "insert into glossary values (1, '青云宗', 'Qingyun Sect', "
        "'[\"\u9752\u4e91\u95e8\"]', 'unknown', 'sect', 'On the mountain.', 1, 4, 'user')"
    )
    db.conn.commit()
    assert migrate.pending(db) == {int(novel): 1}

    refused = migrate.retire(db, cfg)
    assert not refused["ok"] and "--import" in refused["reason"], "a name with no card is not dropped"

    out = migrate.import_novel(db, lib)
    assert (out["created"], out["kept"]) == (1, 0)
    text = lib.entry_path("青云宗").read_text(encoding="utf-8")
    assert "On the mountain." in text and "locked: [target" in text, "a decided row stays decided"
    # the alias that names the same sect is owned by this card, so it can never be a second file
    assert lib_index.claims(DB.open(cfg.db_path), int(novel), ["青云门"]) == {"青云门": "青云宗"}

    assert migrate.retire(db, cfg)["ok"], "the table is empty of names now, so it may go"
    assert migrate.pending(DB.open(cfg.db_path)) == {}


def test_the_library_path_follows_the_database_not_the_title(cfg):
    """Renaming a novel must not orphan its library, so the recorded path wins over the name the
    directory would otherwise get."""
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
    """The lock stops agents, not the owner. The UI writes with `force` because its caller is
    behind the edge key and the admins group; without that, deciding a field would freeze out the
    one person allowed to change it — and the next thing they try would be an error message."""
    entry = cast(lib, term="容珏", target="Rong Jue", body="## who\nElder brother.")
    path = lib.entry_path(entry.slug)
    patch(path, force=True, locked=["gender"])
    merged, _digest = patch(path, force=True, gender="male", slots={"who": "Elder brother. Settled: he/him."})
    assert merged.locked == ("gender",) and merged.gender == "male"
    assert "he/him" in merged.slot("who")
    with pytest.raises(EntryError, match="gender"):
        patch(path, gender="female")


# --- the operator command ----------------------------------------------------


def test_the_cli_rebuilds_every_novel_and_says_what_it_read(monkeypatch, novel, cfg, capsys):
    """`python -m app.library.reconcile --all` is the operator's command, so its exit codes and its
    account of what it touched are behaviour, not decoration."""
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
    entry = cast(lib, term="西稚", target="Xi Zhi", body="## who\nRoommate.")
    path = lib.entry_path(entry.slug)
    merged, _digest = patch(path, slots={"who": "Roommate of 明野, at National Defense Student College."})
    assert merged.slot("who").startswith("Roommate of 明野")
    assert merged.body.count("Roommate") == 1, "the old sentence is gone, not stacked under the new one"

    patch(path, slots={"ties": "Called 妹妹 in ch 1 — an address, not a stated age."})
    fresh = read(path)[0]
    assert fresh.slot("ties").startswith("Called 妹妹") and fresh.slot("who")
    assert fresh.body.count("## who") == 1, "sections keep their order and their single heading"


def test_a_note_the_preamble_and_an_unknown_heading_are_a_humans(lib):
    """`## note`, the text before the first heading, and any heading nobody recognised: an agent
    may read them and not write them, so protecting prose needs no configuration."""
    body = "Written by hand.\n\n## habits\nTall, quiet.\n\n## note\nShe/her from ch 4 evidence."
    entry = cast(lib, term="西稚", target="Xi Zhi", body=body)
    path = lib.entry_path(entry.slug)
    for name in ("note", "habits", "preamble"):
        with pytest.raises(EntryError, match="not yours to write"):
            patch(path, slots={name: "agent was here"})
    with pytest.raises(EntryError, match="not yours to write"):
        patch(path, slots={"who": "fine", "note": "but not this"})
    assert "ch 4 evidence" in path.read_text(encoding="utf-8") and "agent was here" not in path.read_text()

    patch(path, force=True, slots={"note": "She/her: ch 4, not ch 1's premise."})
    assert "not ch 1" in read(path)[0].slot("note")


def test_an_agents_write_is_measured(lib):
    """An entry is a card. A librarian that wants 300 words about a classmate is telling us the
    brief is wrong, and the answer is an error it can see, not a file that doubles again."""
    entry = cast(lib, term="吴敏", target="Wu Min", body="## who\nTall.")
    path = lib.entry_path(entry.slug)
    with pytest.raises(EntryError, match=str(SLOT_WORDS)):
        patch(path, slots={"who": " ".join("word" for _ in range(SLOT_WORDS + 1))})
    assert "word" not in path.read_text(encoding="utf-8"), "a refused write writes nothing"
    with pytest.raises(EntryError, match="ceiling"):
        patch(path, slots={name: " ".join("x" for _ in range(SLOT_WORDS)) for name in AGENT_SLOTS})
    patch(path, force=True, slots={"note": " ".join("human" for _ in range(400))})  # theirs to write


def test_only_a_human_changes_what_is_decided(lib):
    """An agent that can lift a lock has no lock."""
    entry = cast(lib, term="明野", target="Ming Ye", gender="male")
    path = lib.entry_path(entry.slug)
    patch(path, force=True, locked=["gender"])
    with pytest.raises(EntryError, match="only a human"):
        patch(path, locked=[])
    with pytest.raises(EntryError, match="not a lockable field"):
        patch(path, force=True, locked=["genger"])
    assert read(path)[0].locked == ("gender",)


def test_a_sect_is_not_introduced_as_a_person_without_a_gender(db, novel):
    """ "gender unconfirmed" on 青云宗 is noise, and worse it tells the model the gender of a building
    is an open question. A name gets its kind; a person gets a pronoun; `term` says nothing at all."""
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
        Entry(term="天材阁", kind="org", target="Tiancai Pavilion", literal="Heavenly Material", mentions=3),
        Entry(term="控鹤功", kind="technique", target="Crane-Control Art", mentions=5),
        Entry(term="灵石", target="spirit stones", mentions=9),
        Entry(term="明野", kind="person", target="Ming Ye", gender="male", mentions=80),
    )
    block = lib_index.index_block(
        lib_index.occurring(db, novel, "青云宗 and 天材阁 and 控鹤功 and 灵石 and 明野")
    )
    assert "gender" not in block.split("明野")[0], block
    assert "- 青云宗 → Qingyun Sect · organisation · the protagonist's sect" in block
    assert '- 天材阁 → Tiancai Pavilion (lit. "Heavenly Material") · organisation' in block
    assert "- 控鹤功 → Crane-Control Art · technique" in block
    assert "- 灵石 → spirit stones — read" in block, "`term` is the neutral default and gets no label"
    assert "明野 → Ming Ye · he" in block

    # through the real row path too, not only hand-built dicts: `rows()` is what step 4 hands to
    # `index_block()` for a live chapter, and a sqlite3.Row has no `.get()`
    rendered = lib_index.index_block(lib_index.rows(db, novel, order="mentions"))
    assert rendered.splitlines()[0].startswith("- 明野 → Ming Ye · he"), rendered
    assert {r["kind"] for r in lib_index.rows(db, novel)} == {"person", "org", "technique", "term"}


def test_the_other_form_of_a_name_is_recorded_and_indexed(db, novel, lib):
    """天材阁 pinned as "Tiancai Pavilion" is a choice with a cost, and the literal is what keeps the
    cost visible: the reader gets it in the margin, the agent gets it in the index line."""
    entry = cast(
        lib, term="天材阁", kind="org", target="Tiancai Pavilion", literal="Heavenly Material", role="shop"
    )
    path = lib.entry_path(entry.slug)
    assert 'literal: "Heavenly Material"' in path.read_text(encoding="utf-8")
    assert read(path)[0].literal == "Heavenly Material"
    lib_index.sync(db, novel, entry, digest="0" * 64, path=path)
    row = lib_index.get(db, novel, entry.slug)
    assert row["literal"] == "Heavenly Material" and row["kind"] == "org"

    hits = lib_index.annotations(db, novel, "He bought a pill at the Tiancai Pavilion.")
    assert len(hits) == 1 and hits[0]["term"] == "天材阁"
    assert hits[0]["literal"] == "Heavenly Material" and hits[0]["kind"] == "org"
    assert lib_index.annotations(db, novel, "nothing pinned here") == []


def test_two_surface_forms_of_one_name_cannot_become_two_entries(db, novel, lib):
    """The Google-translate complaint, in library form: 青云宗 and 青云门 are one sect, and two files
    means two English names in the book. A claimed name is an alias, not a new entry."""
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
    """`app.library.note_new_names` is resolved on purpose, not imported at module level.

    The ledger writes through `app.db`, and the scraper guest's module list has no `app/db.py` — so an
    eager import in this package's `__init__` makes `import app.library` unreachable from inside the
    box, which is how the image build died at its own import check once already. A plain "tidy the
    imports back up" edit would undo that with nothing offline to notice except this assertion.
    """
    import app.library as library

    assert "note_new_names" in library.__all__
    from app.library import note_new_names

    assert callable(note_new_names) and note_new_names.__module__.endswith("library.ledger")
    assert not hasattr(library, "no_such_name_here"), "__getattr__ must not invent attributes"
    with pytest.raises(AttributeError):
        library.no_such_name_here  # noqa: B018


def test_a_bare_alias_is_one_name_and_not_one_name_per_character():
    """`aliases: 青云门` used to become the three aliases 青, 云 and 门.

    `Entry` normalised `aliases` with `tuple(...)`, which takes a string one character at a time, and
    the frontmatter parser handed a bare scalar through as a string — so a card written by hand, or by
    a librarian that did not know to write brackets, gave the index three one-character names, each of
    which matches half the book. A list field now reads `[a, b]`, `a, b` and one bare name alike,
    because this file format is meant to stay hand-editable.
    """
    assert entries.from_text("---\nterm: 明野\naliases: 青云门\n---\n").aliases == ("青云门",)
    assert entries.from_text('---\nterm: 明野\naliases: 老明, "Old Zhou"\n---\n').aliases == (
        "老明",
        "Old Zhou",
    )
    assert entries.from_text("---\nterm: 明野\naliases: [老明, 老明]\n---\n").aliases == ("老明",)
    assert entries.name_list(None) == () and entries.name_list("") == ()
    assert entries.name_list(["青云门"]) == ("青云门",)
