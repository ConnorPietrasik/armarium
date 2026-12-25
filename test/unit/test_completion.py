"""Completion: the site's own status words decide it, and both ends read them through one matcher."""

from __future__ import annotations

from dataclasses import replace

import pytest

from adapters.base import Fetched, NovelMeta
from adapters.examples import shape_a, shape_b, shape_c
from app import jobs, repo
from app.completion import completion
from app.ingest import ScrapePayload
from app.ingest import apply as ingest_apply
from app.worker import Worker
from test.mocks.synthetic_site import SyntheticSite, paginated_like, pilot_like, split_like

COMPLETIONS = ("已完结", "完结", "完本", "已完成", "已完结（校对）", "完結", "已完結", "大结局", "大結局", "全本", "completed", "Finished")
NEGATIONS = (
    "未完结",
    "尚未完结",
    "未完結",
    "沒完結",
    "没有完结",
    "不是完结",
    "不曾完本",
    "连载中（未完结）",
    "unfinished",
    "not completed",
    "not yet finished",
    "not a completed book",
    "has not been completed",
    "not-finished",
    "non-completed",
)
# The other way round: a status that says the book is running settles it, so a stray flag cannot freeze a serial.
ONGOING = ("连载中", "连载", "更新中", "Ongoing", "in progress", "incomplete", "Incomplete")
# 完成 on its own is not a completion word, so 未完成 has nothing for a negation to read against.
SILENT = (None, "", "   ", "未完成", "暂停", "更新至第 12 章", "Hiatus")
# A mention with no negation to read is taken at face value: a false complete costs the
# operator a mark-incomplete, a false incomplete polls for ever.
AMBIGUOUS = ("yet to be completed", "距离大结局还有3章")


def _meta(status: str | None) -> NovelMeta:
    return NovelMeta(source_url="https://x.example/read/1/", status=status)


class _Pages:
    """What the guest injects: generated pages, by URL."""

    def __init__(self, pages: dict[str, bytes]):
        self.pages = pages

    def fetch(self, url: str, **_kwargs: object) -> Fetched:
        return Fetched(url=url, status=200, body=self.pages[url], via="http")


def _with_marker(site: SyntheticSite, path: str, marker: str) -> SyntheticSite:
    """The generated pages with the book's completion marker in the blurb, where shape_c reads it."""
    raw = site.paths[path].replace(b'<div class="intro">', f'<div class="intro">{marker}'.encode(), 1)
    assert raw != site.paths[path], f"{path} carries no intro to mark"
    return replace(site, paths={**site.paths, path: raw})


# Each reference adapter over its own generated pages, the completion marker already in shape_a's og
# tag and shape_b's title and injected into shape_c's blurb.
MARKED_BOOKS = (
    (shape_a.ShapeAAdapter(), pilot_like(), "https://shape-a.example", "/read/27965/2.html"),
    (shape_b.ShapeBAdapter(), paginated_like(), "https://shape-b.example", "/gl/19_b/bkbsP_2.html"),
    (shape_c.ShapeCAdapter(), _with_marker(split_like(), "/4820913/dir", "完本"), "https://shape-c.example", "/4820913/dir"),
)


@pytest.mark.parametrize("status", COMPLETIONS)
def test_a_completion_word_marks_the_book_done(status):
    assert completion(status) is True
    assert _meta(status).complete is True
    assert repo.is_completed(status, _meta(status).complete) == 1


@pytest.mark.parametrize("status", NEGATIONS)
def test_a_negated_completion_word_does_not(status):
    """Marking a serial done would stop the polls that are the only way to learn it has new chapters."""
    assert completion(status) is False
    assert repo.is_completed(status, None) == 0
    assert repo.is_completed(status, _meta(status).complete) == 0


@pytest.mark.parametrize("status", ONGOING)
def test_a_status_that_says_the_book_is_running_settles_it_too(status):
    assert completion(status) is False
    assert _meta(status).complete is False
    assert repo.is_completed(status, True) == 0, "a stray flag must not freeze a serial"


@pytest.mark.parametrize("status", SILENT)
def test_a_status_that_says_nothing_leaves_completion_unasserted(status):
    assert completion(status) is None
    assert _meta(status).complete is None
    assert repo.is_completed(status, None) is None


@pytest.mark.parametrize("status", AMBIGUOUS)
def test_a_status_read_as_complete_rather_than_left_polled_for_ever(status):
    assert completion(status) is True
    assert _meta(status).complete is True


@pytest.mark.parametrize("adapter,site,origin,path", MARKED_BOOKS, ids=lambda v: getattr(v, "site_id", ""))
def test_a_reference_adapter_writes_a_status_the_app_reads_back(adapter, site, origin, path):
    """What the two ends have to agree on is the status the adapter writes, not the regex it reads."""
    probe = adapter.probe(_Pages({f"{origin}{p}": raw for p, raw in site.paths.items()}), f"{origin}{path}")
    assert probe.meta.status, f"{adapter.site_id} wrote no status for a book its own matcher marks complete"
    assert completion(probe.meta.status) is True, f"{adapter.site_id} writes {probe.meta.status!r}, which the app does not read"


