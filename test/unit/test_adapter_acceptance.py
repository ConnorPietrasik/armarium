"""The acceptance battery a drafted adapter has to pass before anyone believes it."""

from __future__ import annotations

import base64
import inspect
import json
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

from adapters.base import Fetched
from adapters.examples.shape_a import ShapeAAdapter
from app import guest_evidence
from app.fetch import HttpFetcher
from app.pacing import Pacer
from app.scrape_contract import (
    ReplayFetcher,
    _flat,
    _headings_of,
    _is_repeated_heading,
    _next_hrefs,
    _pieces_of,
    accept_adapter,
    collect_evidence,
)
from test.mocks.synthetic_site import paginated_like

BOOK = "27965"
SEED_A_PATH = f"/read/{BOOK}/2.html"
EXAMPLES = Path(__file__).resolve().parents[2] / "adapters" / "examples"
SHAPE_A_SOURCE = (EXAMPLES / "shape_a.py").read_text(encoding="utf-8")
SHAPE_B_SOURCE = (EXAMPLES / "shape_b.py").read_text(encoding="utf-8")
ORIGIN = "https://shape-b.example"
STEM = "19_b/bkbsP"


def guest_check(source: str, pages: list[dict], **kw):
    """`run_check` as the guest runs it, permission included."""
    return guest_evidence.run_check(source, pages, executes=True, **kw)


def grade(source: str, pages: list[dict], **kw):
    """`accept_adapter` as the guest runs it: grading a draft means executing it.

    The app-side default is a refusal (see `test_an_unexecuted_draft_is_a_refusal_not_a_pass`), so the
    battery that proves a draft works has to ask for the guest's permission explicitly.
    """
    return accept_adapter(source, pages, executes=True, **kw)


class DictFetcher:
    """A Fetcher over generated pages, for shapes that do not need a socket to exist."""

    def __init__(self, pages: dict[str, bytes]) -> None:
        self.pages = pages
        self.calls: list[str] = []

    def fetch(self, url: str, *, headers: dict | None = None, browser: bool = False) -> Fetched:
        self.calls.append(url)
        raw = self.pages.get(url)
        if raw is None:
            from adapters.base import FetchError

            raise FetchError(url, 404, "not generated")
        return Fetched(url=url, status=200, body=raw, headers={"content-type": "text/html"})


def _pages(site_fetcher, seed: str, **kw) -> list[dict]:
    out = collect_evidence(site_fetcher, seed, sleep=lambda _s: None, **kw)
    return out["pages"]


def _canonical(pages: list[dict], origin: str) -> list[dict]:
    """Re-label the evidence with the shape's own host, bytes untouched."""
    out = []
    for page in pages:
        copy = dict(page)
        copy["url"] = page["url"].replace(origin, "https://shape-a.example")
        out.append(copy)
    return out


@pytest.fixture
def evidence_a(site) -> dict:
    """The real thing: an evidence pass over the generated shape-A site, paced but not sleeping."""
    with HttpFetcher() as fetch:
        out = collect_evidence(fetch, site.url(SEED_A_PATH), sleep=lambda _s: None)
    out["pages"] = _canonical(out["pages"], site.base_url)
    return out


def test_evidence_reads_the_seed_then_the_same_directory(evidence_a):
    urls = [p["url"] for p in evidence_a["pages"]]
    assert urls[0].endswith(SEED_A_PATH), "the page the operator pasted is the first thing shown"
    assert any(u.endswith(f"/read/{BOOK}/") for u in urls), "and the chapter list one directory up"
    assert all(f"/read/{BOOK}/" in u or p["outside"] for p, u in zip(evidence_a["pages"], urls, strict=True)), (
        f"pages from another book, unlabelled: {urls}"
    )
    assert any(p["outside"] for p in evidence_a["pages"]), "the download landing page is part of the story"
    assert all(p["text"] and p["status"] == 200 for p in evidence_a["pages"])
    assert evidence_a["failures"] == []


def test_evidence_counts_requests_and_honours_the_pace(site):
    pace = Pacer()
    with HttpFetcher() as fetch:
        slept: list[float] = []
        first = collect_evidence(fetch, site.url(SEED_A_PATH), limit=4, pacer=pace, sleep=slept.append)
        assert len(first["pages"]) <= 4
        host = "127.0.0.1"
        recorded = pace.to_dict().get(host) or {}
        assert int(recorded.get("requests") or 0) == len(first["pages"]), "one request per page, recorded"
        second = collect_evidence(fetch, site.url(SEED_A_PATH), limit=2, pacer=pace, sleep=slept.append)
        assert slept, "the second pass waited for the pace instead of hammering"
        assert second["pages"], "waiting is not failing"


def test_a_big_page_is_carried_whole(site):
    """Nothing shown to the agent is cut: a truncated page reads as a shorter book and invites guesses."""
    big = "<html><body><p>" + ("the chapter text, repeated. " * 30_000) + "</p></body></html>"
    fetch = DictFetcher({site.url(SEED_A_PATH): big.encode()})
    out = collect_evidence(fetch, site.url(SEED_A_PATH), limit=1, sleep=lambda _s: None)
    page = out["pages"][0]
    assert page["chars"] == len(page["text"]) == len(big)
    assert "truncated" not in page


