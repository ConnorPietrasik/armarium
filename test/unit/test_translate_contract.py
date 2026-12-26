"""The translate contract: what a job directory contains, and what comes back."""

from __future__ import annotations

import json
import pathlib
import re

import pytest

from app.db import DB
from app.library import Library, for_novel, sync
from app.library.entries import from_text
from app.repo import create_novel
from app.translate_contract import (
    CAST_DIR,
    DEFAULT_TIMEOUT_S,
    PI_TOOLS,
    PREVIOUS_ROLES,
    ROLE_OUTPUTS,
    Contract,
    Job,
    assemble,
    compare,
    dispatch_payload,
    kept_spans,
    model_error,
    new_names,
    parse_findings,
    read_back,
    redispatches,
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
    assert "read cast/青云宗.md" in job.files["index.md"]
    assert job.file_digests["library/cast/青云宗.md"]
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
        provider={"model": "some-model"},
    )
    brief = job.files["brief.md"]
    assert "Write: draft.md" in brief
    assert "translator task: chapter 7" in brief
    assert "honorifics" not in brief.lower()
    assert "some-model" in job.files["job.json"]


def test_the_library_that_travels_is_the_chapter_s_not_the_whole_cast(tmp_path):
    db = _db(tmp_path)
    novel_id, lib = _novel(db, tmp_path)
    other = from_text("---\nterm: 天材阁\nkind: org\ntarget: Heavenly Material Pavilion\n---\n\n## who\nA shop.\n")
    lib.write_text(
        f"cast/{other.slug}.md",
        "---\nterm: 天材阁\nkind: org\ntarget: Heavenly Material Pavilion\n---\n\n## who\nA shop.\n",
    )
    sync(db, novel_id, other, digest="", path=f"cast/{other.slug}.md")
    job = assemble(db, role="translator", novel_id=novel_id, chapter_id=7, source=SOURCE, style_text="", library=lib)
    assert not any("天材阁" in k for k in job.files)
    assert any(k.endswith("cast/明野.md") for k in job.files)


def test_the_digest_says_which_library_this_job_was(tmp_path):
    db = _db(tmp_path)
    novel_id, lib = _novel(db, tmp_path)
    first = assemble(db, role="translator", novel_id=novel_id, chapter_id=7, source=SOURCE, style_text="", library=lib)
    second = assemble(db, role="translator", novel_id=novel_id, chapter_id=7, source=SOURCE, style_text="", library=lib)
    assert first.digest() == second.digest()
    lib.write_text("cast/明野.md", MINGYE.replace("not going up", "about to go up"))
    changed = assemble(db, role="translator", novel_id=novel_id, chapter_id=7, source=SOURCE, style_text="", library=lib)
    assert changed.digest() != first.digest()
    assert changed.library_digest != first.library_digest
    assert changed.file_digests["library/cast/明野.md"] != first.file_digests["library/cast/明野.md"], (
        "which version of the entry the agent read has to be written down, not inferred"
    )


def test_an_empty_chapter_is_not_a_job(tmp_path):
    db = _db(tmp_path)
    novel_id, lib = _novel(db, tmp_path)
    with pytest.raises(Contract):
        assemble(db, role="translator", novel_id=novel_id, chapter_id=7, source="   ", style_text="", library=lib)
    with pytest.raises(Contract):
        assemble(db, role="tourist", novel_id=novel_id, chapter_id=7, source=SOURCE, style_text="", library=lib)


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


def test_a_character_the_draft_marks_as_meant_to_stay_is_left_alone(tmp_path):
    """A shape, a talisman, a sign in the story: the character is the content, not a missed translation."""
    draft = _draft(above="above the clouds, in the shape of a «口 → mouth» seal")
    result = read_back(_job(tmp_path), {"draft.md": draft}, source=SOURCE)
    assert result.ok, result.problems
    assert "«口 → mouth»" in result.files["draft.md"], "the mark stays in the bytes, so the next check still sees it"
    assert kept_spans(draft) == [("口", "mouth")]
    assert any("meant to stay Chinese" in n for n in result.notes)


