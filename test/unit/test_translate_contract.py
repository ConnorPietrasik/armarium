"""The translate contract: what a job directory contains, and what comes back.

Offline. `assemble()` runs against a real database and a real library directory; `read_back()` is
pure, so every refusal — a leaked marker, a paragraph that vanished, Chinese left in the English, a
locked name spelled a second way, a file nobody asked for — is proven here rather than discovered
on a live chapter at 3am by a model that charged for the privilege.
"""

from __future__ import annotations

import pathlib

import pytest

from app.db import DB
from app.library import Library, for_novel, sync
from app.library.entries import from_text
from app.repo import create_novel
from app.translate_contract import (
    CAST_DIR,
    PI_TOOLS,
    ROLE_OUTPUTS,
    Contract,
    Job,
    assemble,
    compare,
    model_error,
    parse_findings,
    read_back,
    split_directives,
    usage,
)

QINGYUN = """---
term: 青云宗
kind: org
target: Qingyun Sect
literal: "Blue Cloud Sect"
aliases: 青云门
---

## who
The protagonist's sect; its gate stands above the clouds.
"""

MINGYE = """---
term: 明野
kind: person
target: Ming Ye
gender: male
role: the protagonist
---

## who
Standing outside the gate, not going up.
"""

SOURCE = "第一章\n\n青云宗的山门在云上。\n\n明野站了很久，还是没有上去。"


def _novel(db: DB, tmp_path, title="测试书") -> tuple[int, Library]:
    novel_id = create_novel(db, "http://pilot.test/read/1/", title=title, adapter_id="shape_a")
    lib = for_novel(_Cfg(tmp_path / "library"), novel_id, title=title)
    lib.ensure()
    for text in (QINGYUN, MINGYE):
        entry = from_text(text)
        digest = lib.write_text(f"cast/{entry.slug}.md", text) and ""
        sync(db, novel_id, entry, digest=digest, path=f"cast/{entry.slug}.md")
    return novel_id, lib


class _Cfg:
    """Just enough config for `for_novel`, which only ever asks for a root."""

    def __init__(self, root) -> None:
        self.library_root = str(root)
        self.store_root = str(root.parent / "store")


def _db(tmp_path) -> DB:
    return DB.open(tmp_path / "db.sqlite3")


def test_a_job_is_the_files_the_agent_is_told_it_has(tmp_path):
    db = _db(tmp_path)
    novel_id, lib = _novel(db, tmp_path)
    job = assemble(
        db,
        role="translator",
        novel_id=novel_id,
        chapter_id=7,
        source=SOURCE,
        style_text="# Style\nDo not domesticate.\n",
        library=lib,
        prev=["# 1\n\nHe had been away a year.", "# 0\n\nBefore that."],
    )
    assert set(job.files) == {
        "brief.md",
        "chapter.md",
        "index.md",
        "style.md",
        "prev-1.md",
        "prev-2.md",
        "job.json",
        f"library/cast/{'青云宗'}.md",
        "library/cast/明野.md",
    }
    assert job.files["chapter.md"] == SOURCE
    assert "Qingyun Sect" in job.files["index.md"]
    # The index names the file the agent must open, and the job ships it at exactly that place.
    assert "read cast/青云宗.md" in job.files["index.md"]
    assert job.file_digests["library/cast/青云宗.md"]
    # A person gets a pronoun and a sect does not; that distinction is the whole reason `kind` exists.
    assert "· he ·" in job.files["index.md"]
    assert "gender unconfirmed" not in job.files["index.md"]
    assert "organisation" in job.files["index.md"]
    assert 'lit. "Blue Cloud Sect"' in job.files["index.md"]
    assert "Do not domesticate" in job.files["style.md"]
    assert job.targets == {"青云宗": "Qingyun Sect", "明野": "Ming Ye"}


def test_the_task_card_is_facts_and_the_role_brief_is_the_instructions(tmp_path):
    db = _db(tmp_path)
    novel_id, lib = _novel(db, tmp_path)
    job = assemble(
        db,
        role="translator",
        novel_id=novel_id,
        chapter_id=7,
        source=SOURCE,
        style_text="",
        library=lib,
        provider={"model": "some-model", "thinking": "auto"},
    )
    brief = job.files["brief.md"]
    # The role's rules are pi's system prompt; a task card that repeats them is a second source of
    # truth for the same instructions, and one of the two will drift.
    assert "Write: draft.md" in brief
    assert "translator task: chapter 7" in brief
    assert "honorifics" not in brief.lower()
    assert "some-model" in job.files["job.json"]