def test_the_shape_a_reference_adapter_passes(evidence_a):
    """The battery must be satisfiable by the good case, or it is not a gate, it is a wall."""
    out = grade(SHAPE_A_SOURCE, evidence_a["pages"], seed_url=evidence_a["pages"][0]["url"], site_id="shape_a")
    blocking = [f for f in out["findings"] if f["blocking"]]
    assert out["ok"], blocking
    assert out["loaded"] and out["site_id"] == "shape_a"
    assert ShapeAAdapter.site_id == out["site_id"]
    assert out["probe"]["title"], out["findings"]
    assert len(out["samples"]) == 3, out["findings"]
    for sample in out["samples"]:
        assert sample["chars"] > 200 and sample["blocks"] > 10, sample["title"]
        assert "<" not in sample["text"]
    assert out["evidence"] >= 4 and out["fetched"] >= 4


def test_the_shape_b_reference_adapter_passes():
    pages = {f"{ORIGIN}{path}": raw for path, raw in paginated_like(book_id=STEM, pages=40).paths.items()}
    fetch = DictFetcher(pages)
    seed = f"{ORIGIN}/gl/{STEM}.html"
    evidence = collect_evidence(fetch, seed, limit=6, sleep=lambda _s: None)
    assert len(evidence["pages"]) >= 3, evidence
    out = grade(SHAPE_B_SOURCE, evidence["pages"], seed_url=seed, site_id="shape_b")
    blocking = [f for f in out["findings"] if f["blocking"]]
    assert out["ok"], blocking
    assert out["bulk"] == "none offered"
    assert all("http" not in s["text"].lower() for s in out["samples"]), "page furniture in the prose"


def _broken(source: str, old: str, new: str) -> str:
    assert old in source, old
    return source.replace(old, new, 1)


def test_markup_left_in_the_prose_is_a_refusal(evidence_a):
    seed = evidence_a["pages"][0]["url"]
    source = _broken(
        SHAPE_A_SOURCE,
        "        body = extract_blocks(",
        "        return _raw_chapter(fetch, ref)\n        body = extract_blocks(",
    )
    source += """

def _raw_chapter(fetch, ref):
    from adapters.base import Chapter
    from app.text.html_extract import Block, ExtractedBody

    raw = fetch.fetch(ref.url).body.decode("utf-8", "ignore")
    return Chapter(
        number=ref.number,
        title=ref.title,
        kind=ref.kind,
        url=ref.url,
        body=ExtractedBody(blocks=(Block(kind="para", text=raw),)),
        raw=raw.encode("utf-8"),
        via="http",
    )
"""
    out = grade(source, evidence_a["pages"], seed_url=seed, site_id="shape_a")
    assert not out["ok"]
    kinds = {f["kind"] for f in out["findings"] if f["blocking"]}
    assert "extract" in kinds, out["findings"]


def test_an_adapter_that_invents_urls_cannot_hide_behind_a_short_evidence_set():
    """If nothing came back, the URLs it asked for are not evidence running out — they are fiction."""
    source = _broken(
        SHAPE_A_SOURCE,
        "        body = extract_blocks(",
        "        fetch.fetch(ref.url.rstrip('/') + '-does-not-exist.html')\n        body = extract_blocks(",
    )
    pages = [
        {
            "url": f"https://shape-a.example/read/{BOOK}/2.html",
            "raw_b64": base64.b64encode(b"<html><body>nothing here</body></html>").decode(),
        }
    ]
    out = grade(source, pages, seed_url="https://shape-a.example/read/27965/2.html", site_id="shape_a")
    assert not out["ok"]
    assert any(f["kind"] == "invented_urls" and f["blocking"] for f in out["findings"]), out["findings"]


def test_a_missing_page_alone_is_not_a_verdict(evidence_a):
    """The evidence is a sample. A chapter outside it is reported, and does not veto the adapter."""
    source = _broken(
        SHAPE_A_SOURCE,
        "        page = self._get(fetch, ref.url)",
        "        if (ref.number or 0) > 2:\n"
        "            fetch.fetch('https://shape-a.example/read/27965/999.html')\n"
        "        page = self._get(fetch, ref.url)",
    )
    out = grade(source, evidence_a["pages"], seed_url=evidence_a["pages"][0]["url"], site_id="shape_a")
    assert out["ok"], [f for f in out["findings"] if f["blocking"]]
    assert any(f["kind"] == "invented_urls" and not f["blocking"] for f in out["findings"])


def test_an_unsafe_draft_is_refused_before_it_is_loaded(evidence_a):
    out = grade(
        SHAPE_A_SOURCE + "\nimport socket\n",
        evidence_a["pages"],
        seed_url=evidence_a["pages"][0]["url"],
        site_id="shape_a",
    )
    assert not out["ok"] and not out["loaded"]
    assert out["findings"][0]["kind"] == "unsafe", out["findings"]