def test_a_name_is_never_allowed_inside_a_kept_span(tmp_path):
    result = read_back(_job(tmp_path), {"draft.md": _draft(above="«青云宗 → Qingyun Sect» stood above the clouds.")}, source=SOURCE)
    assert [p["kind"] for p in result.problems] == ["untranslated"], result.problems
    assert "Qingyun Sect" in result.problems[0]["detail"], "the finding names the spelling the library decided"


def test_guillemets_without_a_gloss_are_punctuation_not_a_span(tmp_path):
    """The gloss is what makes it a decision rather than a quotation of Chinese nobody translated."""
    result = read_back(_job(tmp_path), {"draft.md": _draft(above="«青云宗» stood above the clouds.")}, source=SOURCE)
    assert "untranslated" in [p["kind"] for p in result.problems], result.problems
    assert not any("meant to stay Chinese" in n for n in result.notes)
    assert kept_spans(_draft(above="«青云宗»")) == []


def test_a_span_too_long_to_be_a_glyph_is_not_a_span(tmp_path):
    """The bound is what stops a whole untranslated paragraph being wrapped and waved through."""
    long_span = "«" + "青云宗的山门在云上。" * 6 + " → the sect's gate above the clouds" + "»"
    result = read_back(_job(tmp_path), {"draft.md": _draft(above="above the clouds " + long_span)}, source=SOURCE)
    assert "untranslated" in [p["kind"] for p in result.problems]
    assert not any("meant to stay Chinese" in n for n in result.notes)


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
    fenced = _draft().replace("clouds.", "clouds. <<<TRANSLATE-BEGIN>>>") + " <<<TRANSLATE-END>>> more"
    result = read_back(_job(tmp_path), {"draft.md": fenced}, source=SOURCE)
    assert "marker" not in [p["kind"] for p in result.problems], result.problems
    assert "<<<TRANSLATE" not in result.files["draft.md"]
    assert any("stripped a fenced block" in n for n in result.notes)
    stray = read_back(_job(tmp_path), {"draft.md": _draft(clouds="clouds <<<TRANSLATE-END>>>")}, source=SOURCE)
    assert "marker" in [p["kind"] for p in stray.problems]


def _ji(tmp_path) -> tuple[int, object]:
    """A novel whose library knows one man, written two ways in the source."""
    db = _db(tmp_path)
    novel_id = create_novel(db, "http://pilot.test/read/9/", title="测试书", adapter_id="shape_a")
    lib = for_novel(_Cfg(tmp_path / "library"), novel_id, title="测试书")
    lib.ensure()
    text = "---\nterm: 嵇无悔\nkind: person\ntarget: Ji Wuhui\ngender: male\naliases: 嵇無悔\n---\n\n## who\nA man.\n"
    entry = from_text(text)
    lib.write_text(f"cast/{entry.slug}.md", text)
    sync(db, novel_id, entry, digest="", path=f"cast/{entry.slug}.md")
    return novel_id, lib


def test_a_person_the_chapter_reaches_only_by_an_alias_travels_their_card(tmp_path):
    """An alias hit points at the canonical card. Nothing asks the draft to write the name."""
    novel_id, lib = _ji(tmp_path)
    source = "嵇無悔抬起头来，没有说话。"
    job = assemble(db=_db(tmp_path), role="translator", novel_id=novel_id, chapter_id=1, source=source, style_text="", library=lib)
    assert job.names == ("嵇无悔",), "the card still travels: it is the pointer, not the demand"
    assert job.targets == {"嵇无悔": "Ji Wuhui"}


def test_a_name_the_draft_never_writes_is_not_a_finding(tmp_path):
    """Names are the reviewer's: `read_back` asks for none to appear and refuses no near-miss of one."""
    novel_id, lib = _ji(tmp_path)
    source = "嵇无悔站在那里，没有说话。"
    job = assemble(db=_db(tmp_path), role="translator", novel_id=novel_id, chapter_id=1, source=source, style_text="", library=lib)
    for draft in (
        "The young sect leader stood there, saying nothing.\n",
        "Ji Wuhue stood there, saying nothing.\n",
        "Ming Yue stood there, saying nothing.\n",
    ):
        assert read_back(job, {"draft.md": draft}, source=source).ok, draft


