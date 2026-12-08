"""The library: entries as files, the index as a cache, and the rules that keep an agent honest."""

from __future__ import annotations

from pathlib import Path

import pytest

from app import repo
from app.env import Config
from app.library import entries
from app.library import index as lib_index
from app.library.entries import (
    AGENT_SLOTS,
    SLOT_WORDS,
    Entry,
    EntryError,
    has_human_prose,
    merge_fields,
    patch,
    read,
    serialize,
    slug_of,
    write,
)
from app.library.export import export_main, export_novel, import_novel
from app.library.layout import Library, LibraryPath, for_novel, root_for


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


def test_merging_knowledge_adds_and_never_erases():
    """What the librarian is allowed to do: accumulate. Aliases union, an empty proposal cannot
    blank a known field, prose appends, counters add."""
    old = Entry(
        term="吴敏",
        target="Wu Min",
        aliases=("Min",),
        gender="female",
        role="classmate",
        body="Tall.",
        mentions=9,
    )
    new = Entry(
        term="吴敏",
        target="",
        aliases=("Fat Girl",),
        gender="unknown",
        role="",
        body="Likes instant noodles.",
        mentions=4,
        first_seen=7,
    )
    merged = merge_fields(old, new)
    assert merged.target == "Wu Min" and merged.gender == "female" and merged.role == "classmate"
    assert merged.aliases == ("Min", "Fat Girl")
    assert merged.body == "## who\nTall.\n\nLikes instant noodles.", "prose with no section goes to who"
    assert merge_fields(merged, new).body == merged.body, "and saying it again does not say it twice"
    assert merged.mentions == 13 and merged.first_seen == 7
    assert merged.slug == old.slug


def test_a_gender_known_later_replaces_unknown():
    merged = merge_fields(Entry(term="甲", gender="unknown"), Entry(term="甲", gender="male"))
    assert merged.gender == "male"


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


# --- moving the table into files --------------------------------------------


def two_names(db, novel):
    repo.upsert_glossary(
        db, novel, "西稚", target="Xi Zhi", aliases=["Xizhi"], gender="female", role="classmate"
    )
    repo.upsert_glossary(
        db, novel, "明野", target="Ming Ye", gender="male", notes="The protagonist. Never, ever she."
    )
    return db


def test_export_is_idempotent_and_cannot_launder_a_decision(cfg, lib, db):
    """Export runs after every chapter without ceremony, so running it twice must be a no-op, and a
    decision must not be beatable by writing the new value into the table and running the export."""
    two_names(db, lib.novel_id)
    first = export_novel(db, lib)
    assert (first["created"], first["updated"], first["unchanged"]) == (2, 0, 0)
    assert "The protagonist" in lib.entry_path("明野").read_text(encoding="utf-8")

    second = export_novel(db, lib)
    assert (second["created"], second["updated"], second["unchanged"]) == (0, 0, 2)

    path = lib.entry_path("西稚")
    patch(path, force=True, locked=["gender"], body="Roommate. Decided: she.\n")
    third = export_novel(db, lib)
    assert third["created"] == 0 and third["updated"] == 0 and third["unchanged"] == 2
    assert "Decided: she" in path.read_text(encoding="utf-8")


def test_export_records_the_gender_evidence_a_human_needs(cfg, lib, db):
    repo.upsert_glossary(db, lib.novel_id, "西稚", target="Xi Zhi", gender="female")
    db.conn.execute("update glossary set gender_evidence_chapter = 7 where term = '西稚'")
    db.conn.commit()
    export_novel(db, lib)
    body = lib.entry_path("西稚").read_text(encoding="utf-8")
    assert "Gender evidence: chapter 7" in body


def test_the_files_round_trip_back_into_the_table(cfg, lib, db):
    two_names(db, lib.novel_id)
    export_novel(db, lib)
    db.conn.execute("delete from glossary where novel_id = ?", (lib.novel_id,))
    db.conn.commit()
    out = import_novel(db, lib)
    assert out["imported"] == 2
    rows = {r["term"]: dict(r) for r in repo.glossary_rows(db, lib.novel_id)}
    assert rows["西稚"]["target"] == "Xi Zhi" and rows["西稚"]["gender"] == "female"
    assert "protagonist" in rows["明野"]["notes"].lower()
    assert "Xizhi" in rows["西稚"]["aliases_json"]


def test_a_locked_entry_comes_back_as_the_operators_own(cfg, lib, db):
    """Importing a locked file writes it as `source: user, locked: 1`, which is the existing
    pipeline's way of saying the machine may not overwrite this."""
    two_names(db, lib.novel_id)
    export_novel(db, lib)
    patch(lib.entry_path("明野"), force=True, locked=["gender"])
    db.conn.execute("delete from glossary where novel_id = ?", (lib.novel_id,))
    db.conn.commit()
    import_novel(db, lib)
    row = repo.glossary_rows(db, lib.novel_id)
    mine = [dict(r) for r in row if r["term"] == "明野"][0]
    assert mine["locked"] == 1 and mine["source"] == "user"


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