def test_a_needs_browser_adapter_is_judged_by_the_box_that_fetches(evidence_a):
    """The bytes are one copy of a page and the DOM is another: which one grades a draft is the question."""
    seed = evidence_a["pages"][0]["url"]
    source = _broken(SHAPE_A_SOURCE, "needs_browser = False", "needs_browser = True")

    # nothing was rendered, so the check has no copy of the page this draft says it reads
    ungraded = grade(source, evidence_a["pages"], seed_url=seed, site_id="shape_a")
    assert not ungraded["ok"]
    assert any(f["kind"] == "browser" and f["blocking"] and "no rendered copy" in f["detail"] for f in ungraded["findings"]), ungraded[
        "findings"
    ]

    # the same pages with the browser's copy beside them — a gather that went through the browser has
    # one of every page — so the draft is graded against the DOM it says it reads
    rendered = [dict(p, rendered_b64=p["raw_b64"]) for p in evidence_a["pages"]]
    graded = grade(source, rendered, seed_url=seed, site_id="shape_a")
    assert graded["ok"], graded["findings"]
    assert graded["tier"] == "browser" and graded["rendered"] == len(rendered)
    assert grade(source, rendered, seed_url=seed, site_id="shape_a", rendering=True)["ok"]

    cannot = grade(source, rendered, seed_url=seed, site_id="shape_a", rendering=False)
    assert not cannot["ok"]
    assert any(f["kind"] == "browser" and f["blocking"] and "no browser" in f["detail"] for f in cannot["findings"]), cannot["findings"]

    isolated = guest_check(source, rendered, url=seed, site_id="shape_a", isolated=False, rendering=False)
    assert not isolated["ok"] and any(f["kind"] == "browser" for f in isolated["findings"]), isolated


def test_a_rendered_draft_is_graded_against_the_dom_not_the_bytes(evidence_a):
    """The tier is real only if the check can tell the two copies apart: this one reads the DOM."""
    seed = evidence_a["pages"][0]["url"]
    chapter = next(p for p in evidence_a["pages"] if "/read/" in p["url"] and not p["url"].endswith("/"))
    shell = base64.b64encode(b'<html><body><div id="Content"></div></body></html>').decode()
    # a browser-shaped gather: a copy of every page, and on one of them the two copies disagree
    pages = [dict(p, rendered_b64=p["raw_b64"], raw_b64=shell if p["url"] == chapter["url"] else p["raw_b64"]) for p in evidence_a["pages"]]
    needs = _broken(SHAPE_A_SOURCE, "needs_browser = False", "needs_browser = True")

    plain = grade(SHAPE_A_SOURCE, pages, seed_url=seed, site_id="shape_a")
    assert not plain["ok"] and any(f["kind"] == "extract" for f in plain["findings"]), plain["findings"]

    browser = grade(needs, pages, seed_url=seed, site_id="shape_a")
    assert browser["ok"], browser["findings"]
    assert browser["tier"] == "browser" and browser["samples"], "the DOM is what it extracted from"


def test_an_adapter_that_finds_no_novel_is_refused(evidence_a):
    seed = evidence_a["pages"][0]["url"]
    gutted = _broken(
        SHAPE_A_SOURCE,
        "        return ProbeResult(meta, tuple(chapters), bulk_links, tuple(warnings))",
        "        return ProbeResult(meta, (), bulk_links, tuple(warnings))",
    )
    out = grade(gutted, evidence_a["pages"], seed_url=seed, site_id="shape_a")
    assert not out["ok"]
    assert any(f["kind"] == "identity" for f in out["findings"]), out["findings"]


def test_the_isolated_check_says_exactly_what_the_in_process_one_says(evidence_a):
    """The default runs a draft in a child process; this is the proof that it is the *same* check."""
    seed = evidence_a["pages"][0]["url"]
    good = guest_check(SHAPE_A_SOURCE, evidence_a["pages"], url=seed, site_id="shape_a")
    assert good["ok"], good["findings"]
    assert good == guest_check(SHAPE_A_SOURCE, evidence_a["pages"], url=seed, site_id="shape_a", isolated=False), (
        "the two modes disagree about a passing draft"
    )

    gutted = _broken(
        SHAPE_A_SOURCE,
        "        return ProbeResult(meta, tuple(chapters), bulk_links, tuple(warnings))",
        "        return ProbeResult(meta, (), bulk_links, tuple(warnings))",
    )
    bad = guest_check(gutted, evidence_a["pages"], url=seed, site_id="shape_a")
    assert not bad["ok"] and any(f["blocking"] for f in bad["findings"]), bad
    assert bad == guest_check(gutted, evidence_a["pages"], url=seed, site_id="shape_a", isolated=False), (
        f"the two modes disagree about a failing draft: {bad['findings']}"
    )


def test_a_draft_that_loops_is_answered_in_both_modes(evidence_a):
    """The bound is the other half of why this is safe to run at all, so it has to survive isolation."""
    # Time-based, not iteration-count-based: the isolated child's bound is
    # `max(5.0, timeout_s - 15.0)`, so with `timeout_s=2.0` it is 5 s, not 2 s, and a fixed
    # 120M-element build finishes inside it on a fast host. Ten seconds exceeds both bounds.
    # (`datetime` is allowlisted for adapters; `time` and `__import__` are not.)
    looping = SHAPE_A_SOURCE.replace(
        "from __future__ import annotations", "from __future__ import annotations\n\nfrom datetime import datetime", 1
    ).replace(
        "    def matches(self, url: str) -> bool:",
        "    def matches(self, url: str) -> bool:\n        _until = datetime.now().timestamp() + 10.0\n        while datetime.now().timestamp() < _until:\n            pass\n",
        1,
    )
    for isolated in (True, False):
        out = guest_check(
            looping,
            evidence_a["pages"],
            url=evidence_a["pages"][0]["url"],
            site_id="shape_a",
            timeout_s=2.0,
            isolated=isolated,
        )
        assert not out["ok"] and any(f["kind"] == "hang" for f in out["findings"]), (isolated, out)


