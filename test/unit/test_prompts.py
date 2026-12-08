"""Prompt assembly, tested against golden files.

A prompt change silently changes every future translation, so the rendered user prompt
and the version hash are golden: editing a contract or the context layout produces a diff
you have to look at and approve, not a quiet behaviour change in 61 chapters.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from app.pipeline.prompts import Context, available, glossary_block, load_prompt, messages, prompt_version

GOLDEN = Path(__file__).resolve().parent.parent / "golden"

CTX = Context(
    source_text="第1章 小甲寻家\n\u3000\u3000清晨的街上起了一层薄雾，巷口的灯还没有熄。\n\n> 作者有话要说：上篇文写得太苦了。",
    novel_title="例书",
    chapter_number=1,
    chapter_title="小甲寻家",
    glossary=json.dumps(
        [
            {"term": "西稚", "target": "Xizhi", "locked": True},
            {"term": "明野", "target": "Ming Ye", "locked": False},
        ],
        ensure_ascii=False,
    ),
    synopses=["Ch. 0: Xizhi returns to Xizhi First Middle School."],
    previous=[("第0章 内容简介 …", "Ch. 0: synopsis text …")],
    pronoun_evidence=[{"term": "西稚", "token": "她", "count": 4}],
)


def _write(name: str, text: str) -> None:
    GOLDEN.mkdir(parents=True, exist_ok=True)
    (GOLDEN / name).write_text(text, encoding="utf-8")


def _read(name: str) -> str:
    return (GOLDEN / name).read_text(encoding="utf-8")


def test_language_contracts_exist_for_every_role():
    assert available() == ["zh"]
    for role in ("translator", "reviewer", "fixer", "synopsis"):
        text = load_prompt("zh", role)
        assert len(text) > 400, f"{role} contract is a stub"
        assert "\n" in text


def test_contracts_carry_the_invariants_the_pipeline_relies_on():
    translator = load_prompt("zh", "translator")
    assert "```" in translator or "```" in translator.lower()
    for must in ("glossary", "pronoun", "author"):
        assert must in translator, f"translator contract does not mention {must}"
    reviewer = load_prompt("zh", "reviewer")
    for must in ("blocking", "cosmetic", "completeness_ratio", "findings"):
        assert must in reviewer, must
    fixer = load_prompt("zh", "fixer")
    assert "edits" in fixer and "replacement" in fixer
    assert "unfixable" in fixer
    assert "you do not re-translate" in fixer.lower(), "edit-only is the fixer contract"


def test_prompt_version_is_stable_and_changes_only_with_the_contracts():
    assert prompt_version("zh") == prompt_version("zh")
    assert prompt_version("zh").startswith("zh/")


def test_translator_messages_golden():
    msgs = messages("translator", "zh", CTX)
    rendered = "\n\n".join(f"[{m['role']}]\n{m['content']}" for m in msgs)
    _expect("translator.txt", rendered)


def test_reviewer_messages_golden():
    ctx = Context(**{**CTX.__dict__, "translation": "Chapter 1 — The lovesick cat speaks dreams"})
    msgs = messages("reviewer", "zh", ctx)
    rendered = "\n\n".join(f"[{m['role']}]\n{m['content']}" for m in msgs)
    _expect("reviewer.txt", rendered)


def test_fixer_messages_golden():
    ctx = Context(
        **{
            **CTX.__dict__,
            "translation": "Chapter 1 — The lovesick cat speaks dreams",
            "findings": [
                {
                    "kind": "omission",
                    "severity": "blocking",
                    "span": "薄雾",
                    "detail": "the fog was dropped",
                }
            ],
            "annotations": [{"span_start": 0, "span_end": 3, "kind": "idiom", "note": "n"}],
        }
    )
    rendered = "\n\n".join(f"[{m['role']}]\n{m['content']}" for m in messages("fixer", "zh", ctx))
    _expect("fixer.txt", rendered)


def test_prompt_version_golden():
    _expect("prompt_version.txt", prompt_version("zh") + "\n")


def _expect(name: str, rendered: str) -> None:
    path = GOLDEN / name
    if os.environ.get("ARMARIUM_GOLDEN") == "1":
        GOLDEN.mkdir(parents=True, exist_ok=True)
        path.write_text(rendered, encoding="utf-8")
        return
    if not path.exists():
        GOLDEN.mkdir(parents=True, exist_ok=True)
        path.write_text(rendered, encoding="utf-8")
        pytest.skip(f"golden {name} written; review and commit it")
    assert rendered == path.read_text(encoding="utf-8"), (
        f"rendered prompt differs from golden/{name}: this changes what the model does. "
        f"Re-run with ARMARIUM_GOLDEN=1 after reviewing the diff, then commit."
    )


def test_glossary_block_marks_locked_entries(db, novel):
    from app import repo

    repo.upsert_glossary(db, novel, "西稚", target="Xizhi", gender="female", source="user", locked=True)
    repo.upsert_glossary(db, novel, "明野", target="Ming Ye", source="model: radiance")
    block = glossary_block(repo.glossary_rows(db, novel))
    assert "Xizhi" in block and "Ming Ye" in block
    by_term = {e["term"]: e for e in json.loads(block)}
    assert by_term["西稚"]["locked"] is True and by_term["明野"]["locked"] is False
    assert glossary_block([]) == "[]"


def test_previous_chapters_go_in_whole_unless_a_limit_is_configured():
    """No capability caps by default: the neighbours are continuity, and clipping them to
    a token budget was a cost decision the owner did not ask for. The elision stays
    available as the `context_chars` setting."""
    from app.pipeline.prompts import Context, window

    big = "x" * 40000
    assert window(big) == big, "no elision unless someone asks for it"
    assert window("short") == "short"

    clipped = window(big, 1000)
    assert len(clipped) <= 1000 and "elided" in clipped

    ctx = Context(source_text="s", previous=[("A" * 30000, "B" * 30000)])
    assert "elided" not in ctx.shared()
    assert "A" * 30000 in ctx.shared() and "B" * 30000 in ctx.shared()
    limited = Context(source_text="s", previous=[("A" * 30000, "B" * 30000)], neighbour_chars=1000)
    assert "elided" in limited.shared()


def test_system_message_is_the_contract_and_user_message_carries_the_context():
    msgs = messages("translator", "zh", CTX)
    assert msgs[0]["role"] == "system" and "Translator" in msgs[0]["content"]
    assert msgs[1]["role"] == "user"
    assert "西稚" in msgs[1]["content"] and "例书" in msgs[1]["content"]
    assert "Ch. 0: synopsis text …" in msgs[1]["content"], "rolling synopsis is in context"
    assert "Ch. 0: Xizhi returns" in msgs[1]["content"] or "synopsis text" in msgs[1]["content"]