def test_the_cli_exports_every_novel_and_says_what_it_wrote(monkeypatch, db, novel, cfg, capsys):
    """`python -m app.library.export --all` is the operator's command, so its exit codes and its
    account of what it touched are behaviour, not decoration."""
    two_names(db, novel)
    monkeypatch.setenv("ARMARIUM_DB", cfg.db_path)
    monkeypatch.setenv("ARMARIUM_STORE", cfg.store_root)
    monkeypatch.setenv("ARMARIUM_LIBRARY", str(Path(cfg.store_root).parent / "library"))
    assert export_main(["--all"]) == 0
    printed = capsys.readouterr().out
    assert "2 created" in printed and "0 kept as decided" in printed
    assert (Path(cfg.store_root).parent / "library" / "1-例书" / "cast" / "西稚.md").exists()

    capsys.readouterr()
    assert export_main(["--novel", "1"]) == 0
    assert "2 unchanged" in capsys.readouterr().out, "the second run changes nothing"


def test_the_cli_refuses_without_the_paths_it_needs(monkeypatch, cfg, capsys):
    monkeypatch.delenv("ARMARIUM_DB", raising=False)
    monkeypatch.delenv("ARMARIUM_STORE", raising=False)
    assert export_main(["--all"]) == 2
    assert "ARMARIUM_DB" in capsys.readouterr().err


def test_the_cli_says_so_when_there_is_nothing_to_do(monkeypatch, db, cfg, capsys):
    monkeypatch.setenv("ARMARIUM_DB", cfg.db_path)
    monkeypatch.setenv("ARMARIUM_STORE", cfg.store_root)
    assert export_main(["--all"]) == 1
    assert "no novels" in capsys.readouterr().err


def test_the_cli_imports_files_back(monkeypatch, db, novel, cfg, capsys):
    two_names(db, novel)
    monkeypatch.setenv("ARMARIUM_DB", cfg.db_path)
    monkeypatch.setenv("ARMARIUM_STORE", cfg.store_root)
    monkeypatch.setenv("ARMARIUM_LIBRARY", str(Path(cfg.store_root).parent / "library"))
    export_main(["--all"])
    capsys.readouterr()
    assert export_main(["--all", "--import"]) == 0
    assert "2 row(s)" in capsys.readouterr().out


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


def test_keep_locked_reports_rather_than_silently_choosing(cfg, lib, db):
    """A table and a file that disagree about a decided field is something the operator should see.
    The file wins, and says so — which is the whole reason a lock cannot be laundered by writing the
    new spelling into the table and running the export."""
    two_names(db, lib.novel_id)
    export_novel(db, lib)
    patch(lib.entry_path("明野"), force=True, locked=["target"], target="Ming Ye")
    repo.upsert_glossary(db, lib.novel_id, "明野", target="Min-Yeh", gender="male", role="The protagonist.")
    out = export_novel(db, lib)
    assert read(lib.entry_path("明野"))[0].target == "Ming Ye", "the decision held"
    assert out["decided"] == ["明野"] and len(out["conflicts"]) == 1
    assert "target is decided as 'Ming Ye'" in out["conflicts"][0]

    # and a merge never rewrites a field the file already has, decided or not: the file is the
    # truth now, and export only adds to it
    repo.upsert_glossary(db, lib.novel_id, "明野", target="Ming Ye", gender="male", role="cat")
    assert read(lib.entry_path("明野"))[0].role == "The protagonist."


def test_merging_prose_does_not_drop_a_humans_other_sections():
    """The preamble may be converted into `## who` — it is prose about the person, and no librarian
    can write a preamble — but a section a human added beside it is not collateral."""
    old = Entry(term="吴敏", target="Wu Min", body="Written by hand.\n\n## habits\nTall, quiet.")
    merged = merge_fields(old, Entry(term="吴敏", body="Likes instant noodles."))
    assert "Tall, quiet." in merged.slot("habits")
    assert "Written by hand." in merged.slot("who") and "instant noodles" in merged.slot("who")
    assert merged.body.count("## habits") == 1
    assert merge_fields(merged, Entry(term="吴敏", body="Likes instant noodles.")).body == merged.body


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


def test_a_merge_reaches_the_file_when_nobody_decided_the_field(cfg, lib, db):
    """A lock protects one field; it is not an excuse to discard the whole merge.

    `keep_locked` used to hand back the old entry whenever nothing was locked, so an unlocked entry
    never gained an alias, a role or a gender learned in a later chapter and `export_novel` called
    that `unchanged`. The cast of a running book is supposed to get *more* accurate as chapters go
    on, and this was the quiet way it never did.
    """
    two_names(db, lib.novel_id)
    export_novel(db, lib)
    repo.upsert_glossary(
        db,
        lib.novel_id,
        "西稚",
        target="Xi Zhi",
        aliases=["Xizhi", "Little Zhi"],
        gender="female",
        role="a roommate",
    )

    out = export_novel(db, lib)
    assert out["updated"] == 1, out
    text = lib.entry_path("西稚").read_text(encoding="utf-8")
    assert "Little Zhi" in text and "a roommate" in text, text


def test_human_prose_is_anything_an_agent_does_not_own(lib):
    """The preamble, `## note` and a heading nobody recognises are a person's; `who` is not."""
    assert not has_human_prose(Entry(term="明野", body="## who\nOutside the gate.\n"))
    assert has_human_prose(Entry(term="明野", body="Decided in chapter one, by hand.\n"))
    assert has_human_prose(Entry(term="明野", body="## note\nNever she.\n"))
    assert has_human_prose(Entry(term="明野", body="## habits\nSmiles before he lies.\n")), (
        "a heading no agent owns is a human's, with no configuration to remember it"
    )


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