def test_the_check_child_is_handed_none_of_the_app_secrets(monkeypatch):
    """The child's environment is the whole point of the subprocess, so it is tested as a control."""
    for name, value in (
        ("ARMARIUM_EDGE_KEY", "edge-credential"),
        ("ARMARIUM_SUBMIT_TOKEN", "machine-credential"),
        ("ARMARIUM_LLM_API_KEY", "model-credential"),
        ("ARMARIUM_DB", "/somewhere/armarium.sqlite3"),
    ):
        monkeypatch.setenv(name, value)
    env = guest_evidence._child_env()
    assert not [k for k in env if k.startswith("ARMARIUM_")], sorted(env)
    for secret in ("edge-credential", "machine-credential", "model-credential", "armarium.sqlite3"):
        assert secret not in json.dumps(env), f"{secret} rode into the child's environment"
    assert env.get("PYTHONPATH"), "the child cannot import the contract without it, and then every check hangs"


def test_an_extract_that_is_a_permutation_of_the_page_is_blocked(evidence_a):
    """The check that does not need an opinion.

    A site under attack serves the chapter and a few hundred decoys and hides the decoys with CSS, so
    the bytes are a permutation and the rendered page is the book. An adapter written against the
    bytes produces the chapter's own sentences in an order no reader was shown — which is why it reads
    like prose, and why a reviewer that misses it lets a scrambled book into the library. Only the
    rendered page knows the order, so only the rendered page can settle it.
    """
    import base64

    chapter = next(p for p in evidence_a["pages"] if "/read/" in p["url"] and not p["url"].endswith("/"))
    seed = evidence_a["pages"][0]["url"]
    para = "<p>{}</p>"
    real = [f"paragraph number {i} of the chapter, long enough to be one" for i in range(1, 7)]
    # the bytes: every paragraph, shuffled, and a copy of each hidden by CSS
    served = "".join(para.format(t) for t in [real[3], real[0], real[5], real[1], real[4], real[2]])
    hidden = "".join(f'<p style="display:none">{t}</p>' for t in reversed(real))
    shell = "<html><body><h1 id='BookName'>Chapter 1</h1><span id='Content'>{}</span></body></html>"
    bytes_page = shell.format(served + hidden)
    # the page a reader sees: the same paragraphs, in order, and nothing else
    seen = shell.format("".join(para.format(t) for t in real))
    pages = [dict(p, rendered_b64="") for p in evidence_a["pages"]]
    pages = [
        dict(p, raw_b64=base64.b64encode(bytes_page.encode()).decode(), rendered_b64=base64.b64encode(seen.encode()).decode())
        if p["url"] == chapter["url"]
        else p
        for p in pages
    ]

    out = grade(SHAPE_A_SOURCE, pages, seed_url=seed, site_id="shape_a")
    blocked = [f for f in out["findings"] if f["kind"] == "needs_browser" and f["blocking"]]
    assert blocked, out["findings"]
    assert "order the rendered page does not have them in" in blocked[0]["detail"]

    # and the same page read through the browser is the book, which is the whole point of the tier
    honest = _broken(SHAPE_A_SOURCE, "needs_browser = False", "needs_browser = True")
    good = grade(honest, pages, seed_url=seed, site_id="shape_a")
    assert not [f for f in good["findings"] if f["kind"] == "needs_browser"], good["findings"]


def test_an_unexecuted_draft_is_a_refusal_not_a_pass(evidence_a):
    """The app grades nothing: a caller without permission gets a blocking refusal, and never a silent ok.

    This is the property the whole design rests on. If this ever flips to a pass, the app has started
    running model-written source again.
    """
    seed = evidence_a["pages"][0]["url"]
    out = accept_adapter(SHAPE_A_SOURCE, evidence_a["pages"], seed_url=seed, site_id="shape_a", executes=False)
    assert out["ok"] is False and out["loaded"] is False
    assert [f["kind"] for f in out["findings"]] == ["check"], out["findings"]
    assert out["findings"][0]["blocking"] is True


def test_grading_a_draft_cannot_happen_by_omitting_a_word():
    """Both doors that execute a draft make the caller say `executes`, and neither has a default.

    A default of False is safe but silent: the call that means "run this" and the call that means "do not"
    look identical, and only one of them is a way back into the app. Requiring the word means a
    re-introduced local check either says so out loud — where test/check_contract.py fails on it — or
    raises a TypeError where nobody can miss it.
    """
    for fn in (accept_adapter, guest_evidence.run_check):
        param = inspect.signature(fn).parameters["executes"]
        assert param.default is inspect.Parameter.empty, f"{fn.__module__}.{fn.__name__} defaults executes"
        assert param.kind is inspect.Parameter.KEYWORD_ONLY, f"{fn.__name__} should not take executes positionally"


def test_a_year_in_a_title_is_not_a_piece_of_the_chapter(evidence_a):
    """ "(2024/2025)" in a title is a year range, and the only thing that tells it from "(1/2)" is that
    a chapter is not cut into two thousand pages. Read as a piece, it is a blocking finding against a
    draft that parsed the chapter perfectly, and a redraft cannot argue with a blocking finding.
    """
    out = grade(SHAPE_A_SOURCE, _marked(evidence_a, "第2章 (2024/2025)"), seed_url=evidence_a["pages"][0]["url"], site_id="shape_a")
    assert not [f for f in out["findings"] if f["kind"] == "split"], out["findings"]


