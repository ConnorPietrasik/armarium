"""The drafting pipeline's own judgements: what a page says about itself, and when a round earns a re-walk."""

from __future__ import annotations

import base64
import json

import pytest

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


def test_the_review_brief_says_how_many_chapters_and_not_them_all():
    """A book of 2712 chapters made the review brief 336KB, and a prompt is one argument: the kernel
    refuses it, the guest dies mid-request, and the app reads a dropped connection as an outage.
    """
    brief = adapter_loop._review_brief(
        url="https://a.example/book/dir",
        site_id="a_example",
        checks={"ok": True, "probe": {"chapters": [{"number": n, "title": f"第{n}章"} for n in range(1, 2713)]}},
        round_=1,
    )
    assert "2712 chapter reference(s)" in brief, brief[:400]
    assert len(brief) < 2000, f"the brief is {len(brief)} bytes"


def test_a_probe_that_raised_is_not_reported_as_a_book_with_no_chapters():
    """`probe` is absent exactly when probe() raised, and "0 chapter reference(s)" there says the site
    has no chapters — the opposite of the finding beside it, which sends the reviewer to look at a
    probe that never returned.
    """
    brief = adapter_loop._review_brief(
        url="https://a.example/book/dir",
        site_id="a_example",
        checks={"ok": False, "probe": None, "findings": [{"kind": "probe", "detail": "probe() raised KeyError", "blocking": True}]},
    )
    assert "0 chapter reference(s)" not in brief, brief
    assert "probe() raised" in brief, brief


PIECE = "https://a.example/book/2_2.html"


class _GradeBox:
    """A guest that answers a check, and — when the draft names pages it did not have — fetches them.

    What it did not fetch comes back the way the real guest returns it: a recorded failure, not a
    silence. `stranded` are the urls the walk never reached at all — neither a page nor a failure.
    """

    def __init__(
        self, *, verdicts: list[dict], pages: list[dict] | None = None, echo: bool = False, broken: Exception | None = None, stranded=()
    ):
        self.verdicts, self.pages, self.echo, self.broken = verdicts, pages or [], echo, broken
        self.stranded = set(stranded)
        self.checks, self.asked = [], []

    def check_adapter(self, site_id: str, source: str, pages: list[dict], url: str = "", **kw) -> dict:
        self.checks.append(len(pages))
        return self.verdicts[min(len(self.checks) - 1, len(self.verdicts) - 1)]

    def fetch_pages(self, url: str, *, limit: int | None = None, budget_s: float | None = None, render: bool = False, extra=()) -> dict:
        self.asked.append((list(extra), render))
        if self.broken is not None:
            raise self.broken
        if self.echo:
            return {"pages": [_page(url=u) for u in extra]}
        served = {str(p.get("url")) for p in self.pages}
        return {
            "pages": list(self.pages),
            "failures": [
                {"url": u, "status": 404, "error": "the site answered 404"} for u in extra if u not in served and u not in self.stranded
            ],
        }


def _graded(tmp_path, box, evidence: dict, *, provider: dict | None = None) -> tuple[dict, list[str]]:
    from app import repo
    from app.db import DB
    from app.store import Store

    db = DB.open(tmp_path / "grade.sqlite3")
    db.init()
    if provider is not None:
        db.set_setting("provider", provider)
    store = Store.open(tmp_path / "grade-store")
    novel_id = repo.create_novel(db, evidence["url"], state="drafting", adapter_id="a_example")
    path = store.put_text(adapter_loop.EVIDENCE_KIND, novel_id, json.dumps(evidence))[1]
    out, _path, _evidence = adapter_loop.grade(
        db,
        store,
        box,
        site_id="a_example",
        source="class adapter: pass",
        url=evidence["url"],
        novel_id=novel_id,
        evidence=evidence,
        evidence_path=path,
        sleep=lambda _s: None,
    )
    return out, [str(r["message"]) for r in db.recent_events(60, novel_id)]