def test_a_chapter_that_reaches_no_name_ships_no_card(tmp_path):
    """No name occurred, so no card travels and the index says the chapter has none."""
    novel_id, lib = _ji(tmp_path)
    source = "风很大，她什么也没有说。"
    job = assemble(db=_db(tmp_path), role="translator", novel_id=novel_id, chapter_id=1, source=source, style_text="", library=lib)
    assert job.names == () and job.targets == {}
    assert not any(k.startswith(CAST_DIR) for k in job.files)
    assert job.files["index.md"] == "(no names decided for this novel yet)"
    assert "lists 0 name(s)" in job.files["brief.md"]


def test_a_file_nobody_asked_for_is_ignored_not_stored(tmp_path):
    result = read_back(_job(tmp_path), {"draft.md": _draft(), "out/library/cast/x.md": "owned", "notes.md": "hi"}, source="")
    assert set(result.files) == {"draft.md"}
    assert any("not something a translator is asked to write" in n for n in result.notes)


def test_a_missing_or_empty_output_is_a_refusal(tmp_path):
    assert "missing" in [p["kind"] for p in read_back(_job(tmp_path), {}, source="").problems]
    assert "empty" in [p["kind"] for p in read_back(_job(tmp_path), {"draft.md": "  \n"}, source="").problems]


def test_the_directives_carry_information_and_leave_the_prose(tmp_path):
    draft = _draft() + "\n\n> note: the index's Qingyun Sect reads wrong to me; used it anyway.\n"
    body, directives = split_directives(draft)
    assert directives == [{"kind": "note", "detail": "the index's Qingyun Sect reads wrong to me; used it anyway."}]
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
    assert findings[2]["unknown_kind"] == "made_up_kind" and findings[2]["kind"] == "addition"


def test_a_finding_wrapped_over_two_lines_is_one_finding():
    """The brief's own example wraps. Cutting each finding at its first line hands the next round half
    a sentence, which is how a round gets spent guessing what the reviewer meant."""
    findings = parse_findings(
        "\n".join(
            [
                "- [blocking] mis_parse: samples/03-chapter.md starts with the site's breadcrumb",
                "  (页 > 仙侠 > 第3页) which sits above the article in pages/04.html; the",
                "  container rule needs the <article> element",
                "",
                "- [cosmetic] register: " + '"swordsman" for 修士 is too casual',
            ]
        )
    )
    assert len(findings) == 2, findings
    assert findings[0]["detail"] == (
        "samples/03-chapter.md starts with the site's breadcrumb (页 > 仙侠 > 第3页) which sits "
        "above the article in pages/04.html; the container rule needs the <article> element"
    )
    assert findings[1]["detail"] == '"swordsman" for 修士 is too casual'


def test_compare_is_generous_about_length_and_honest_about_a_stub():
    source = "风很大。\n\n" * 200
    full = "The wind was loud.\n\n" * 200
    assert compare(source, full) == []
    assert "short" in [p["kind"] for p in compare(source, "The wind.\n\n")]


def test_a_draft_with_the_names_right_and_the_chapter_missing_is_still_refused(tmp_path):
    """The length check has to survive its own most convincing failure."""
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
    assert "short" in [p["kind"] for p in back.problems], back.problems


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
    config = pathlib.Path(__file__).resolve().parents[2] / "agent-config"
    roles = json.loads((config / "roles.json").read_text())
    assert set(roles["roles"]) == set(ROLE_OUTPUTS), "a role on one side and not the other"
    for name, role in roles["roles"].items():
        text = (config / role["brief"]).read_text()
        for out in ROLE_OUTPUTS[name]:
            if out.endswith("/"):
                continue
            assert out in text, f"{name}'s brief never mentions {out}, which is all it may write"
        for tool in role["tools"]:
            assert tool in PI_TOOLS, f"{name} is granted {tool}, which pi 1.8.0 does not declare"