def test_the_library_that_travels_is_the_chapter_s_not_the_whole_cast(tmp_path):
    db = _db(tmp_path)
    novel_id, lib = _novel(db, tmp_path)
    # A third entry exists and is fine, but this chapter never names it.
    other = from_text("---\nterm: 天材阁\nkind: org\ntarget: Tiancai Pavilion\n---\n\n## who\nA shop.\n")
    lib.write_text(
        f"cast/{other.slug}.md",
        "---\nterm: 天材阁\nkind: org\ntarget: Tiancai Pavilion\n---\n\n## who\nA shop.\n",
    )
    sync(db, novel_id, other, digest="", path=f"cast/{other.slug}.md")
    job = assemble(
        db, role="translator", novel_id=novel_id, chapter_id=7, source=SOURCE, style_text="", library=lib
    )
    assert not any("天材阁" in k for k in job.files)
    assert any(k.endswith("cast/明野.md") for k in job.files)


def test_the_digest_says_which_library_this_job_was(tmp_path):
    db = _db(tmp_path)
    novel_id, lib = _novel(db, tmp_path)
    first = assemble(
        db, role="translator", novel_id=novel_id, chapter_id=7, source=SOURCE, style_text="", library=lib
    )
    second = assemble(
        db, role="translator", novel_id=novel_id, chapter_id=7, source=SOURCE, style_text="", library=lib
    )
    assert first.digest() == second.digest()
    lib.write_text("cast/明野.md", MINGYE.replace("not going up", "about to go up"))
    changed = assemble(
        db, role="translator", novel_id=novel_id, chapter_id=7, source=SOURCE, style_text="", library=lib
    )
    assert changed.digest() != first.digest()
    assert changed.library_digest != first.library_digest
    assert changed.file_digests["library/cast/明野.md"] != first.file_digests["library/cast/明野.md"], (
        "which version of the entry the agent read has to be written down, not inferred"
    )


def test_the_job_lays_out_on_disk_as_a_directory(tmp_path):
    db = _db(tmp_path)
    novel_id, lib = _novel(db, tmp_path)
    job = assemble(
        db, role="translator", novel_id=novel_id, chapter_id=7, source=SOURCE, style_text="", library=lib
    )
    root = job.write_to(tmp_path / "run")
    assert (root / "library" / "cast" / "明野.md").read_text(encoding="utf-8") == MINGYE
    assert (root / "index.md").exists()


def test_an_empty_chapter_is_not_a_job(tmp_path):
    db = _db(tmp_path)
    novel_id, lib = _novel(db, tmp_path)
    with pytest.raises(Contract):
        assemble(
            db, role="translator", novel_id=novel_id, chapter_id=7, source="   ", style_text="", library=lib
        )
    with pytest.raises(Contract):
        assemble(
            db, role="tourist", novel_id=novel_id, chapter_id=7, source=SOURCE, style_text="", library=lib
        )


def _draft(**edits) -> str:
    text = "Chapter One\n\nThe gate of Qingyun Sect stood above the clouds.\n\nMing Ye stood there a long time, and did not go up."
    for old, new in edits.items():
        text = text.replace(old, new)
    return text


def _job(tmp_path) -> Job:
    return Job(
        role="translator",
        novel_id=1,
        chapter_id=1,
        revision_id=1,
        names=("青云宗", "明野"),
        targets={"青云宗": "Qingyun Sect", "明野": "Ming Ye"},
    )


def test_a_faithful_draft_is_accepted(tmp_path):
    result = read_back(_job(tmp_path), {"draft.md": _draft()}, source=SOURCE)
    assert result.ok, result.problems
    assert "Qingyun Sect" in result.files["draft.md"]


def test_chinese_left_in_the_draft_is_refused(tmp_path):
    result = read_back(_job(tmp_path), {"draft.md": _draft(above="青云 above")}, source=SOURCE)
    assert [p["kind"] for p in result.problems] == ["untranslated"]
    assert "青云" in result.problems[0]["detail"]


