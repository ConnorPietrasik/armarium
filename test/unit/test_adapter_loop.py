"""The drafting pipeline's own judgements: what a page says about itself, and when a round earns a re-walk."""

from __future__ import annotations

import base64
import json

from app import adapter_loop
from app.vm_client import VMError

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


# --- the check is a dispatch, not a local run --------------------------------

EVIDENCE = {
    "url": "https://a.example/book/1.html",
    "pages": [
        {"url": "https://a.example/book/1.html", "raw_b64": base64.b64encode(b"<html>one</html>").decode()},
        {"url": "https://a.example/book/2.html", "raw_b64": base64.b64encode(b"<html>two</html>").decode()},
    ],
}


class _Box:
    """A guest that answers `check_adapter` with whatever the test tells it, or fails trying."""

    def __init__(self, *, verdict: dict | None = None, fault: Exception | None = None) -> None:
        self.verdict, self.fault, self.calls = verdict, fault, 0

    def check_adapter(self, site_id: str, source: str, pages: list[dict], url: str = "", **kw) -> dict:
        self.calls += 1
        if self.fault is not None:
            raise self.fault
        return self.verdict or {}


def _checked(tmp_path, box) -> dict:
    from app import repo
    from app.db import DB
    from app.store import Store

    db = DB.open(tmp_path / "armarium.sqlite3")
    db.init()
    novel_id = repo.create_novel(db, EVIDENCE["url"], state="drafting", adapter_id="a_example")
    return adapter_loop.check(
        db,
        Store.open(tmp_path / "store"),
        box,
        site_id="a_example",
        source="class adapter: pass",
        evidence=EVIDENCE,
        novel_id=novel_id,
        sleep=lambda _s: None,
    )


def test_a_guest_that_is_unreachable_is_asked_again_before_it_parks_a_novel(tmp_path):
    """A blip is not a verdict on the draft. One attempt would park a novel that was one packet from
    being graded; the retries are what keeps an outage from costing a round a person has to redo.
    """
    box = _Box(fault=VMError("the scraper VM is not reachable: ConnectError"))
    out = _checked(tmp_path, box)
    assert box.calls == adapter_loop.CHECK_ATTEMPTS, box.calls
    assert out["unavailable"] is True and out["ok"] is False
    assert f"after {adapter_loop.CHECK_ATTEMPTS} attempt" in out["blocking"][0]["detail"], out["blocking"]


def test_a_guest_that_answers_with_a_refusal_is_not_retried_as_an_outage(tmp_path):
    """It took the request and said no. Retrying an answer is not resilience, and calling it
    `unavailable` would park the novel for an infrastructure failure that did not happen.
    """
    box = _Box(fault=VMError("adapter a_example refused: no pages to check the adapter against", status=422))
    out = _checked(tmp_path, box)
    assert box.calls == 1, box.calls
    assert out["unavailable"] is False, "the guest is up and speaking; this is not an outage"
    assert out["blocking"] and "refused to run this check" in out["blocking"][0]["detail"], out["blocking"]


def test_a_verdict_from_the_guest_is_taken_as_the_whole_answer(tmp_path):
    box = _Box(verdict={"ok": True, "loaded": True, "hosts": ["a.example"], "findings": []})
    out = _checked(tmp_path, box)
    assert box.calls == 1
    assert out["ok"] is True and out["unavailable"] is False and out["guest_said"] is True
    assert out["hosts"] == ["a.example"], "the hosts the draft reads are what the row routes on"
