"""Site adapter contract — "the extension made for that particular site"."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Protocol
from urllib.parse import urlparse

from app.completion import completion
from app.text.html_extract import ExtractedBody
from app.text.normalize import Step
from app.text.split import BulkDoc

Via = Literal["http", "browser", "bulk"]


class FetchError(RuntimeError):
    def __init__(self, url: str, status: int | None, detail: str = "") -> None:
        super().__init__(f"{status or 'ERR'} {url} {detail}".strip())
        self.url, self.status, self.detail = url, status, detail


class Blocked(FetchError):
    """403/429/captcha/timeout — the site refusing us; the novel is marked blocked on this."""


@dataclass(frozen=True)
class Fetched:
    url: str
    status: int
    body: bytes
    headers: dict[str, str] = field(default_factory=dict)
    via: Via = "http"

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", "replace")


class Fetcher(Protocol):
    """Injected by the caller (scraper VM). `browser=None` means "whatever this site needs"; `False` means bytes, not a DOM."""

    def fetch(self, url: str, *, headers: dict[str, str] | None = None, browser: bool | None = None) -> Fetched: ...
    def bytes_only(self) -> Fetcher:
        """This fetcher, never rendering."""
        ...


# What an unmeasured fetch is assumed to weigh. A chapter loop measures its own after the
# first page, so this only ever stands in for a domain the pacer has never sized.
NOMINAL_WORDS = 3_000

# The gap is most of the reading time: a reader finishes a chapter, then fetches the next.
# Above the floor, the share and the band together draw every gap between half and one and a
# fifth of the reading time — never a skim, never a coffee break. The throughput cost is the point: a
# visit is an hour of reading, and `scrape_visit_budget_s` is what ends it.
WAIT_SHARE = 0.8


@dataclass(frozen=True)
class Politeness:
    """The pace: how long a reader takes over a chapter, and how unevenly that is spaced."""

    wpm: int = 300
    spread: float = 0.45
    band_low: float = 0.625
    band_high: float = 1.5
    floor_s: int = 30

    def reading_s(self, words: int | None = None) -> float:
        """How long a reader takes over `words`.

        None is a site the pacer has never weighed, and a chapter is what a site is for, so that is
        the assumption. 0 is a page that weighed nothing a reader would read — a chapter list — and
        for those the floor is the right wait.
        """
        if words is None:
            words = NOMINAL_WORDS
        return max(0, int(words)) * 60.0 / self.wpm

    def gap_s(self, words: int | None = None) -> float:
        """The middle of the next wait: the reading time of what was just fetched, scaled.

        `spread` is the log-normal sigma the pacer draws around it, inside `band_low`/`band_high`
        times this number. The skew is the point — most gaps land near here and a few run long,
        which is what a reader's spacing looks like, and a tight band round the same average is
        itself the tell. The band is what keeps the draw inside half to one and a fifth of a
        reading time, so no gap is a skim and none swallows a whole visit on its own.
        """
        return max(self.floor_s, self.reading_s(words) * WAIT_SHARE)


PACE = Politeness()


@dataclass(frozen=True)
class NovelMeta:
    source_url: str
    title: str | None = None
    author: str | None = None
    synopsis: str | None = None
    tags: tuple[str, ...] = ()
    status: str | None = None
    size_hint: str | None = None
    cover_url: str | None = None
    extra: dict = field(default_factory=dict)

    @property
    def complete(self) -> bool | None:
        """The app's own matcher over `status`; None when the status says nothing."""
        return completion(self.status)


@dataclass(frozen=True)
class ChapterRef:
    """One entry in the site's own chapter list, in reading order."""

    url: str
    number: int | None
    title: str
    kind: str = "chapter"
    marker: str | None = None


@dataclass(frozen=True)
class Chapter:
    number: int | None
    title: str
    kind: str
    url: str
    body: ExtractedBody
    raw: bytes
    via: Via
    metadata: dict = field(default_factory=dict)

    @property
    def text(self) -> str:
        return self.body.markdown()


@dataclass(frozen=True)
class BulkLink:
    url: str
    host: str
    note: str = ""


@dataclass(frozen=True)
class BulkDownload:
    links_tried: tuple[str, ...]
    url: str
    raw: bytes
    doc: BulkDoc
    metadata: dict = field(default_factory=dict)

    @property
    def numbers(self) -> list[int]:
        return self.doc.numbers


@dataclass(frozen=True)
class ProbeResult:
    meta: NovelMeta
    chapters: tuple[ChapterRef, ...]
    bulk_links: tuple[BulkLink, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def numbered(self) -> list[ChapterRef]:
        return [c for c in self.chapters if c.number is not None]

    @property
    def synopsis_ref(self) -> ChapterRef | None:
        return next((c for c in self.chapters if c.kind == "synopsis"), None)


class Adapter(Protocol):
    site_id: str
    adapter_version: str
    hosts: tuple[str, ...]
    needs_browser: bool = False
    transforms: tuple[Step, ...]
    body_tag: str
    body_attrs: tuple[tuple[str, str], ...]

    def matches(self, url: str) -> bool: ...
    def probe(self, fetch: Fetcher, url: str) -> ProbeResult: ...
    def chapter(self, fetch: Fetcher, ref: ChapterRef) -> Chapter: ...
    def bulk_links(self, fetch: Fetcher, meta: NovelMeta) -> tuple[BulkLink, ...]: ...
    def bulk(self, fetch: Fetcher, meta: NovelMeta) -> BulkDownload | None: ...
    def bulk_chapters(self, bulk: BulkDownload) -> list[Chapter]: ...


def host_of(url: str) -> str:
    """The host a URL points at, without the port and without the credentials."""
    return (urlparse(url or "").hostname or "").lower()


def cross_check(probe: ProbeResult, bulk: BulkDownload) -> list[str]:
    problems: list[str] = []
    idx = [(c.number, c.title) for c in probe.numbered]
    got = [(c.number, c.title) for c in bulk.doc.chapters if c.number is not None]
    if len(idx) != len(got):
        problems.append(f"count: index {len(idx)} vs bulk {len(got)}")
    if [n for n, _ in idx] != [n for n, _ in got]:
        problems.append("chapter numbers differ between index and bulk")
    title_mismatch = [n for (n, a), (m, b) in zip(idx, got, strict=False) if a.strip() != b.strip() and n == m]
    if title_mismatch:
        problems.append(f"titles differ at chapters {title_mismatch[:8]}")
    if bulk.doc.unparsed_headings:
        problems.append(f"unparsed headings: {bulk.doc.unparsed_headings[:5]}")
    return problems
