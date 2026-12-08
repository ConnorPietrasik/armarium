"""Reading real model output: fences, control characters, and answers that got cut off.

The rule is that an answer is never thrown away and a rescue is never silent. Everything
here is what the real router actually did during the first live run: a reviewer quoting a
source span containing a literal newline, and a review with so many findings that the write
did not finish.
"""

from __future__ import annotations

import pytest

from app.pipeline.loop import translate_chapter
from app.pipeline.parse import ParseError, extract_json, extract_json_detailed, parse_review

CLEAN = {"verdict": "clean", "completeness_ratio": 1.0, "findings": []}


@pytest.fixture(autouse=True)
def _whole_chapter_asks(db):
    """These tests script one scripted answer per role, so the chapter has to be asked for
    in a single call; the segmentation behaviour is tested in test_loop.py."""
    db.set_setting("translate_chunk_words", 0)


def test_prose_and_fences_around_the_object_are_not_a_problem():
    data, note = extract_json_detailed(
        'Sure! Here it is:\n```json\n{"verdict": "clean", "findings": []}\n```\nDone.'
    )
    assert data["verdict"] == "clean" and note == ""


def test_a_literal_newline_inside_a_quoted_span_still_reads_and_says_so():
    raw = '{"verdict": "issues", "findings": [{"severity": "blocking", "kind": "omission", "span": "line one\nline two", "detail": "x"}]}'
    data, note = extract_json_detailed(raw)
    assert data["findings"][0]["span"] == "line one\nline two"
    assert "control characters" in note


def _cut_off_review() -> str:
    """A real-length review that stops mid-write: long enough that a rescue has to start
    past the halfway mark, one complete finding per element."""
    head = '{"verdict": "issues", "completeness_ratio": 0.99, "findings": ['
    tail = '", "detail": "a clause the translation does not carry at all, spelled out so the document is chapter-length"}'
    items = ", ".join(
        '{"severity": "blocking", "kind": "omission", "span": "span number ' + f"{i:02d}" + tail
        for i in range(40)
    )
    return head + items + ", " + items[0][:60]


def test_a_review_cut_off_mid_write_keeps_the_findings_that_finished():
    review = parse_review(_cut_off_review())
    assert len(review["findings"]) == 40, [f["span"] for f in review["findings"]]
    assert review["findings"][0]["span"] == "span number 00"
    assert review["blocking"] == 40


def test_a_document_with_nothing_complete_in_it_is_still_a_failure():
    with pytest.raises(ParseError):
        parse_review('{"verdict": "issues", "findings": [{"severity": "blocking", "kin')


def test_the_rescue_is_written_on_the_chapter(db, store, llm, chapter, router):
    """A salvaged review is an incomplete review; the operator has to be able to see that
    from the chapter, not by diffing the JSON."""
    novel_id, chapter_id = chapter
    router.script(
        reviewer=[
            {
                "verdict": "issues",
                "findings": [
                    {"severity": "blocking", "kind": "omission", "span": "not in the text", "detail": "x"}
                ],
            }
        ]
    )
    lines: list[str] = []
    translate_chapter(
        db, store, llm, novel_id=novel_id, chapter_id=chapter_id, fix_rounds=0, log=lines.append
    )
    assert not [m for m in lines if "cut off" in m or "control characters" in m]

    router.reset()
    router.script(
        reviewer=[
            {"raw": {"choices": [{"message": {"content": _cut_off_review()}, "finish_reason": "stop"}]}}
        ]
    )
    lines2: list[str] = []
    translate_chapter(
        db, store, llm, novel_id=novel_id, chapter_id=chapter_id, fix_rounds=0, log=lines2.append
    )
    assert [m for m in lines2 if "cut off" in m], lines2


def test_an_answer_that_cannot_be_read_is_kept_and_pointed_at(db, store, llm, chapter, router):
    novel_id, chapter_id = chapter
    router.script(
        translator=[
            {
                "raw": {
                    "choices": [
                        {"message": {"content": "translation incoming, no JSON"}, "finish_reason": "stop"}
                    ],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 9},
                }
            }
        ]
    )
    res = translate_chapter(db, store, llm, novel_id=novel_id, chapter_id=chapter_id, fix_rounds=0)
    assert res.status == "failed" and "no JSON object" in res.reason
    assert "re-asked once for strict JSON and it failed again" in res.reason, res.reason
    assert "raw output kept at" in res.reason, res.reason
    path = res.reason.rsplit("kept at ", 1)[1].rstrip("). ").strip()
    assert "no JSON" in store.text_of(path), "the kept output is the answer we could not read"
    assert len(router.requests("translator")) == 2, "it asks once more, then stops and says so"