def _two_pages() -> dict:
    return {
        "url": "https://a.example/book/dir",
        "rendered": False,
        "pages": [_page(url="https://a.example/book/dir"), _page(url="https://a.example/book/1.html")],
    }


def test_a_passing_draft_is_topped_up_before_the_verdict_stands(tmp_path):
    """A check that passed without the pages the draft named has not seen the whole chapter: the
    pages are fetched and the draft graded again, and only then is the verdict a verdict."""
    box = _GradeBox(verdicts=[{"ok": True, "needed": [PIECE], "findings": []}], pages=[_page(url=PIECE)])
    out, _said = _graded(tmp_path, box, _two_pages())
    assert box.asked == [([PIECE], False)], box.asked
    assert len(box.checks) == 2, box.checks
    assert out["ok"] is True, out["findings"]


def test_a_passing_verdict_on_pages_the_site_will_not_answer_does_not_stand(tmp_path):
    """The draft named a page, the site did not answer it, and the chapter the verdict describes
    cannot be stored whole: not a verdict to activate on."""
    box = _GradeBox(verdicts=[{"ok": True, "needed": [PIECE], "findings": []}])
    out, said = _graded(tmp_path, box, _two_pages())
    assert box.asked == [([PIECE], False)], box.asked
    assert not out["ok"], out
    assert any(f["blocking"] and "did not answer" in f["detail"] for f in out["findings"]), out["findings"]
    assert any("downgraded" in m for m in said), said


def test_a_verdict_the_bound_stopped_short_of_is_not_downgraded(tmp_path):
    """The bound is the pipeline's, not the site's and not the draft's: a page it never went and asked
    for cannot be evidence that the site would not answer.
    """
    verdict = {"ok": True, "needed": [f"{PIECE}-{n}" for n in range(adapter_loop.TOPUP_PAGES + 2)], "findings": []}
    box = _GradeBox(verdicts=[verdict], echo=True)
    out, _said = _graded(tmp_path, box, _two_pages())
    assert len(box.asked) == 1 and len(box.asked[0][0]) == adapter_loop.TOPUP_PAGES, box.asked
    assert out["ok"], out["findings"]


def test_a_top_up_the_site_answered_nothing_says_so(tmp_path):
    """ "fetched and graded again" has to be true. A draft that named a page the site does not have is
    graded on the pages it already had, and the operator is told that and not the opposite.
    """
    verdict = {"ok": False, "needed": [PIECE], "findings": [{"kind": "split", "detail": "one piece", "blocking": True}]}
    box = _GradeBox(verdicts=[verdict])
    _out, said = _graded(tmp_path, box, _two_pages())
    assert box.asked == [([PIECE], False)], box.asked
    assert any("answered none of them" in m for m in said), said
    assert not any("graded again" in m for m in said), said
    assert len(box.checks) == 1, "the site answered nothing, so the same evidence was graded twice"


def test_a_top_up_carries_the_render_the_first_walk_paid_for(tmp_path):
    """A site whose pages are read through the browser has its pieces read that way too: handing the
    check bytes for the page it was told it cannot use is a verdict about the wrong copy.
    """
    verdict = {"ok": False, "needed": [PIECE], "findings": []}
    box = _GradeBox(verdicts=[verdict], pages=[_page(url=PIECE)])
    evidence = _two_pages()
    evidence["pages"][0]["rendered_b64"] = base64.b64encode(RAW.encode()).decode()
    _out, said = _graded(tmp_path, box, evidence)
    assert box.asked == [([PIECE], True)], box.asked
    assert any("graded again" in m for m in said), said