def test_a_paragraph_that_vanished_is_refused(tmp_path):
    result = read_back(_job(tmp_path), {"draft.md": _draft().split("\n\n")[0]}, source=SOURCE)
    assert "paragraphs" in [p["kind"] for p in result.problems]


def test_a_leaked_fence_is_stripped_and_a_stray_marker_is_refused(tmp_path):
    """The fence the chat pipeline puts around a segment must never reach a reader, and a half a
    marker (an unpaired one) is a different failure from a whole fenced block: it means the model
    echoed the instruction, and there is no block to remove."""
    fenced = _draft().replace("clouds.", "clouds. <<<TRANSLATE-BEGIN>>>") + " <<<TRANSLATE-END>>> more"
    result = read_back(_job(tmp_path), {"draft.md": fenced}, source=SOURCE)
    assert "marker" not in [p["kind"] for p in result.problems], result.problems
    assert "<<<TRANSLATE" not in result.files["draft.md"]
    assert any("stripped a fenced block" in n for n in result.notes)
    stray = read_back(
        _job(tmp_path), {"draft.md": _draft(clouds="clouds <<<TRANSLATE-END>>>")}, source=SOURCE
    )
    assert "marker" in [p["kind"] for p in stray.problems]


def test_a_case_only_difference_is_not_a_second_spelling(tmp_path):
    """What the spelling check is for is a *different name*, not a different capital.

    A real chapter was refused over 金元宝: the translator had proposed "Gold Ingot" in an earlier chapter,
    the ledger filed it as a decided spelling, and the next chapter wrote "gold ingot" — because that is
    what a common noun does mid-sentence. Refusing 26 000 tokens of correct translation to teach the model
    a capital letter is not enforcement, it is an outage, and the checker's own purpose ("Qingyun Sect" vs
    "Blue Cloud Sect") is untouched by comparing casefolded.
    """
    result = read_back(
        _job(tmp_path), {"draft.md": _draft(**{"Qingyun Sect": "qingyun sect"})}, source=SOURCE
    )
    assert "spelling" not in [p["kind"] for p in result.problems], result.problems


def test_a_locked_name_spelled_a_second_way_is_a_finding_the_fixer_clears(tmp_path):
    """The failure the library exists to prevent, caught by a string comparison."""
    result = read_back(
        _job(tmp_path), {"draft.md": _draft(**{"Qingyun Sect": "Qing Yun Sect"})}, source=SOURCE
    )
    assert "spelling" in [p["kind"] for p in result.problems]
    assert "Qingyun Sect" in result.problems[0]["detail"]
    other = read_back(
        _job(tmp_path), {"draft.md": _draft(**{"Qingyun Sect": "Blue Cloud Sect"})}, source=SOURCE
    )
    assert "spelling" in [p["kind"] for p in other.problems]


def test_a_file_nobody_asked_for_is_ignored_not_stored(tmp_path):
    result = read_back(
        _job(tmp_path), {"draft.md": _draft(), "out/library/cast/x.md": "owned", "notes.md": "hi"}, source=""
    )
    assert set(result.files) == {"draft.md"}
    assert any("not something a translator is asked to write" in n for n in result.notes)


def test_a_missing_or_empty_output_is_a_refusal(tmp_path):
    assert "missing" in [p["kind"] for p in read_back(_job(tmp_path), {}, source="").problems]
    assert "empty" in [p["kind"] for p in read_back(_job(tmp_path), {"draft.md": "  \n"}, source="").problems]


def test_the_directives_carry_information_and_leave_the_prose(tmp_path):
    draft = _draft() + "\n\n> note: the index's Qingyun Sect reads wrong to me; used it anyway.\n"
    body, directives = split_directives(draft)
    assert directives == [
        {"kind": "note", "detail": "the index's Qingyun Sect reads wrong to me; used it anyway."}
    ]
    assert ">" not in body
    result = read_back(_job(tmp_path), {"draft.md": draft}, source=SOURCE)
    assert result.ok, result.problems
    assert result.directives and ">" not in result.files["draft.md"]