def test_a_re_ask_for_strict_json_is_recorded_on_the_chapter(db, store, llm, chapter, router):
    """The repair turn is a second attempt at the same subject, and the candidate it
    produces has to be distinguishable from one that parsed the first time."""
    novel_id, chapter_id = chapter
    router.script(
        translator=[
            {
                "raw": {
                    "choices": [{"message": {"content": "Not JSON, sorry"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 4},
                }
            },
            {"translation": "One.\n\nTwo.", "annotations": [], "glossary_candidates": []},
        ],
        reviewer=[CLEAN],
    )
    lines: list[str] = []
    res = translate_chapter(
        db, store, llm, novel_id=novel_id, chapter_id=chapter_id, fix_rounds=0, log=lines.append
    )
    assert res.status == "final", res.reason
    assert [m for m in lines if "re-asking for strict JSON" in m], lines
    assert [m for m in lines if "came from a re-ask" in m], lines
    asks = router.requests("translator")
    assert len(asks) == 2
    assert "exactly one JSON object" in asks[1]["body"]["messages"][-1]["content"]
    assert asks[1]["body"]["messages"][-2]["role"] == "user"


def test_no_model_answer_is_parsed_without_the_repair_path():
    """The re-ask exists because real answers break in ways the parser cannot cover. A
    call site that parses straight from the model re-opens that hole, and it is invisible
    until a live run: which is exactly how the review path missed this once."""
    import ast
    from pathlib import Path

    src = Path(__file__).resolve().parents[2] / "app" / "pipeline" / "loop.py"
    tree = ast.parse(src.read_text(encoding="utf-8"))
    parsers = {"parse_translation", "parse_review", "parse_fix"}
    repaired: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "_ask_json":
            for arg in node.args + [k.value for k in node.keywords]:
                if isinstance(arg, ast.Name) and arg.id in parsers:
                    repaired.add(arg.lineno)
    direct = [
        f"line {node.lineno}: {node.func.id}"
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", "") in parsers
        and node.lineno not in repaired
    ]
    assert not direct, f"parsed without the one-repair path: {direct}"


def test_a_review_cut_off_after_its_first_findings_still_arrives_with_those_findings():
    """A reviewer that runs out of room mid-list is not a reviewer that said nothing.

    The first live *agent* run lost a chapter exactly this way: the answer began
    `{"verdict": "issues", "findings": [ {...}, {"severity": "blocking", "ki` and stopped, and salvage
    refused to read anything that had not survived past the halfway mark - so a review with finished
    findings parsed as no review at all, and a chapter that had a usable review was marked failed. The
    halfway floor protected against nothing: the note already says how much was dropped, and the
    chapter log already shows the note. What is kept is reported as incomplete, which is the only
    honest reading of it.
    """
    raw = (
        '{"verdict": "issues", "completeness_ratio": 0.98, "findings": [\n'
        '  {"severity": "blocking", "kind": "omission", "span": "\u9752\u4e91\u5b97", "detail": "sect renamed"},\n'
        '  {"severity": "cosmetic", "kind": "typo", "span": "the gate", "detail": "double space"},\n'
        '  {"severity": "blocking", "kind": "wrong_gender", "span": "Ming Ye said, "'
    )

    out = parse_review(raw)

    assert out["parse_note"] and "cut off" in out["parse_note"], out
    assert len(out["findings"]) == 2 and out["blocking"] == 1, out
    assert out["verdict"] == "issues", "a review holding a blocking finding is not clean"


def test_an_answer_that_never_closes_its_json_says_which_failure_it_is():
    """`no JSON object in model output` described two different failures, and only one of them is
    actionable. An answer that opens an object and stops mid-string ran out of room; an answer with no
    brace at all is a model that refused the contract. The operator needs the first sentence."""
    with pytest.raises(ParseError) as err:
        extract_json('{"translation": "the sect rose above the clouds and then the model ran out')
    message = str(err.value)
    assert "never closes it" in message and "cut off" in message, message
    assert "inside a string" in message, "the cut was mid-string, and that is worth knowing"

    with pytest.raises(ParseError) as err:
        extract_json("I cannot review this chapter, sorry.")
    assert "no JSON object" in str(err.value)