def test_the_manifest_shows_the_pages_the_site_refused():
    """A 404 is a fact worth reading, and the draft that asked for it is the one that needs to read it:
    the failures are part of the evidence the agent is shown, not a key nobody opens.
    """
    files = adapter_loop.page_files(
        {
            "url": "https://a.example/book/dir",
            "pages": [_page()],
            "failures": [{"url": PIECE, "status": 404, "error": "the site answered 404", "asked_for": True}],
        }
    )
    shown = json.loads(files["pages/manifest.json"])["pages"]
    assert [p["url"] for p in shown] == ["https://a.example/book/1.html", PIECE], shown
    assert shown[1]["status"] == 404 and shown[1]["asked_for"] is True, shown[1]
    assert not [name for name in files if "2_2" in name], "there is no page to show, and none was invented"
    # and the manifest's own rule holds: no `file` is how it says the site did not give the page
    assert "file" not in shown[1] and "file" in shown[0], shown


def test_a_tier_that_reads_the_dom_is_topped_up_from_the_dom(tmp_path):
    """A browser-tier draft replays from the DOM, so a page the walk rendered nothing for is one it
    cannot read. Counting its bytes as holding it skips the top-up for the one case that needs it,
    and the page that comes back has to be rendered or the top-up fetched the wrong copy.
    """
    dom = base64.b64encode(b"<html><body><p>the page a reader sees</p></body></html>").decode()
    bytes_only = {"url": PIECE, "name": "p", "text": "bytes", "raw_b64": base64.b64encode(b"bytes").decode()}
    verdict = {"ok": False, "tier": "{tier}", "needed": [PIECE], "findings": []}

    def asked_for(tier: str) -> list:
        evidence = _two_pages()
        # the walk rendered what it could: this box has a browser, and one page's render failed
        evidence["pages"][0]["rendered_b64"] = dom
        evidence["pages"].append(bytes_only)
        box = _GradeBox(verdicts=[{**verdict, "tier": tier}])
        (tmp_path / tier).mkdir()
        _graded(tmp_path / tier, box, evidence)
        return box.asked

    assert asked_for("browser") == [([PIECE], True)], "the DOM the draft reads was never fetched"
    assert asked_for("http") == [], "and the bytes the http tier does read were fetched again"


def test_a_box_with_no_browser_is_not_asked_to_render_a_second_time(tmp_path):
    """A walk that rendered nothing is a box with no browser. Asking it again per url is a loop, and
    the novel parks on that finding instead.
    """
    verdict = {"ok": False, "tier": "browser", "needed": ["https://a.example/book/1.html"], "findings": []}
    box = _GradeBox(verdicts=[verdict])
    _graded(tmp_path, box, _two_pages())
    assert box.asked == [], box.asked


def test_a_page_that_came_back_without_its_render_counts_as_answered(tmp_path):
    """The top-up's report is about the site: a browser-tier page whose render failed still came
    back, and "the site answered none of them" would blame the site for the render.
    """
    verdict = {"ok": False, "tier": "browser", "needed": [PIECE], "findings": []}
    bytes_page = {"url": PIECE, "name": "p", "text": "bytes", "raw_b64": base64.b64encode(b"bytes").decode()}
    box = _GradeBox(verdicts=[verdict], pages=[bytes_page])
    evidence = _two_pages()
    evidence["pages"][0]["rendered_b64"] = base64.b64encode(RAW.encode()).decode()
    _out, said = _graded(tmp_path, box, evidence)
    assert box.asked == [([PIECE], True)], box.asked
    assert any("came back and the draft was graded again" in m for m in said), said


def test_stored_evidence_that_is_not_a_document_is_a_refusal_not_a_silence(tmp_path):
    """A top-up merges into what is stored at `evidence_path`; a file that is not an evidence
    document would be replaced in silence, and the walk's pages gone without a word.
    """
    from app import repo
    from app.db import DB
    from app.store import Store

    db = DB.open(tmp_path / "notdoc.sqlite3")
    db.init()
    store = Store.open(tmp_path / "notdoc-store")
    novel_id = repo.create_novel(db, "https://a.example/book/dir", state="drafting", adapter_id="a_example")
    path = store.put_text(adapter_loop.EVIDENCE_KIND, novel_id, json.dumps([1, 2, 3]))[1]
    with pytest.raises(adapter_loop.Pipeline):
        adapter_loop.gather(db, store, None, url="https://a.example/book/dir", novel_id=novel_id, evidence_path=path)