def test_a_job_ships_no_file_its_brief_never_named(tmp_path):
    """The directory is the brief. A file in it nobody was told about is read by nobody, or by accident."""
    db = _db(tmp_path)
    novel_id, lib = _novel(db, tmp_path)
    config = pathlib.Path(__file__).resolve().parents[2] / "agent-config"
    prev = ["The gate stood above the clouds.", "Ming Ye did not go up."]
    for role in ("translator", "reviewer", "fixer", "librarian"):
        how_many = PREVIOUS_ROLES.get(role, 0)
        job = assemble(
            db,
            role=role,
            novel_id=novel_id,
            chapter_id=7,
            source=SOURCE,
            style_text="",
            library=lib,
            prev=prev,
            draft=_draft(),
            findings="- [blocking] wrong_gender \u00b63: he, not she",
        )
        text = (config / "roles" / f"{role}.md").read_text()
        lines = [line for line in text.splitlines() if line.startswith("    ")]
        named = {found for line in lines for found in re.findall(r"[\w.-]+\.md", line)}
        shipped = {k for k in job.files if k not in ("brief.md", "job.json") and not k.startswith(CAST_DIR)}
        assert shipped <= named, f"{role}'s job ships {sorted(shipped - named)}, which its brief never names"
        outputs = {out for out in ROLE_OUTPUTS[role] if out.endswith(".md")}
        assert named - outputs <= shipped, f"{role}'s brief names {sorted((named - outputs) - shipped)}, which its job does not ship"
        assert any(k.startswith(CAST_DIR) for k in job.files), f"{role}'s job ships no cast card for a chapter that names two"
        have = sorted(k for k in shipped if k.startswith("prev-"))
        assert have == [f"prev-{n}.md" for n in range(1, how_many + 1)], (
            f"{role}'s job ships {have}, but PREVIOUS_ROLES gives it {how_many}"
        )
        if any(k.startswith(CAST_DIR) for k in job.files):
            assert any("library/" in line for line in lines), f"{role}'s job ships {CAST_DIR} and names no directory"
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
    assert CAST_DIR.rstrip("/") in translator, "the brief must name the directory the job ships"


# --- what a run cost ---------------------------------------------------------


def _assistant(text: str, use: dict, *, stop: str = "stop") -> list[dict]:
    message = {
        "role": "assistant",
        "content": [{"type": "text", "text": text}],
        "stopReason": stop,
        "usage": use,
        "timestamp": 1_700_000_000_000,
    }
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
    """pi exits 0 on a 400 from the router, so the stream is the only place the reason exists."""
    refusal = {
        "role": "assistant",
        "content": [],
        "model": "thorough",
        "stopReason": "error",
        "errorMessage": "400: reasoning_effort: 'medium' is not a level this model's chat template takes",
        "usage": _use(0, 0),
    }
    stream = [{"type": "message_end", "message": refusal}, {"type": "agent_end", "messages": [refusal]}]
    sentence = model_error(stream)
    assert "chat template" in sentence, sentence
    assert "model thorough" in sentence, sentence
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
    assert usage([{"type": "turn_end", "messageUsage": {"input": 90_210, "output": 1_234}}]) == {
        "tokens_in": 0,
        "tokens_out": 0,
        "reasoning_tokens": 0,
        "cache_tokens": 0,
        "errors": 0,
        "tools": [],
    }


def test_a_title_line_keeps_its_place_and_loses_its_markup(tmp_path):
    """The pilot site's extracted text starts with its own title, so the draft's title is a paragraph."""
    titled = _draft().replace("Chapter One", "# Chapter One", 1)
    result = read_back(_job(tmp_path), {"draft.md": titled}, source=SOURCE)
    assert result.ok, result.problems
    first = result.files["draft.md"].split("\n\n")[0]
    assert first == "Chapter One", first
    assert any("title" in n for n in result.notes), result.notes


def test_a_title_written_over_a_source_that_has_none_is_removed(tmp_path):
    """A heading over prose with no title paragraph is not a paragraph; refusing it is not a fix."""
    source = "青云宗的山门在云上，风很大。\n\n明野站了很久，还是没有上去。他袖中那枚青玉佩忽然发烫起来，烫得他几乎要叫出声来。"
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
    heading_only = read_back(_job(tmp_path), {"draft.md": "# Chapter One"}, source=source)
    assert not heading_only.ok and any(p["kind"] == "paragraphs" for p in heading_only.problems), heading_only.problems