def test_a_page_that_says_it_is_one_piece_of_two_still_has_to_be_joined(evidence_a):
    """The same sentence, read as what it is, and only when the page backs it up: a chapter that names
    a page after it is a chapter with a second piece, and the check goes and gets that page.
    """
    seed = evidence_a["pages"][0]["url"]
    pointed = grade(SHAPE_A_SOURCE, _marked(evidence_a, "第2章 (1/2)", "3_2.html"), seed_url=seed, site_id="shape_a")
    said = [f for f in pointed["findings"] if f["kind"] == "split" and f["blocking"]]
    assert said and "part 1 of 2" in said[0]["detail"], pointed["findings"]
    assert pointed["needed"] == [f"{seed.rsplit('/', 1)[0]}/3_2.html"], pointed["needed"]


def test_a_piece_claim_without_a_page_after_it_is_an_observation(evidence_a):
    """A page calling itself part 1 of 2 and naming nothing after it is a heading, not a second piece:
    a blocking refusal the drafter cannot answer parks a novel that was never split.
    """
    out = grade(SHAPE_A_SOURCE, _marked(evidence_a, "第2章 (1/2)"), seed_url=evidence_a["pages"][0]["url"], site_id="shape_a")
    said = [f for f in out["findings"] if f["kind"] == "split"]
    assert said and not said[0]["blocking"] and "part 1 of 2" in said[0]["detail"], out["findings"]
    assert out["needed"] == [], out["needed"]


def test_a_piece_marker_behind_a_year_range_in_the_same_heading_is_read(evidence_a):
    """(2024/2025) and (1/2) in one heading: reading only a heading's first bracket match throws
    the piece away with the year, and the chapter looks whole when it is half.
    """
    seed = evidence_a["pages"][0]["url"]
    pointed = grade(SHAPE_A_SOURCE, _marked(evidence_a, "第2章 (2024/2025) (1/2)", "3_2.html"), seed_url=seed, site_id="shape_a")
    said = [f for f in pointed["findings"] if f["kind"] == "split" and f["blocking"]]
    assert said and "part 1 of 2" in said[0]["detail"], pointed["findings"]
    assert pointed["needed"] == [f"{seed.rsplit('/', 1)[0]}/3_2.html"], pointed["needed"]


def test_a_pager_link_rather_than_a_script_still_names_the_page_to_fetch(evidence_a):
    """The blocking decision and the fetch have to read the same pointers: a site that pages with
    a `rel="next"` link got a blocking finding and no top-up — a page nobody was sent to get.
    """
    seed = evidence_a["pages"][0]["url"]
    pages = []
    for page in evidence_a["pages"]:
        copy = dict(page)
        raw = base64.b64decode(str(page.get("raw_b64") or "")).decode("utf-8", "replace")
        if "<title>" in raw:
            raw = raw.replace("<title>", "<title>第2章 (1/2) ", 1)
            raw = raw.replace("</body>", '<a rel="next" href="3_2.html">下一頁</a></body>')
            copy["raw_b64"] = base64.b64encode(raw.encode()).decode()
        pages.append(copy)
    out = grade(SHAPE_A_SOURCE, pages, seed_url=seed, site_id="shape_a")
    said = [f for f in out["findings"] if f["kind"] == "split" and f["blocking"]]
    assert said and "part 1 of 2" in said[0]["detail"], out["findings"]
    assert out["needed"] == [f"{seed.rsplit('/', 1)[0]}/3_2.html"], out["needed"]


def test_a_pointer_is_read_off_the_attribute_and_not_off_a_name_that_ends_in_it():
    """`data-rel="next"` is not `rel="next"`, and reading one as the other sends the top-up after a
    page the site never offered as this chapter's next. And the pager is the link's whole label: a
    prose mention of 下一页, or a `rel=next` inside an href of its own, is not a pointer.
    """
    assert _next_hrefs('<a href="/a.html" rel="next">next</a>') == ["/a.html"]
    assert _next_hrefs('<a href="/b.html" data-rel="next">next</a>') == []
    assert _next_hrefs('<a href="/c.html" rel="nofollow">next</a>') == []
    assert _next_hrefs('<a href="/d?rel=next">x</a>') == []
    assert _next_hrefs('<a href="/e.html">翻到下一頁</a>') == []
    assert _next_hrefs('<a href="/f.html"> 下一頁 </a>') == ["/f.html"]


def _marked(evidence: dict, mark: str, pointer: str = "") -> list[dict]:
    pages = []
    for page in evidence["pages"]:
        copy = dict(page)
        raw = base64.b64decode(str(page.get("raw_b64") or "")).decode("utf-8", "replace")
        if "<title>" in raw:
            raw = raw.replace("<title>", f"<title>{mark} ", 1)
            if pointer:
                raw = raw.replace("</body>", f"<script>var nextUrl = '{pointer}';</script></body>")
            copy["raw_b64"] = base64.b64encode(raw.encode()).decode()
        pages.append(copy)
    return pages


