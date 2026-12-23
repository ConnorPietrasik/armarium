from __future__ import annotations

import time

import pytest

from adapters.base import BulkLink, ChapterRef, NovelMeta, ProbeResult
from adapters.examples import shape_a
from app.fetch import HttpFetcher
from app.pacing import Pacer
from app.scrape_contract import PROBE_CACHE_TTL_S, cache_probe, probe_from_dict, probe_to_dict, prune_probe_cache, run_scrape


def _probe(**meta_extra) -> ProbeResult:
    return ProbeResult(
        meta=NovelMeta(
            source_url="https://x.example/read/1/",
            title="T",
            author="A",
            status="已完结",
            tags=("a", "b"),
            extra={"download_url": "https://x.example/dl", "book_id": "1"},
            **meta_extra,
        ),
        chapters=(
            ChapterRef(url="https://x.example/read/1/2.html", number=1, title="One", kind="chapter", marker="m"),
            ChapterRef(url="https://x.example/read/1/3.html", number=2, title="Two", kind="chapter"),
        ),
        bulk_links=(BulkLink(url="https://dl.example/x.txt", host="dl.example", note="landing"),),
        warnings=("heads up",),
    )


def test_round_trip_keeps_extra_warnings_and_completion():
    back = probe_from_dict(probe_to_dict(_probe(), fetched_at=100.0), now=101.0)
    assert back is not None
    assert back.meta.extra == {"download_url": "https://x.example/dl", "book_id": "1"}
    assert back.warnings == ("heads up",)
    assert back.meta.complete is True
    assert back.meta.tags == ("a", "b")
    assert back.chapters == _probe().chapters
    assert back.bulk_links == _probe().bulk_links


def test_round_trip_with_no_warnings_or_bulk_links():
    pr = ProbeResult(meta=NovelMeta(source_url="https://x.example/read/1/"), chapters=())
    back = probe_from_dict(probe_to_dict(pr, fetched_at=100.0), now=101.0)
    assert back is not None and back.chapters == () and back.bulk_links == () and back.warnings == ()


def test_probe_to_dict_tolerates_none_collections():
    pr = ProbeResult(meta=NovelMeta(source_url="https://x.example/read/1/", tags=None), chapters=None, bulk_links=None, warnings=None)
    data = probe_to_dict(pr, fetched_at=100.0)
    assert data["meta"]["tags"] == [] and data["chapters"] == [] and data["bulk_links"] == [] and data["warnings"] == []
    back = probe_from_dict(data, now=101.0)
    assert back is not None and back.chapters == () and back.bulk_links == () and back.warnings == () and back.meta.tags == ()


def test_probe_to_dict_drops_non_json_extra_values():
    # One unserialisable value must not poison the whole cache file: the good entries survive,
    # the bad ones are dropped, and the result round-trips through JSON.
    import json

    pr = ProbeResult(
        meta=NovelMeta(
            source_url="https://x.example/read/1/",
            extra={"good": "yes", "nested": {"n": [1, 2.5, True, None]}, "set": {1, 2}, "nan": float("nan"), "obj": object(), 1: "x"},
        ),
        chapters=(),
    )
    data = probe_to_dict(pr, fetched_at=100.0)
    assert data["meta"]["extra"] == {"good": "yes", "nested": {"n": [1, 2.5, True, None]}}
    json.dumps(data)
    back = probe_from_dict(data, now=101.0)
    assert back is not None and back.meta.extra == data["meta"]["extra"]


def test_probe_to_dict_skips_chapter_entries_without_a_url():
    pr = ProbeResult(
        meta=NovelMeta(source_url="https://x.example/read/1/"),
        chapters=(_probe().chapters[0], object()),
        bulk_links=(object(),),
    )
    data = probe_to_dict(pr, fetched_at=100.0)
    assert [c["url"] for c in data["chapters"]] == [_probe().chapters[0].url]
    assert data["bulk_links"] == []


def test_cache_probe_takes_the_callers_lock():
    from types import SimpleNamespace

    class RecordingLock:
        def __init__(self) -> None:
            self.enters = 0
            self.exits = 0

        def __enter__(self):
            self.enters += 1
            return self

        def __exit__(self, *exc):
            self.exits += 1
            return False

    adapter = SimpleNamespace(site_id="x", adapter_version="1")
    cache: dict = {}
    lock = RecordingLock()
    cache_probe(cache, adapter, "https://x.example/", _probe(), lock=lock)
    assert (lock.enters, lock.exits) == (1, 1), "the write happens under the caller's lock"
    assert cache, "the probe was stored"
    cache_probe(cache, adapter, "https://x.example/", ProbeResult(meta=None, chapters=()), lock=lock)
    assert (lock.enters, lock.exits) == (2, 2), "a failed store still releases the lock"