def test_a_top_up_the_app_could_not_fetch_is_not_the_sites_failure(tmp_path):
    """The guest never got as far as the site, so the page is not one the site declined to answer.

    Parking a novel on that turns one dropped connection into a verdict about a draft, which is the
    whole thing `unavailable` and the check's own retries exist to prevent.
    """
    from app.vm_client import VMError

    verdict = {"ok": True, "needed": [PIECE], "findings": []}
    box = _GradeBox(verdicts=[verdict], broken=VMError("guest unreachable: connection reset"))
    out, said = _graded(tmp_path, box, _two_pages())
    assert box.asked == [([PIECE], False)], box.asked
    assert out["ok"], out["findings"]
    assert not [f for f in out["findings"] if f["blocking"]], out["findings"]
    assert any("could not be fetched" in m for m in said), said
    assert not any("downgraded" in m for m in said), said


def test_a_page_that_came_back_unrendered_does_not_downgrade_a_pass(tmp_path):
    """A browser-tier page whose render failed still came back, and the verdict has to agree with the
    event above it: the same run cannot say the page came back and that the site did not answer it.
    """
    verdict = {"ok": True, "tier": "browser", "needed": [PIECE], "findings": []}
    bytes_page = {"url": PIECE, "name": "p", "text": "bytes", "raw_b64": base64.b64encode(b"bytes").decode()}
    box = _GradeBox(verdicts=[verdict], pages=[bytes_page])
    evidence = _two_pages()
    evidence["pages"][0]["rendered_b64"] = base64.b64encode(RAW.encode()).decode()
    out, said = _graded(tmp_path, box, evidence)
    assert box.asked == [([PIECE], True)], box.asked
    assert any("came back and the draft was graded again" in m for m in said), said
    assert out["ok"], out["findings"]
    assert not any("did not answer" in m for m in said), said


def test_a_page_off_the_books_own_host_is_never_charged_to_the_site(tmp_path):
    """A top-up only asks the site's own host, so a url off it can never come back — and a draft that
    passes must not be downgraded for a page nobody was ever going to be sent to get.
    """
    elsewhere = "https://cdn.example/2_2.html"
    verdict = {"ok": True, "needed": [PIECE, elsewhere], "findings": []}
    box = _GradeBox(verdicts=[verdict], pages=[_page(url=PIECE)])
    out, said = _graded(tmp_path, box, _two_pages())
    assert box.asked == [([PIECE], False)], f"the off-host url was asked for: {box.asked}"
    assert out["ok"], out["findings"]
    assert not any("downgraded" in m for m in said), said


def test_a_page_the_budget_stranded_is_not_the_sites_silence(tmp_path):
    """A top-up that ran out of budget before putting a url on the wire has not asked it: the site
    never saw the page, and a verdict that passed cannot be downgraded for a page nobody fetched.
    """
    stranded = "https://a.example/book/2_3.html"
    verdict = {"ok": True, "needed": [PIECE, stranded], "findings": []}
    box = _GradeBox(verdicts=[verdict], pages=[_page(url=PIECE)], stranded=[stranded])
    out, said = _graded(tmp_path, box, _two_pages())
    assert box.asked == [([PIECE, stranded], False)], box.asked
    assert out["ok"], out["findings"]
    assert not any("did not answer" in m for m in said), said