def test_a_piece_read_from_the_dom_is_counted_as_joined():
    """On a site whose bytes are a shell the words are the DOM's, for the seed and for every piece.
    Reading a piece as bytes alone reports a page that added nothing, which is the one shape neither
    of the split findings can see: it is neither a piece with unused prose nor a chapter with none.
    """
    shell = b"<html><head><title>t</title></head><body><div id=app></div></body></html>"
    first = "<h1>第1章 (1/2)</h1><p>\u3000\u3000第一段正文内容足够长可以匹配。</p>"
    second = "<h1>第1章 (2/2)</h1><p>\u3000\u3000第二段正文内容也足够长可以匹配。</p>"
    pages = [
        {
            "url": "https://a.example/1.html",
            "raw_b64": base64.b64encode(shell).decode(),
            "rendered_b64": base64.b64encode(f"<html><body>{first}</body></html>".encode()).decode(),
        },
        {
            "url": "https://a.example/1_2.html",
            "raw_b64": base64.b64encode(shell).decode(),
            "rendered_b64": base64.b64encode(f"<html><body>{second}</body></html>".encode()).decode(),
        },
    ]
    fetch = ReplayFetcher(pages, browser=True)
    asked = ["https://a.example/1.html", "https://a.example/1_2.html"]
    joined = "第1章 (1/2)\n\n\u3000\u3000第一段正文内容足够长可以匹配。\n\n\u3000\u3000第二段正文内容也足够长可以匹配。"
    cut = "第1章 (1/2)\n\n\u3000\u3000第一段正文内容足够长可以匹配。"
    assert _pieces_of(joined, fetch, asked[0], asked) == [{"url": asked[1], "paragraphs": 1, "used": 1, "starts_chapter": False}]
    assert _pieces_of(cut, fetch, asked[0], asked)[0]["used"] == 0, "the piece was fetched and thrown away"


def test_a_ratio_in_prose_is_still_prose_the_chapter_owed():
    """A "(3/5)" in a chapter's own prose is not the heading every piece repeats, and a regex cannot
    tell the two apart on the paragraph alone. The page is what says which of its lines is a heading,
    so a paragraph is excused only when the page carries it as one — or when it is nothing but a
    marker, which is a pager. A paragraph excused by pattern is a paragraph the piece's account of
    itself quietly loses, and that is the one thing this block exists to notice.
    """
    page = (
        "<html><body><h1>第2章 青云宗 (2/3)</h1>"
        "<p>这一版是 (2024/2025) 年的整理本</p>"
        "<p>这一版是 (3/5) 年的整理本</p>"
        "<p>(1/2)</p>"
        "</body></html>"
    )
    headings = _headings_of(page)
    assert headings == [_flat("第2章 青云宗 (2/3)")], "only the marker-bearing heading is a heading"
    assert _is_repeated_heading(headings[0], headings), "the heading is excused"
    assert _is_repeated_heading("(1/2)", headings), "and so is a pager on a line of its own"
    assert not _is_repeated_heading("这一版是 (3/5) 年的整理本", headings), "a ratio in prose is prose"
    assert not _is_repeated_heading("这一版是 (2024/2025) 年的整理本", headings), "and a year range is"
    assert not _is_repeated_heading("正文里的一行", headings)


def test_a_piece_owes_the_paragraphs_its_page_added_and_not_its_heading():
    """The two halves of the same rule, through the block that decides it: a joined chapter is not
    told it lost the heading every piece repeats, and a chapter that dropped a real paragraph is not
    excused for a ratio in it.
    """

    def page(url: str, mark: str, body: str) -> dict:
        raw = f"<html><body><h1>第2章 {mark}</h1><p>{body}</p></body></html>".encode()
        return {"url": url, "raw_b64": base64.b64encode(raw).decode()}

    first = page("https://a.example/1.html", "(1/2)", "第一段正文内容足够长可以匹配。")
    second = page("https://a.example/1_2.html", "(2/2)", "第二段正文内容也足够长可以匹配。")
    fetch = ReplayFetcher([first, second])
    asked = [first["url"], second["url"]]
    joined = "第2章(1/2)第一段正文内容足够长可以匹配。第二段正文内容也足够长可以匹配。"
    assert _pieces_of(joined, fetch, asked[0], asked) == [{"url": asked[1], "paragraphs": 1, "used": 1, "starts_chapter": False}], (
        "the heading is not prose the chapter owed"
    )
    dropped = "第2章(1/2)第一段正文内容足够长可以匹配。"
    assert _pieces_of(dropped, fetch, asked[0], asked)[0]["used"] == 0, "and the paragraph is still owed"


def _chapter_returning(
    text_paragraphs: list[str],
    *,
    own_heading_at: int | None = None,
    heading_offset: int | Mapping[int, int] = 0,
    joined_with: Sequence[str] = (),
) -> str:
    """Shape A with `chapter()` answering with paragraphs handed to it instead of reading the page.

    `own_heading_at` inserts a heading for the reference there, numbered `ref.number + heading_offset`:
    the battery grades three chapters from this one source, and a heading typed into it can only ever be
    one of theirs. A mapping instead of one offset says which chapter gets which, so one source can be
    off in both directions at once. `joined_with` asks for those urls as well, which is what a chapter
    assembled from several pages does — and a fetch the evidence cannot answer is still a fetch made.
    """
    body = ",\n        ".join(repr(p) for p in text_paragraphs)
    own = ""
    if own_heading_at is not None:
        by_number = isinstance(heading_offset, int)
        table = "{}" if by_number else "{" + ", ".join(f"{n}: {o}" for n, o in sorted(heading_offset.items())) + "}"
        fallback = heading_offset if by_number else 0
        own = (
            f"    said_number = ref.number + {table}.get(ref.number, {fallback})\n"
            f'    prose.insert({own_heading_at}, f"第{{said_number}}章")\n'
        )
    joins = "".join(f"    try:\n        fetch.fetch({url!r})\n    except Exception:\n        pass\n" for url in joined_with)
    return (
        _broken(
            SHAPE_A_SOURCE,
            "        body = extract_blocks(",
            "        return _sliced_chapter(fetch, ref)\n        body = extract_blocks(",
        )
        + """

def _sliced_chapter(fetch, ref):
    from adapters.base import Chapter
    from app.text.html_extract import Block, ExtractedBody

"""
        + joins
        + """    prose = [
        """
        + body
        + """
    ]
"""
        + own
        + """    raw = "".join(f"<p>{p}</p>" for p in prose).encode("utf-8")
    return Chapter(
        number=ref.number,
        title=ref.title,
        kind=ref.kind,
        url=ref.url,
        body=ExtractedBody(blocks=tuple(Block(kind="para", text=p) for p in prose)),
        raw=raw,
        via="http",
    )
"""
    )


