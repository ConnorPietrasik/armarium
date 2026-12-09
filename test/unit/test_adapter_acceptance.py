"""The acceptance battery a drafted adapter has to pass before anyone believes it.

An adapter is now written by a model, so the pipeline needs a step that is not a model: something that
*runs* the draft over the pages it was written from and says what came out. These tests are the proof
that the battery is both satisfiable (the two reference adapters pass it, one per shape) and not
decorative (a draft that leaves markup in the prose, invents URLs, or paces itself at zero is refused).

The distinction the battery has to keep, and that most of these tests are about: a check can only
block on what it actually saw. A four-page evidence set from a 291-page book is not the adapter's
failure, and a gate that blocks on it would reject every correct adapter for the shape it happens to
be written against.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest

from adapters.base import Fetched

# Imported and *used* below: `adapters/examples` is what the drafting agent is shown, and this file runs
# the same modules as text through the acceptance battery. If the two ever disagree, the directory is
# lying about what is shipped.
from adapters.examples.shape_a import ShapeAAdapter
from app import guest_evidence
from app.fetch import HttpFetcher
from app.pacing import Pacer
from app.scrape_contract import accept_adapter, collect_evidence
from test.mocks.synthetic_site import paginated_like

BOOK = "27965"
SEED_A_PATH = f"/read/{BOOK}/2.html"
# Read as text, not imported: the acceptance battery is handed *source*, exactly as a drafted
# adapter is, and loading these through the registry is part of what is being tested.
EXAMPLES = Path(__file__).resolve().parents[2] / "adapters" / "examples"
SHAPE_A_SOURCE = (EXAMPLES / "shape_a.py").read_text(encoding="utf-8")
SHAPE_B_SOURCE = (EXAMPLES / "shape_b.py").read_text(encoding="utf-8")
ORIGIN = "https://shape-b.example"
STEM = "19_b/bkbsP"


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
    """Re-label the evidence with the shape's own host, bytes untouched.

    The mock serves shape A on 127.0.0.1, and an adapter that correctly refuses to claim localhost is
    not broken — the harness's address is. The battery's routing check is about a *draft* reaching the
    wrong site, so the pages arrive here under the host the reference adapter actually declares.
    """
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
    assert all(
        f"/read/{BOOK}/" in u or p["outside"] for p, u in zip(evidence_a["pages"], urls, strict=True)
    ), f"pages from another book, unlabelled: {urls}"
    assert any(p["outside"] for p in evidence_a["pages"]), "the download landing page is part of the story"
    assert all(p["text"] and p["status"] == 200 for p in evidence_a["pages"])
    assert evidence_a["failures"] == []


def test_evidence_counts_requests_and_honours_the_pace(site):
    """The bound is on requests, because requests are what the site feels — and the pace still applies
    while an agent is being handed its evidence, or drafting would be the hole in the politeness story."""
    pace = Pacer()
    with HttpFetcher() as fetch:
        slept: list[float] = []
        first = collect_evidence(fetch, site.url(SEED_A_PATH), limit=4, pacer=pace, sleep=slept.append)
        assert len(first["pages"]) <= 4
        host = "127.0.0.1"
        recorded = pace.to_dict().get(host) or {}
        assert int(recorded.get("requests") or 0) == len(first["pages"]), "one request per page, recorded"
        # a second pass over the same host is not free: the pacer has a schedule now
        second = collect_evidence(fetch, site.url(SEED_A_PATH), limit=2, pacer=pace, sleep=slept.append)
        assert slept, "the second pass waited for the tier's interval instead of hammering"
        assert second["pages"], "waiting is not failing"


def test_a_big_page_is_truncated_and_says_so(site):
    with HttpFetcher() as fetch:
        out = collect_evidence(fetch, site.url(SEED_A_PATH), limit=2, sleep=lambda _s: None)
        for page in out["pages"]:
            assert isinstance(page["truncated"], bool)
            assert page["chars"] == len(page["text"])


def test_the_shape_a_reference_adapter_passes(evidence_a):
    """The battery must be satisfiable by the good case, or it is not a gate, it is a wall."""
    out = accept_adapter(
        SHAPE_A_SOURCE, evidence_a["pages"], seed_url=evidence_a["pages"][0]["url"], site_id="shape_a"
    )
    blocking = [f for f in out["findings"] if f["blocking"]]
    assert out["ok"], blocking
    assert out["loaded"] and out["site_id"] == "shape_a"
    # Run as a module and run as text have to be the same adapter, selector for selector.
    assert ShapeAAdapter.site_id == out["site_id"]
    assert out["probe"]["title"], out["findings"]
    assert len(out["samples"]) == 3, out["findings"]
    for sample in out["samples"]:
        assert sample["chars"] > 200 and sample["blocks"] > 10, sample["title"]
        assert "<" not in sample["text"]
    assert out["evidence"] >= 4 and out["fetched"] >= 4


def test_the_shape_b_reference_adapter_passes():
    """One shape passing proves nothing: shape B has no list, no file, and its chrome is inside the
    prose element, which is exactly where a check that only looks for tags would miss it."""
    pages = {f"{ORIGIN}{path}": raw for path, raw in paginated_like(book_id=STEM, pages=40).paths.items()}
    fetch = DictFetcher(pages)
    seed = f"{ORIGIN}/gl/{STEM}.html"
    evidence = collect_evidence(fetch, seed, limit=6, sleep=lambda _s: None)
    assert len(evidence["pages"]) >= 3, evidence
    out = accept_adapter(SHAPE_B_SOURCE, evidence["pages"], seed_url=seed, site_id="shape_b")
    blocking = [f for f in out["findings"] if f["blocking"]]
    assert out["ok"], blocking
    assert out["bulk"] == "none offered"
    assert all("http" not in s["text"].lower() for s in out["samples"]), "page furniture in the prose"


def _broken(source: str, old: str, new: str) -> str:
    assert old in source, old
    return source.replace(old, new, 1)


def test_markup_left_in_the_prose_is_a_refusal(evidence_a):
    seed = evidence_a["pages"][0]["url"]
    # "just return the text of the page": a model writes this when it has not found the container, and
    # what comes out is the chapter plus the navigation plus the scripts, which reads fine and is wrong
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
    out = accept_adapter(source, evidence_a["pages"], seed_url=seed, site_id="shape_a")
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
    out = accept_adapter(
        source, pages, seed_url="https://shape-a.example/read/27965/2.html", site_id="shape_a"
    )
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
    out = accept_adapter(
        source, evidence_a["pages"], seed_url=evidence_a["pages"][0]["url"], site_id="shape_a"
    )
    assert out["ok"], [f for f in out["findings"] if f["blocking"]]
    assert any(f["kind"] == "invented_urls" and not f["blocking"] for f in out["findings"])


def test_an_unsafe_draft_is_refused_before_it_is_loaded(evidence_a):
    out = accept_adapter(
        SHAPE_A_SOURCE + "\nimport socket\n",
        evidence_a["pages"],
        seed_url=evidence_a["pages"][0]["url"],
        site_id="shape_a",
    )
    assert not out["ok"] and not out["loaded"]
    assert out["findings"][0]["kind"] == "unsafe", out["findings"]


def test_politeness_is_declared_not_assumed(evidence_a):
    """An adapter that fetches as fast as it can is the one thing this system exists to avoid, and the
    tier is a field the model can set to anything, so it is checked like a field and not trusted."""
    seed = evidence_a["pages"][0]["url"]
    for broken, why in (
        (_broken(SHAPE_A_SOURCE, 'Politeness(tier="safe")', 'Politeness(tier="zoom")'), "politeness"),
        (
            _broken(SHAPE_A_SOURCE, 'Politeness(tier="safe")', 'Politeness(tier="safe", min_interval_s=0)'),
            "politeness",
        ),
        (_broken(SHAPE_A_SOURCE, "needs_browser = False", "needs_browser = True"), "browser"),
    ):
        out = accept_adapter(broken, evidence_a["pages"], seed_url=seed, site_id="shape_a")
        assert not out["ok"], why
        assert any(f["kind"] == why and f["blocking"] for f in out["findings"]), (why, out["findings"])


def test_an_adapter_that_finds_no_novel_is_refused(evidence_a):
    """The commonest bad draft is not a crash: it is an adapter that returns an empty list and a title
    of None, and every later stage would agree that the book is simply short."""
    seed = evidence_a["pages"][0]["url"]
    gutted = _broken(
        SHAPE_A_SOURCE,
        "        return ProbeResult(meta, tuple(chapters), bulk_links, tuple(warnings))",
        "        return ProbeResult(meta, (), bulk_links, tuple(warnings))",
    )
    out = accept_adapter(gutted, evidence_a["pages"], seed_url=seed, site_id="shape_a")
    assert not out["ok"]
    assert any(f["kind"] == "identity" for f in out["findings"]), out["findings"]


def test_the_isolated_check_says_exactly_what_the_in_process_one_says(evidence_a):
    """The default runs a draft in a child process; this is the proof that it is the *same* check.

    `run_check` isolates by default now, because what it executes is machine-generated source and the
    process that would otherwise execute it is the app, holding the edge credential, the machine token
    and the model key. A sandbox nobody compared to the thing it replaced is exactly the kind of change
    that quietly grades every draft as a hang for a week. So: same bytes, same seed, both modes, one
    answer — including the *refusal* answer, because a child that could only reproduce a pass would
    prove nothing about the findings the pipeline reads.
    """
    seed = evidence_a["pages"][0]["url"]
    good = guest_evidence.run_check(SHAPE_A_SOURCE, evidence_a["pages"], url=seed, site_id="shape_a")
    assert good["ok"], good["findings"]
    assert good == guest_evidence.run_check(
        SHAPE_A_SOURCE, evidence_a["pages"], url=seed, site_id="shape_a", isolated=False
    ), "the two modes disagree about a passing draft"

    gutted = _broken(
        SHAPE_A_SOURCE,
        "        return ProbeResult(meta, tuple(chapters), bulk_links, tuple(warnings))",
        "        return ProbeResult(meta, (), bulk_links, tuple(warnings))",
    )
    bad = guest_evidence.run_check(gutted, evidence_a["pages"], url=seed, site_id="shape_a")
    assert not bad["ok"] and any(f["blocking"] for f in bad["findings"]), bad
    assert bad == guest_evidence.run_check(
        gutted, evidence_a["pages"], url=seed, site_id="shape_a", isolated=False
    ), f"the two modes disagree about a failing draft: {bad['findings']}"


def test_a_draft_that_loops_is_answered_in_both_modes(evidence_a):
    """The bound is the other half of why this is safe to run at all, so it has to survive isolation."""
    looping = SHAPE_A_SOURCE.replace(
        "    def matches(self, url: str) -> bool:",
        "    def matches(self, url: str) -> bool:\n        _spin = [i * 3 for i in range(120_000_000)]\n"
        "        del _spin\n",
        1,
    )
    for isolated in (True, False):
        out = guest_evidence.run_check(
            looping,
            evidence_a["pages"],
            url=evidence_a["pages"][0]["url"],
            site_id="shape_a",
            timeout_s=2.0,
            isolated=isolated,
        )
        assert not out["ok"] and any(f["kind"] == "hang" for f in out["findings"]), (isolated, out)


def test_the_check_child_is_handed_none_of_the_app_secrets(monkeypatch):
    """The child's environment is the whole point of the subprocess, so it is tested as a control.

    Asserted on the values and not only the names: an env built by copying `os.environ` and deleting a
    few keys would pass a name check the first time somebody adds a secret, and the thing being kept out
    of the room is a credential, not a spelling.
    """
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
    assert env.get("PYTHONPATH"), (
        "the child cannot import the contract without it, and then every check hangs"
    )