def test_findings_are_lines_and_not_a_json_document():
    findings = parse_findings(
        "\n".join(
            [
                "- [blocking] wrong_gender ¶3: he in ¶3, she in ¶9 — Ming Ye is male",
                "- [cosmetic] register ¶7: " + '"swordsman" for 修士 is too casual',
                "- [blocking] made_up_kind ¶1: something a model invented",
                "an unstructured remark, which is a remark and not a finding",
            ]
        )
    )
    assert [f["severity"] for f in findings] == ["blocking", "cosmetic", "blocking"]
    assert findings[0]["paragraph"] == 3 and findings[0]["kind"] == "wrong_gender"
    assert findings[1]["kind"] == "register"
    # An unknown kind is kept, flagged, and filed under a real one: a finding is not thrown away
    # because a model invented a category, and it is not allowed to invent a database value either.
    assert findings[2]["unknown_kind"] == "made_up_kind" and findings[2]["kind"] == "addition"


def test_compare_is_generous_about_length_and_honest_about_a_stub():
    source = "风很大。\n\n" * 200
    full = "The wind was loud.\n\n" * 200
    assert compare(source, full) == []
    assert "short" in [p["kind"] for p in compare(source, "The wind.\n\n")]


def test_a_draft_with_the_names_right_and_the_chapter_missing_is_still_refused(tmp_path):
    """The length check has to survive its own most convincing failure.

    A stub that copies the decided names out of the index gets the spelling checks for free — the names
    are in it, the paragraph count is right, there is no Chinese in it — and would be accepted as a
    translation of a chapter it answered with four words. On a 27-character fixture source the names
    alone are 40% of the weight and the two checks cannot both be reached, which is why this is a unit
    test with a chapter of realistic size rather than a line in the integration table.
    """
    source = "青云宗的山门在云上，风很大。明野站了很久，还是没有上去。\n\n" * 60
    stub = "Chapter One\n\nQingyun Sect\n\nMing Ye"
    job = Job(
        role="translator",
        novel_id=1,
        chapter_id=1,
        revision_id=1,
        files={},
        source=source,
        names=("青云宗", "明野"),
        targets={"青云宗": "Qingyun Sect", "明野": "Ming Ye"},
    )
    back = read_back(job, {"draft.md": stub})
    kinds = [p["kind"] for p in back.problems]
    assert "short" in kinds, back.problems
    assert "spelling" not in kinds, "the names are spelled right; the chapter is simply not there"


def test_a_reviewer_job_sees_the_draft_and_a_fixer_sees_the_findings(tmp_path):
    db = _db(tmp_path)
    novel_id, lib = _novel(db, tmp_path)
    reviewer = assemble(
        db,
        role="reviewer",
        novel_id=novel_id,
        chapter_id=7,
        source=SOURCE,
        style_text="",
        library=lib,
        draft=_draft(),
    )
    assert reviewer.files["draft.md"] == _draft()
    assert "findings.md" not in reviewer.files
    fixer = assemble(
        db,
        role="fixer",
        novel_id=novel_id,
        chapter_id=7,
        source=SOURCE,
        style_text="",
        library=lib,
        draft=_draft(),
        findings="- [blocking] wrong_gender ¶3: he, not she",
    )
    assert "wrong_gender" in fixer.files["findings.md"]
    assert fixer.files["draft.md"] == _draft()


def test_the_role_briefs_and_the_contract_agree_about_the_directories():
    """`agent-config/roles/*.md` is what pi is *told* the job directory looks like, and
    `roles.json` is what the runner passes as `--tools`. Both are prose to a model and dead text to
    a test — until a job ships `library/<term>.md` while the brief says `library/cast/`, and the
    agent's only choice is to disobey its instructions or fail its task."""
    import json
    import re

    config = pathlib.Path(__file__).resolve().parents[2] / "agent-config"
    roles = json.loads((config / "roles.json").read_text())
    assert set(roles["roles"]) == set(ROLE_OUTPUTS), "a role on one side and not the other"
    for name, role in roles["roles"].items():
        text = (config / role["brief"]).read_text()
        for out in role["writes"]:
            if out.endswith("/"):
                continue
            assert out in text, f"{name}'s brief never mentions {out}, which is all it may write"
        for tool in role["tools"]:
            assert tool in PI_TOOLS, f"{name} is granted {tool}, which pi 1.8.0 does not declare"
    # The translator's brief documents the layout the job actually produces.
    translator = (config / "roles" / "translator.md").read_text()
    for named in re.findall(r"^\s{4,}(\S+\.md)", translator, re.M):
        if named.endswith(".md") and "*" not in named:
            assert named.split("/")[-1] in {
                "chapter.md",
                "prev-1.md",
                "prev-2.md",
                "index.md",
                "style.md",
                "draft.md",
                "brief.md",
            }, f"the translator's brief documents a file no job contains: {named}"
    # `library/` alone would pass this and ship a directory the index never names.
    assert CAST_DIR.rstrip("/") in translator, "the brief must name the directory the job ships"