TAIL_OF_THE_LAST_CHAPTER = "这一段是上一章的结尾，它本该属于上一章，只是被同一个页面一并带了进来，所以出现在这里。"
THE_NEXT_CHAPTER_STARTS = "这一段是下一章的开头，它本该紧跟在自己那一章的标题之后，却落在了这一章的正文中间。"


def test_a_chapter_that_starts_with_another_chapters_ending_is_a_refusal(evidence_a):
    """A page that is a slice of the book is not a chapter, and the heading inside it says so.

    The prose looks like prose, so only the heading gives it away: what sits above it is the chapter
    before this one's, and the reader gets the wrong boundaries.
    """
    seed = evidence_a["pages"][0]["url"]
    out = grade(
        _chapter_returning([TAIL_OF_THE_LAST_CHAPTER, "第002章 就地落户", THE_NEXT_CHAPTER_STARTS]),
        evidence_a["pages"],
        seed_url=seed,
        site_id="shape_a",
    )
    assert not out["ok"]
    said = [f for f in out["findings"] if f["kind"] == "split" and f["blocking"]]
    assert said and "第002章 就地落户" in said[0]["detail"], out["findings"]


def test_prose_above_the_chapters_own_heading_is_a_refusal(evidence_a):
    """The heading is this chapter's and it is not the first line, so the lines above it are not its.

    The distinction that matters is where the heading sits, not which chapter it names.
    """
    seed = evidence_a["pages"][0]["url"]
    out = grade(
        _chapter_returning([TAIL_OF_THE_LAST_CHAPTER, THE_NEXT_CHAPTER_STARTS], own_heading_at=1),
        evidence_a["pages"],
        seed_url=seed,
        site_id="shape_a",
    )
    said = [f for f in out["findings"] if f["kind"] == "split" and f["blocking"]]
    assert len(said) == 3 and all("above its own heading" in f["detail"] for f in said), out["findings"]


def test_a_heading_twenty_paragraphs_in_is_still_a_boundary(evidence_a):
    """A page cut at a fixed length drops the heading wherever the slice fell, so the whole text is read."""
    seed = evidence_a["pages"][0]["url"]
    out = grade(
        _chapter_returning([TAIL_OF_THE_LAST_CHAPTER] + ["正文段落，长得足够长，不会被当成一个标题。"] * 12, own_heading_at=12),
        evidence_a["pages"],
        seed_url=seed,
        site_id="shape_a",
    )
    assert not out["ok"], out["findings"]
    said = [f for f in out["findings"] if f["kind"] == "split" and f["blocking"]]
    assert len(said) == 3 and all("above its own heading" in f["detail"] for f in said), out["findings"]


def test_a_heading_separated_by_a_colon_is_still_a_heading(evidence_a):
    """`第N章：标题` is how a great many sites write it, and the rule has to see it."""
    seed = evidence_a["pages"][0]["url"]
    out = grade(
        _chapter_returning([TAIL_OF_THE_LAST_CHAPTER, "第002章：就地落户", THE_NEXT_CHAPTER_STARTS]),
        evidence_a["pages"],
        seed_url=seed,
        site_id="shape_a",
    )
    assert any(f["kind"] == "split" and f["blocking"] and "第002章：就地落户" in f["detail"] for f in out["findings"]), out["findings"]


def test_a_joined_chapter_that_kept_one_pieces_heading_is_an_observation(evidence_a):
    """Every piece carries the heading and every adapter is told to strip it; the one it missed is furniture.

    The chapter asked for another page, so it is assembled rather than sliced, and what sits above the
    heading is this chapter's own. A rule that read the whole text and stopped there refused this.
    """
    seed = evidence_a["pages"][0]["url"]
    out = grade(
        _chapter_returning(["正文段落，是这一章自己的内容。"] * 12, own_heading_at=6, joined_with=[f"{seed}?piece=2"]),
        evidence_a["pages"],
        seed_url=seed,
        site_id="shape_a",
    )
    assert any("keeps its own heading" in f["detail"] for f in out["findings"]), out["findings"]
    assert not [f for f in out["findings"] if f["kind"] == "split" and "heading" in f["detail"]], out["findings"]