def test_cache_probe_never_fails_the_probe():
    from types import SimpleNamespace

    adapter = SimpleNamespace(site_id="x", adapter_version="1")
    cache: dict = {}
    cache_probe(cache, adapter, "https://x.example/", ProbeResult(meta=None, chapters=()))
    assert cache == {}, "an unserialisable probe stores nothing, and does not raise"
    cache_probe(cache, adapter, "https://x.example/", _probe())
    assert probe_from_dict(next(iter(cache.values())), now=time.time() + 1) is not None


def _entry(fetched_at: float, **over) -> dict:
    entry = {
        "fetched_at": fetched_at,
        "meta": {"source_url": "https://x.example/", "tags": [], "extra": {}},
        "chapters": [],
        "bulk_links": [],
        "warnings": [],
    }
    entry.update(over)
    return entry


def test_prune_probe_cache_drops_expired_and_corrupt_entries():
    cache = {
        "fresh": _entry(100.0),
        "expired": _entry(100.0),
        "corrupt": _entry(100.0, chapters="nope"),
        "not-a-dict": "nope",
    }
    assert prune_probe_cache(cache, now=100.0 + PROBE_CACHE_TTL_S + 1) == {}
    assert prune_probe_cache(cache, now=101.0) == {"fresh": cache["fresh"], "expired": cache["expired"]}


def test_expired_and_undated_entries_are_misses():
    old = probe_to_dict(_probe(), fetched_at=100.0)
    assert probe_from_dict(old, now=100.0 + PROBE_CACHE_TTL_S + 1) is None
    undated = probe_to_dict(_probe(), fetched_at=100.0)
    del undated["fetched_at"]
    assert probe_from_dict(undated, now=101.0) is None
    assert probe_from_dict(probe_to_dict(_probe(), fetched_at=100.0), now=100.0 + PROBE_CACHE_TTL_S) is not None


@pytest.mark.parametrize("fetched_at", [float("nan"), float("inf"), float("-inf"), 102.0])
def test_non_finite_and_future_timestamps_are_misses(fetched_at):
    # A NaN/inf or future timestamp would never expire, so it must not count as fresh.
    assert probe_from_dict(probe_to_dict(_probe(), fetched_at=fetched_at), now=101.0) is None


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update(chapters="nope"),
        lambda d: d.update(bulk_links="nope"),
        lambda d: d["meta"].update(tags="ab"),  # a string is not a list of tags
        lambda d: d["meta"].update(extra="nope"),
        lambda d: d.update(warnings="nope"),
        lambda d: d.update(chapters=[{"number": 1}]),  # chapter without a url
        lambda d: d["meta"].update(source_url=None),  # not a string: a miss, not "None"
        lambda d: d["meta"].update(source_url=123),
        lambda d: d["meta"].update(title=123),
        lambda d: d["meta"].update(tags=["a", 1]),
        lambda d: d["meta"].update(extra={1: "x"}),
        lambda d: d["meta"].update(extra={"set": {1, 2}}),
        lambda d: d["meta"].update(extra={"nan": float("nan")}),
        lambda d: d["meta"].update(extra={"nested": {1: "x"}}),
        lambda d: d.update(warnings=["ok", 1]),
        lambda d: d.update(chapters=[{"url": "https://x/1", "number": "one"}]),
        lambda d: d.update(chapters=[{"url": "https://x/1", "number": True}]),
        lambda d: d.update(chapters=[{"url": "https://x/1", "number": 1, "title": 5}]),
        lambda d: d.update(chapters=["nope"]),
        lambda d: d.update(bulk_links=[{"url": 5}]),
        lambda d: d.update(bulk_links=[{"url": "https://x/dl", "host": 5}]),
    ],
)
def test_corrupt_entries_are_misses_not_crashes(mutate):
    data = probe_to_dict(_probe(), fetched_at=100.0)
    mutate(data)
    assert probe_from_dict(data, now=101.0) is None


class FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def _run(site, cache, chapters):
    clock = FakeClock()
    pace = Pacer(clock=clock)
    with HttpFetcher() as fetch:
        return run_scrape(
            shape_a.ShapeAAdapter(),
            fetch,
            {"url": site.url("/read/27965/2.html"), "mode": "chapter", "chapters": chapters, "novel_id": 1},
            pacer=pace,
            sleep=clock.advance,
            probe_cache=cache,
        )


def _toc_count(site) -> int:
    return sum(1 for r in site.requests if r["path"].split("?", 1)[0] == "/read/27965/")


def test_run_scrape_hits_the_cache_and_refreshes_on_expiry(site):
    cache: dict = {}
    first = _run(site, cache, [1, 2])
    assert [c["number"] for c in first["chapters"]] == [1, 2]
    assert _toc_count(site) == 1 and cache, "the first visit probed and cached"
    second = _run(site, cache, [3, 4])
    assert [c["number"] for c in second["chapters"]] == [3, 4]
    assert _toc_count(site) == 1, "the second visit used the cached chapter list"
    for entry in cache.values():
        entry["fetched_at"] = time.time() - PROBE_CACHE_TTL_S - 1
    third = _run(site, cache, [5])
    assert [c["number"] for c in third["chapters"]] == [5]
    assert _toc_count(site) == 2, "an expired cache entry re-probes"