def test_a_new_line_names_a_kind_and_a_spelling(tmp_path):
    """Only a named thing becomes an entry: `[kind]` is what says so."""
    named, loose = new_names(
        [
            {"kind": "new", "detail": "[item] 玄天剑 → Xuantian Sword"},
            {"kind": "new", "detail": "小猫 → Kitty"},
            {"kind": "new", "detail": "[term] 色厉内荏 → fierce in countenance, feeble within"},
            {"kind": "new", "detail": "a wandering cultivator at the market"},
        ]
    )
    assert named == [{"term": "玄天剑", "kind": "item", "target": "Xuantian Sword", "detail": "[item] 玄天剑 → Xuantian Sword"}], named
    assert loose == ["小猫 → Kitty", "[term] 色厉内荏 → fierce in countenance, feeble within", "a wandering cultivator at the market"], (
        loose
    )


def test_a_kind_is_case_insensitive(tmp_path):
    """`[Person]` names a person just as `[person]` does; the kind is normalised."""
    named, loose = new_names(
        [
            {"kind": "new", "detail": "[Person] 明野 → Ming Ye"},
            {"kind": "new", "detail": "[PERSON] 西稚 → Xi Zhi"},
            {"kind": "new", "detail": "[Org] 青云门 → Qingyun Gate"},
        ]
    )
    assert [n["kind"] for n in named] == ["person", "person", "org"], named
    assert loose == [], loose


def test_a_kind_that_is_not_a_named_thing_is_not_an_entry(tmp_path):
    named, loose = new_names([{"kind": "new", "detail": "[idiom] 马首是瞻 → to follow one's lead"}])
    assert named == [] and loose == ["[idiom] 马首是瞻 → to follow one's lead"]


def test_redispatches_keeps_zero_and_falls_back_only_on_missing_or_unusable():
    assert redispatches({"agent_redispatch": 0}) == 0, "0 means no re-dispatches, not the default"
    assert redispatches({"agent_redispatch": 3}) == 3
    assert redispatches({"agent_redispatch": -1}) == 0
    assert redispatches({}) == 2
    assert redispatches({"agent_redispatch": None}) == 2
    assert redispatches({"agent_redispatch": "many"}) == 2
    assert redispatches(None) == 2
    assert DEFAULT_TIMEOUT_S == 3600, "the fallback bound is the seeded default, not 900"


def test_dispatch_payload_timeout_falls_back_on_an_unusable_setting():
    job = Job(role="translator", novel_id=1, chapter_id=2, revision_id=1)
    assert dispatch_payload(job, provider={"agent_timeout_s": "many"}, submit_to="http://x/y", tools=["read"])["timeout_s"] == 3600
    assert dispatch_payload(job, provider={"agent_timeout_s": 120}, submit_to="http://x/y", tools=["read"])["timeout_s"] == 120


def test_the_reviewer_briefs_example_finding_parses():
    """The brief is the contract: its example finding must survive `parse_findings`, or a
    reviewer that follows its brief produces a clean verdict on a dirty chapter."""
    brief = (pathlib.Path(__file__).resolve().parents[2] / "agent-config/roles/reviewer.md").read_text(encoding="utf-8")
    example = next(line.strip() for line in brief.splitlines() if line.strip().startswith("- [blocking]"))
    rows = parse_findings(example)
    assert len(rows) == 1, f"the brief's example did not parse: {example!r}"
    assert rows[0]["severity"] == "blocking" and rows[0]["paragraph"] == 12 and rows[0]["kind"] == "wrong_name", rows


def test_dispatch_payload_carries_no_key_at_all():
    job = Job(role="fixer", novel_id=1, chapter_id=2, revision_id=1)
    payload = dispatch_payload(
        job,
        provider={"base_url": "https://fast/v1", "model": "fast", "api_key": "secret-value"},
        submit_to="http://x/y",
        tools=["read"],
    )
    assert not any("key" in k for k in payload["provider"]), payload["provider"]
    assert "secret-value" not in str(payload["provider"])
    assert payload["provider"]["base_url"] == "https://fast/v1" and payload["provider"]["model"] == "fast"
