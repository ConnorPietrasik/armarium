"""Encoding detection and the declared-transform pipeline."""

from __future__ import annotations

import pytest

from app.text.encoding import decode_bytes, sniff_declared
from app.text.normalize import (
    DEFAULT_WATERMARKS,
    apply_steps,
    count_markers,
    step,
    watermark_hits,
)

CN = "例书 示例作者"


def test_gb18030_bulk_decodes_and_is_not_reported_as_utf8():
    raw = CN.encode("gb18030")
    got = decode_bytes(raw, prefer="gb18030")
    assert got.text == CN
    assert got.encoding == "gb18030"
    assert got.was_utf8 is False
    assert got.replacement_chars == 0


def test_utf8_wins_when_it_works():
    got = decode_bytes(CN.encode("utf-8"))
    assert (got.encoding, got.was_utf8) == ("utf-8", True)


def test_declared_charset_is_used_and_recorded():
    raw = b'<meta charset="gb18030"/>' + CN.encode("gb18030")
    assert sniff_declared(raw) == "gb18030"
    got = decode_bytes(raw)
    assert (got.encoding, got.declared) == ("gb18030", "gb18030")


def test_undecodable_bytes_raise_instead_of_becoming_mojibake():
    """A silently replaced char downstream reads as fluent English and is wrong."""
    with pytest.raises(ValueError):
        decode_bytes(b"\xff" * 13)  # invalid for utf-8/gb18030/big5, odd for utf-16


def test_transforms_are_named_ordered_and_measured():
    text = "标题\r\n　　第一段\r\n　　第二段\r\n"
    steps = (step("crlf_to_lf"), step("strip_ideographic_indent"), step("collapse_blank_lines"))
    got = apply_steps(text, steps)
    assert got.text == "标题\n第一段\n第二段\n"
    assert [a.name for a in got.applied] == ["crlf_to_lf", "strip_ideographic_indent", "collapse_blank_lines"]
    meta = got.metadata()
    assert meta[0] == {
        "name": "crlf_to_lf",
        "params": {},
        "chars_before": len(text),
        "chars_after": len(text) - 3,
    }
    assert all(m["chars_before"] >= m["chars_after"] for m in meta)


def test_transform_provenance_is_serialisable_for_revision_metadata():
    import json

    got = apply_steps("a\r\nb", (step("crlf_to_lf"),))
    assert json.loads(json.dumps(got.metadata()))[0]["name"] == "crlf_to_lf"


def test_unknown_transform_is_a_hard_error():
    with pytest.raises(KeyError):
        step("no_such_cleaning_step")


def test_watermarks_are_dropped_as_whole_lines():
    text = "正常段落\n笔趣阁 www.bqg00.com 请收藏本站\n另一段正常\n天才一秒记住本站地址 www.x.com\n"
    got = apply_steps(text, (step("strip_watermarks"),)).text
    assert "正常段落" in got and "另一段正常" in got
    assert "笔趣阁" not in got and "天才一秒记住" not in got


def test_watermark_detector_reports_what_cleaning_saw():
    text = "正常\n笔趣阁 www.bqg00.com\n"
    assert watermark_hits(text, DEFAULT_WATERMARKS)
    assert watermark_hits("干净的正文") == []


def test_truncation_markers_are_counted_for_anomaly_detection():
    text = "正文正文\n章节错误，请报错\n继续阅读\n"
    found = count_markers(text)
    assert found.get("章节错误") == 1 or any("错误" in k for k in found)
    assert "继续阅读" in found


def test_zero_width_and_indent_cleaning_is_idempotent():
    text = "　　第一段\u200b\n　　第二段\n"
    once = apply_steps(text, (step("strip_zero_width"), step("strip_ideographic_indent"))).text
    twice = apply_steps(once, (step("strip_zero_width"), step("strip_ideographic_indent"))).text
    assert once == twice == "第一段\n第二段\n"