# --- what a run cost ---------------------------------------------------------
#
# Shaped from pi's own docs/json.md and docs/message-types.md, because the first live agent chapter
# reported `0 in / 0 out` for 165 seconds of a thinking model. The runner had been reading
# `messageUsage` off `turn_end`: pi has never emitted that key, and the offline mock had invented
# it, so 533 tests watched the arithmetic come out zero and called that green.


def _assistant(text: str, use: dict, *, stop: str = "stop") -> list[dict]:
    message = {
        "role": "assistant",
        "content": [{"type": "text", "text": text}],
        "stopReason": stop,
        "usage": use,
        "timestamp": 1_700_000_000_000,
    }
    # `turn_end` carries the same message: counting it as well would bill every turn twice.
    return [
        {"type": "turn_start"},
        {"type": "message_start", "message": {**message, "content": [], "stopReason": "pending"}},
        {"type": "message_update", "usage": use, "assistantMessageEvent": {"type": "text_start"}},
        {"type": "message_end", "message": message},
        {"type": "turn_end", "message": message, "toolResults": []},
    ]


def _use(inp: int, out: int, *, reason: int = 0, cache: int = 0) -> dict:
    return {
        "input": inp,
        "output": out,
        "cacheRead": cache,
        "cacheWrite": 0,
        "reasoning": reason,
        "totalTokens": inp + out + reason,
        "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0},
    }


def test_model_error_reads_the_sentence_a_refused_call_leaves_behind():
    """pi exits 0 on a 400 from the router, so the stream is the only place the reason exists.

    The shape is transcribed from a live run (image 0.2.9, 2026-12-09): the refusal rides on the assistant
    message as `errorMessage`, next to the `model` and `thinkingLevel` that explain it, and nothing above
    it fails. A reader that only looked at `stopReason` would report "the model wrote nothing".
    """
    refusal = {
        "role": "assistant",
        "content": [],
        "model": "thorough",
        "stopReason": "error",
        "errorMessage": "400: reasoning_effort: 'medium' is not a level this model's chat template takes",
        "thinkingLevel": "medium",
        "usage": _use(0, 0),
    }
    stream = [{"type": "message_end", "message": refusal}, {"type": "agent_end", "messages": [refusal]}]
    sentence = model_error(stream)
    assert "chat template" in sentence, sentence
    assert "model thorough" in sentence and "thinking level medium" in sentence, sentence
    assert "2 calls refused" in sentence, "a retried refusal is not one refusal"


def test_model_error_is_silent_when_the_run_only_wrote_nothing():
    """A model that was asked and answered with nothing is a different failure, and must say so itself."""
    assert model_error(_assistant("", _use(10, 0))) == ""
    assert model_error([]) == ""
    assert model_error([{"type": "agent_end"}, "junk", None]) == ""


def test_usage_adds_every_call_in_the_run_not_just_the_last_one():
    stream = (
        [{"type": "session", "version": 3, "id": "s", "timestamp": 1, "cwd": "/tmp"}, {"type": "agent_start"}]
        + _assistant("reading", _use(40_000, 300, reason=120, cache=1_024))
        + [
            {"type": "tool_execution_start", "toolCallId": "c1", "toolName": "read", "args": {}},
            {"type": "tool_execution_end", "toolCallId": "c1", "toolName": "read", "isError": False},
        ]
        + _assistant("written", _use(41_000, 4_000, reason=900, cache=1_024))
        + [{"type": "agent_end", "messages": [], "willRetry": False}, {"type": "agent_settled"}]
    )
    out = usage(stream)
    # A tool-using run is several model calls and each re-sends the context: the last message's usage
    # is the last call's cost, and a run counted that way reports a tenth of what the chapter cost.
    assert out["tokens_in"] == 40_000 + 1_024 + 41_000 + 1_024, out
    assert out["tokens_out"] == 4_300, out
    assert out["reasoning_tokens"] == 1_020, out
    assert out["tools"] == ["read"], out
    assert out["errors"] == 0, out