def test_the_status_settles_it_and_the_flag_answers_a_status_that_says_nothing():
    assert repo.is_completed("完本", False) == 1
    assert repo.is_completed("暂停", True) == 1
    assert repo.is_completed("暂停", False) == 0
    assert repo.is_completed(None, True) == 1
    assert repo.is_completed(None, False) == 0
    assert repo.is_completed("暂停", None) is None, "neither signal: nothing to store"


def _ingest(db, store, status: str | None) -> int:
    """Ingest a novel the way the guest sends one: the status verbatim, `complete` read off it."""
    novel_id = repo.create_novel(db, "https://shape-c.example/book/1/", title="一本书")
    ingest_apply(
        db,
        store,
        ScrapePayload(
            novel_id=novel_id,
            meta={"title": "一本书", "status": status, "complete": _meta(status).complete},
            chapters=[{"number": 1, "title": "第1章", "url": "u1", "text": "山野之间，一个人慢慢走着。" * 12}],
        ),
    )
    return novel_id


def _poll_is_due(db, novel_id: int) -> bool:
    """Whether the queue would poll this novel now, from a state where a poll could be considered."""
    db.write("update novels set state = 'up-to-date', last_poll = 0 where id = ?", (novel_id,))
    return novel_id in {int(r["id"]) for r in jobs.poll_due(db, ts=10**10)}


@pytest.mark.parametrize("status", ("完本", "已完成", "已完结（校对）", "大结局", "全本", "距离大结局还有3章"))
def test_a_novel_the_site_marks_complete_is_scraped_once_and_never_polled_again(db, store, status):
    novel_id = _ingest(db, store, status)
    assert repo.get_novel(db, novel_id)["complete"] == 1, f"{status} is a completion the site asserts"
    assert not _poll_is_due(db, novel_id)


@pytest.mark.parametrize("status", ("未完结", "没有完结", "连载", "连载中", "incomplete", "Ongoing"))
def test_an_ongoing_serial_is_still_polled(db, store, status):
    novel_id = _ingest(db, store, status)
    assert repo.get_novel(db, novel_id)["complete"] == 0
    assert _poll_is_due(db, novel_id)


def test_a_completion_with_no_status_to_read_it_from_still_marks_the_book(db, store):
    """A probe that found the book finished but no status word sends `complete` and nothing else."""
    novel_id = repo.create_novel(db, "https://shape-c.example/book/2/", title="一本书")
    ingest_apply(
        db,
        store,
        ScrapePayload(
            novel_id=novel_id,
            meta={"title": "一本书", "status": None, "complete": True},
            chapters=[{"number": 1, "title": "第1章", "url": "u1", "text": "山野之间，一个人慢慢走着。" * 12}],
        ),
    )
    assert repo.get_novel(db, novel_id)["complete"] == 1
    assert not _poll_is_due(db, novel_id)


def test_a_probe_that_says_nothing_neither_marks_nor_unmarks(db, store):
    """A later probe carrying neither a status nor a flag must leave the stored verdict alone:
    un-marking would put the polls of a finished book back.
    """
    novel_id = _ingest(db, store, "完本")
    ingest_apply(db, store, ScrapePayload(novel_id=novel_id, meta={"title": "一本书"}, chapters=[]))
    row = repo.get_novel(db, novel_id)
    assert (row["status"], row["complete"]) == ("完本", 1)
    assert not _poll_is_due(db, novel_id)


class _OneProbe:
    def __init__(self, probe):
        self._probe = probe

    def healthz(self):
        return {}

    def probe(self, url):
        return self._probe


def test_a_serial_that_finishes_between_polls_is_marked_and_left_alone(db, store):
    """A poll is the only moment a serial's status is read again, so a 完本 arriving there has to land."""
    novel_id = repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书")
    repo.set_novel_meta(db, novel_id, status="连载中")
    db.write("update novels set state = 'up-to-date' where id = ?", (novel_id,))
    db.set_setting("site_request_gap_s", 0)
    probe = {"status": "完本", "complete": _meta("完本").complete, "chapters": []}
    worker = Worker(db=db, store=store, vm=_OneProbe(probe), purpose="scrape")
    out = worker.handle_poll(jobs.Job(1, "poll", novel_id, None, {}))
    assert out["ok"] and "no new chapters" in out["status"]
    row = repo.get_novel(db, novel_id)
    assert (row["status"], row["complete"]) == ("完本", 1)
    assert not _poll_is_due(db, novel_id)