def test_a_top_up_keeps_the_walks_own_meta(tmp_path):
    """The evidence document's meta describes the walk the pages came from: a top-up's own counts
    and stop reason are about a second, smaller operation, and must not stand in for the first's.
    """
    from app import repo
    from app.db import DB
    from app.store import Store

    db = DB.open(tmp_path / "meta.sqlite3")
    db.init()
    store = Store.open(tmp_path / "meta-store")
    novel_id = repo.create_novel(db, "https://a.example/book/dir", state="drafting", adapter_id="a_example")
    held = {
        "url": "https://a.example/book/dir",
        "pages": [_page(url="https://a.example/book/dir")],
        "meta": {"asked": 3, "limit": 8, "stopped": "", "asked_for": []},
    }
    path = store.put_text(adapter_loop.EVIDENCE_KIND, novel_id, json.dumps(held))[1]

    class TopUp:
        def fetch_pages(self, url, *, limit=None, budget_s=None, render=False, extra=()):
            return {
                "pages": [_page(url=u) for u in extra],
                "meta": {"asked": len(extra), "limit": limit or 8, "stopped": "", "asked_for": list(extra)},
            }

    _doc, new_path = adapter_loop.gather(
        db, store, TopUp(), url="https://a.example/book/dir", novel_id=novel_id, evidence_path=path, extra=[PIECE]
    )
    stored = json.loads(store.text_of(new_path))
    assert stored["meta"]["asked"] == 3, stored["meta"]
    assert stored["meta"]["asked_for"] == [PIECE], stored["meta"]
    assert [p["url"] for p in stored["pages"]] == ["https://a.example/book/dir", PIECE], stored["pages"]


def test_a_top_up_with_no_stored_path_merges_into_the_pages_in_hand(tmp_path):
    """A grade handed no evidence path has nothing to merge the top-up into; the pages in hand are
    stored first, or the re-check would be graded on the top-up's pages alone.
    """
    from app import repo
    from app.db import DB
    from app.store import Store

    db = DB.open(tmp_path / "nopath.sqlite3")
    db.init()
    store = Store.open(tmp_path / "nopath-store")
    novel_id = repo.create_novel(db, "https://a.example/book/dir", state="drafting", adapter_id="a_example")
    verdict = {"ok": True, "needed": [PIECE], "findings": []}
    box = _GradeBox(verdicts=[verdict], pages=[_page(url=PIECE)])
    out, new_path, _evidence = adapter_loop.grade(
        db,
        store,
        box,
        site_id="a_example",
        source="class adapter: pass",
        url="https://a.example/book/dir",
        novel_id=novel_id,
        evidence=_two_pages(),
        evidence_path="",
        sleep=lambda _s: None,
    )
    assert box.asked == [([PIECE], False)], box.asked
    assert out["ok"], out["findings"]
    held = json.loads(store.text_of(new_path))
    assert [p["url"] for p in held["pages"]] == [
        "https://a.example/book/dir",
        "https://a.example/book/1.html",
        PIECE,
    ], held["pages"]


def test_the_top_up_bound_is_the_operators_to_move(tmp_path):
    """How much of a site one draft may be sent back for is a setting beside the two that bound the
    walk itself, and not a ceiling the app enforces: a book cut over four pages needs more than a book
    cut over two, and moving the number is an edit and not a deploy.
    """
    verdict = {"ok": True, "needed": [f"{PIECE}-{n}" for n in range(adapter_loop.TOPUP_PAGES + 4)], "findings": []}
    box = _GradeBox(verdicts=[verdict], echo=True)
    _graded(tmp_path / "wide", box, _two_pages(), provider={"adapter_topup_pages": 6})
    assert len(box.asked[0][0]) == 6, box.asked

    narrow = _GradeBox(verdicts=[verdict], echo=True)
    _graded(tmp_path / "none", narrow, _two_pages(), provider={"adapter_topup_pages": 0})
    assert narrow.asked == [], "0 fetched nothing, so it asked nothing"


def test_a_database_from_before_the_setting_falls_back_to_the_default(tmp_path):
    """A row written before `adapter_topup_pages` existed has no such key, and reading it as 0 would
    take the top-up away from every draft already in flight.
    """
    verdict = {"ok": True, "needed": [PIECE], "findings": []}
    box = _GradeBox(verdicts=[verdict], pages=[_page(url=PIECE)])
    _graded(tmp_path, box, _two_pages(), provider={"base_url": "http://x/v1"})
    assert box.asked == [([PIECE], False)], box.asked
