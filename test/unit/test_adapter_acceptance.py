"""The acceptance battery a drafted adapter has to pass before anyone believes it."""

from __future__ import annotations

import base64
import inspect
import json
from pathlib import Path

import pytest

from adapters.base import Fetched
from adapters.examples.shape_a import ShapeAAdapter
from app import guest_evidence
from app.fetch import HttpFetcher
from app.pacing import Pacer
from app.scrape_contract import accept_adapter, collect_evidence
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
    looping = SHAPE_A_SOURCE.replace(
        "    def matches(self, url: str) -> bool:",
        "    def matches(self, url: str) -> bool:\n        _spin = [i * 3 for i in range(120_000_000)]\n        del _spin\n",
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
