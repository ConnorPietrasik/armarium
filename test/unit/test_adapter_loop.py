"""The drafting pipeline's own judgements: what a page says about itself, and when a round earns a re-walk."""

from __future__ import annotations

import base64
import json

from app import adapter_loop

P1, P2, P3 = "院里忽然传来一个极为愤怒的声音。", "陈念走出空调房，一层闷汗罩上来。", "下课铃声唱完，她已消失在校门口。"
RAW = f"<html><body><div>{P1}</div><div>{P2}</div><div>{P3}</div></body></html>"


def _page(**kw) -> dict:
    return {
        "url": "https://a.example/book/1.html",
        "name": "pages/01-a.html",
        "text": RAW,
        "raw_b64": base64.b64encode(RAW.encode()).decode(),
        **kw,
    }


def test_the_manifest_says_when_the_bytes_and_the_browser_disagree():
    same = adapter_loop.page_files(
        {"url": "https://a.example/book/1.html", "pages": [_page(rendered=True, rendered_b64=base64.b64encode(RAW.encode()).decode())]}
    )
    assert json.loads(same["pages/manifest.json"])["pages"][0]["same_as_bytes"] is True

    shuffled = f"<html><body><div>{P3}</div><div>{P1}</div><div>{P2}</div></body></html>"
    apart = adapter_loop.page_files(
        {"url": "https://a.example/book/1.html", "pages": [_page(rendered=True, rendered_b64=base64.b64encode(shuffled.encode()).decode())]}
    )
    entry = json.loads(apart["pages/manifest.json"])["pages"][0]
    assert entry["same_as_bytes"] is False, "a site that reorders with JavaScript answers the same url twice"
    assert entry["rendered"].endswith(".rendered.html")
    assert any(name.endswith(".rendered.html") for name in apart), "and the copy is in the job directory to be read"


def test_injected_text_between_the_paragraphs_is_still_the_same_page():
    injected = f"<html><body><div>{P1}</div><iframe src='/ad'></iframe><div>{P2}</div><div>{P3}</div></body></html>"
    assert adapter_loop._in_order(RAW, injected) is True


def test_a_round_earns_a_rendered_re_walk_only_while_the_last_walk_could_answer():
    said = [{"kind": "needs_browser", "detail": "the bytes are not the chapter"}]
    assert adapter_loop.wants_render(said) is True
    assert adapter_loop.wants_render([{"kind": "mis_parse"}]) is False, "a wrong selector is not a reason to walk the site again"
    assert adapter_loop.wants_render(said, {"pages": [_page(rendered_b64="x")]}) is False, "it already has the DOM"
    assert adapter_loop.wants_render(said, {"rendered": True, "pages": [_page(render_error="FetchError: busy")]}) is True, (
        "a walk whose renders errored has not answered the question"
    )
    assert adapter_loop.wants_render(said, {"rendered": True, "pages": [_page()]}) is False, (
        "a box with no browser will not answer the second ask either"
    )


def test_a_rendered_round_asks_for_new_pages_not_the_ones_it_has():
    """`render` re-walks the site, so the evidence it would reuse has to go: the stored pages have no DOM in them."""
    from app import repo
    from app.db import DB

    db = DB.open(":memory:")
    db.init()
    novel_id = repo.create_novel(db, url="https://a.example/book/1.html", state="drafting", adapter_id="a_example")
    queue = adapter_loop.enqueue_draft(
        db,
        novel_id=novel_id,
        url="https://a.example/book/1.html",
        site_id="a_example",
        round_=2,
        evidence_path="old/evidence.md",
        render=True,
    )
    row = db.conn.execute("select payload_json from jobs where id = ?", (queue,)).fetchone()
    payload = json.loads(row["payload_json"])
    assert payload["render"] is True and payload["evidence"] == ""
    assert payload["findings"] == [] and payload["round"] == 2