def test_a_cached_read_is_counted_as_spent_and_kept_visible_separately():
    out = usage(_assistant("x", _use(1_000, 10, cache=9_000)))
    assert out["tokens_in"] == 10_000, "a cache read is billed; leaving it out under-reports the invoice"
    assert out["cache_tokens"] == 9_000, "and the split stays readable, or the number cannot be questioned"


def test_a_failed_call_and_a_retry_are_counted_as_attempts():
    stream = _assistant("nope", _use(500, 0), stop="error") + [
        {"type": "auto_retry_start", "attempt": 1, "maxAttempts": 3, "delayMs": 2000, "errorMessage": "503"}
    ]
    assert usage(stream)["errors"] == 2, "pi's own account of a call that failed and was re-asked"


def test_a_stream_cut_mid_call_reports_the_usage_it_got_to():
    """Killed while it was thinking is not the same as free."""
    stream = [
        {"type": "agent_start"},
        {"type": "message_update", "usage": _use(30_000, 0, reason=40_000)},
    ]
    out = usage(stream)
    assert out["tokens_in"] == 30_000 and out["reasoning_tokens"] == 40_000, out


def test_no_invented_key_is_read():
    """The exact bytes of the old bug read as zero, so the shape cannot come back through a mock.

    `turn_end.messageUsage` is what `test/mocks/pi.py` used to emit and what the runner used to
    read. If anyone reintroduces it, this fails and the mock has to be made honest as well.
    """
    assert usage([{"type": "turn_end", "messageUsage": {"input": 90_210, "output": 1_234}}]) == {
        "tokens_in": 0,
        "tokens_out": 0,
        "reasoning_tokens": 0,
        "cache_tokens": 0,
        "errors": 0,
        "tools": [],
    }


def test_a_title_line_keeps_its_place_and_loses_its_markup(tmp_path):
    """The pilot site's extracted text starts with its own title, so the draft's title is a paragraph.

    A `#` in front of it is the model writing markdown into what the reader gets as plain text, so
    the markup comes off and the line stays — the count is 1:1 with a source that has a title line,
    and the log says the model needed this at all.
    """
    titled = _draft().replace("Chapter One", "# Chapter One", 1)
    result = read_back(_job(tmp_path), {"draft.md": titled}, source=SOURCE)
    assert result.ok, result.problems
    first = result.files["draft.md"].split("\n\n")[0]
    assert first == "Chapter One", first
    assert any("title" in n for n in result.notes), result.notes


def test_a_title_written_over_a_source_that_has_none_is_removed(tmp_path):
    """A heading over prose with no title paragraph is not a paragraph; refusing it is not a fix.

    This is what the first real chapter did — correct translation, `# Chapter 1` on top, refused for
    "source has 2 paragraphs, the draft has 3". The heading is the one difference with an
    unambiguous repair, so it is taken off and said out loud; a paragraph that is genuinely missing
    still refuses, one paragraph below.
    """
    source = (
        "青云宗的山门在云上，风很大。\n\n"
        "明野站了很久，还是没有上去。他袖中那枚青玉佩忽然发烫起来，烫得他几乎要叫出声来。"
    )
    draft = (
        "# Chapter One\n\n"
        "The gate of Qingyun Sect stood above the clouds, and the wind was strong.\n\n"
        "Ming Ye stood there a long time, and still did not go up. The jade pendant in his sleeve "
        "suddenly grew hot, so hot that he nearly cried out."
    )
    result = read_back(_job(tmp_path), {"draft.md": draft}, source=source)
    assert result.ok, result.problems
    assert not result.files["draft.md"].lstrip().startswith("#"), result.files["draft.md"]
    assert any("removed a title" in n for n in result.notes), result.notes
    # Settling a heading does not weaken the count. A draft that is a heading and nothing else is not
    # a translation with a title on it, and it is refused for the paragraph count rather than being
    # rescued into "Chapter One".
    heading_only = read_back(_job(tmp_path), {"draft.md": "# Chapter One"}, source=source)
    assert not heading_only.ok and any(p["kind"] == "paragraphs" for p in heading_only.problems), (
        heading_only.problems
    )