def test_a_probe_that_contributed_nothing_does_not_make_a_slice_an_assembly(evidence_a):
    """A page the chapter asked for is only a piece of it when some of that page's prose is in the text.

    The probed page sits in the evidence with prose of its own and none of it was kept, so the text is
    one page after all, and the prose above the heading is the chapter before this one's.
    """
    seed = evidence_a["pages"][0]["url"]
    probed = next(p["url"] for p in evidence_a["pages"][1:])
    out = grade(
        _chapter_returning(
            [TAIL_OF_THE_LAST_CHAPTER] + ["正文段落，长得足够长，不会被当成一个标题。"] * 12,
            own_heading_at=12,
            joined_with=[probed],
        ),
        evidence_a["pages"],
        seed_url=seed,
        site_id="shape_a",
    )
    said = [f for f in out["findings"] if f["kind"] == "split" and f["blocking"] and "above its own heading" in f["detail"]]
    assert len(said) == 3, out["findings"]


def test_a_directory_that_numbers_differently_from_the_book_is_an_observation(evidence_a):
    """Every chapter one lower than the book calls it is a numbering quirk, not three wrong boundaries.

    The prose is a whole chapter either way, and parking a novel on it is the refusal this battery is
    careful not to make everywhere else.
    """
    seed = evidence_a["pages"][0]["url"]
    out = grade(
        _chapter_returning([THE_NEXT_CHAPTER_STARTS, TAIL_OF_THE_LAST_CHAPTER], own_heading_at=0, heading_offset=-1),
        evidence_a["pages"],
        seed_url=seed,
        site_id="shape_a",
    )
    neighbours = [f for f in out["findings"] if "opens with the heading of chapter" in f["detail"]]
    assert len(neighbours) == 3, out["findings"]
    assert not [f for f in neighbours if f["blocking"]], out["findings"]


def test_samples_that_disagree_about_which_way_they_are_off_are_refused(evidence_a):
    """One chapter early and another one late is two wrong boundaries, not one directory's numbering.

    The observation above is only safe while every sample agrees. Mixed, the samples cancel nothing and
    the early one stops being excusable.
    """
    seed = evidence_a["pages"][0]["url"]
    out = grade(
        _chapter_returning(
            [THE_NEXT_CHAPTER_STARTS, TAIL_OF_THE_LAST_CHAPTER],
            own_heading_at=0,
            heading_offset={1: 1, 2: -1, 3: 1},
        ),
        evidence_a["pages"],
        seed_url=seed,
        site_id="shape_a",
    )
    said = [
        f for f in out["findings"] if "runs into the chapter after it" in f["detail"] or "opens with the heading of chapter" in f["detail"]
    ]
    assert len(said) == 3, out["findings"]
    assert all(f["blocking"] for f in said), out["findings"]


def test_a_chapter_that_runs_into_the_next_one_is_a_refusal_even_when_every_sample_agrees(evidence_a):
    """A uniform +1 gap is not a numbering quirk: the next chapter's head would sit under this one's number.

    Only a page opening on the chapter before it can be a directory that numbers differently from the
    book; a page running into the next one is a wrong boundary whatever the other samples say.
    """
    seed = evidence_a["pages"][0]["url"]
    out = grade(
        _chapter_returning([THE_NEXT_CHAPTER_STARTS, TAIL_OF_THE_LAST_CHAPTER], own_heading_at=0, heading_offset=1),
        evidence_a["pages"],
        seed_url=seed,
        site_id="shape_a",
    )
    runners = [f for f in out["findings"] if "runs into the chapter after it" in f["detail"]]
    assert len(runners) == 3, out["findings"]
    assert all(f["blocking"] for f in runners), out["findings"]


def test_a_chapter_that_keeps_its_own_heading_is_an_observation(evidence_a):
    """Furniture, not a wrong boundary: the title carries it, and the reader is not mis-served."""
    seed = evidence_a["pages"][0]["url"]
    out = grade(
        _chapter_returning([THE_NEXT_CHAPTER_STARTS, TAIL_OF_THE_LAST_CHAPTER], own_heading_at=0),
        evidence_a["pages"],
        seed_url=seed,
        site_id="shape_a",
    )
    kept = [f for f in out["findings"] if "keeps its own heading" in f["detail"]]
    assert kept and not kept[0]["blocking"], out["findings"]
    assert not [f for f in out["findings"] if f["kind"] == "split" and f["blocking"]], out["findings"]


PROSE_THAT_MENTIONS_A_CHAPTER = "她记得上一章说过第3章的事，可是那本书本身根本没有第三章。"
PROSE_THAT_OPENS_ON_A_LABEL = "第二章讲的是他如何在宗门里一步步立足并最终登上那位冷面妖女的床榻成为一代宗师"


def test_a_sentence_that_mentions_a_chapter_number_is_not_a_heading(evidence_a):
    """The rule reads labels, not prose: a line that is about 第3章 is the chapter talking.

    Two ways a sentence escapes it — it does not open on the label at all, and it opens on one and then
    carries on talking, which only the missing separator between the two says.
    """
    seed = evidence_a["pages"][0]["url"]
    out = grade(
        _chapter_returning([TAIL_OF_THE_LAST_CHAPTER, PROSE_THAT_MENTIONS_A_CHAPTER, PROSE_THAT_OPENS_ON_A_LABEL]),
        evidence_a["pages"],
        seed_url=seed,
        site_id="shape_a",
    )
    assert not [f for f in out["findings"] if f["kind"] == "split" and f["blocking"]], out["findings"]
