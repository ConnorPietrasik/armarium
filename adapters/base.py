"""Site adapter contract — "the extension made for that particular site".

One module per site under adapters/. Adapters are pure parsing over bytes someone
else fetched: they never open a socket. The scraper VM injects the Fetcher (plain
HTTP through the guest proxy, or the per-site browser profile), which keeps three
properties true:

* the app container can import adapters for the extractor tests and never holds a
  route to the internet,
* quarantine is structural — an adapter is *executed* only in the VM as a slot uid,
* adapter code is untrusted-input code and cannot smuggle network access into a
  component that is supposed to have none.

Adapters are versioned and read-only: the id+version is stored on every chapter
revision, so a chapter is always re-derivable and a bad adapter is pinnable.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Protocol

from app.text.html_extract import ExtractedBody
from app.text.normalize import Step
from app.text.split import BulkDoc

Via = Literal["http", "browser", "bulk"]


class FetchError(RuntimeError):
    def __init__(self, url: str, status: int | None, detail: str = "") -> None:
        super().__init__(f"{status or 'ERR'} {url} {detail}".strip())
        self.url, self.status, self.detail = url, status, detail


class Blocked(FetchError):
    """403/429/captcha/timeout — the politeness state machine backs off on this."""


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
    """Injected by the caller (scraper VM). browser=True means "drive the per-site
    chromium profile for this URL"."""

    def fetch(self, url: str, *, headers: dict[str, str] | None = None, browser: bool = False) -> Fetched: ...


@dataclass(frozen=True)
class Politeness:
    """Per-domain pacing. This is the ONE thing that looks like a limit and is not a
    setting to edit around: it protects the home server's residential IP, which is the
    same IP as every other self-hosted service here."""

    tier: str = "safe"
    min_interval_s: int = 60
    max_interval_s: int = 180
    jitter_s: int = 15
    first_n: int = 20  # first N chapters of a never-before-used domain
    first_n_multiplier: float = 2.0
    in_flight: int = 1
    backoff_s: tuple[int, ...] = (60, 300, 1800, 21600, 86400)
    block_after_backoff: bool = True  # after the last step the novel goes 'blocked'

    def interval(self, chapter_ordinal: int, domain_seen_before: bool) -> tuple[int, int]:
        """(min, max) seconds before the next request to this domain."""
        lo, hi = self.min_interval_s, self.max_interval_s
        if not domain_seen_before and chapter_ordinal <= self.first_n:
            lo, hi = int(lo * self.first_n_multiplier), int(hi * self.first_n_multiplier)
        return lo, hi


TIERS: dict[str, Politeness] = {
    "safe": Politeness(),
    "normal": Politeness(tier="normal", min_interval_s=30, max_interval_s=90),
    "aggressive": Politeness(tier="aggressive", min_interval_s=10, max_interval_s=25),
}


@dataclass(frozen=True)
class NovelMeta:
    source_url: str
    title: str | None = None
    author: str | None = None
    synopsis: str | None = None
    tags: tuple[str, ...] = ()
    status: str | None = None  # 已完结 / 连载中 / ...
    size_hint: str | None = None
    cover_url: str | None = None
    extra: dict = field(default_factory=dict)

    @property
    def complete(self) -> bool:
        return self.status in ("已完结", "完结", "completed", "finished")


@dataclass(frozen=True)
class ChapterRef:
    """One entry in the site's own chapter list, in reading order."""

    url: str
    number: int | None
    title: str
    kind: str = "chapter"  # chapter | extra | front | back | volume | synopsis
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
    def extras(self) -> list[ChapterRef]:
        return [c for c in self.chapters if c.number is None and c.kind != "synopsis"]

    @property
    def synopsis_ref(self) -> ChapterRef | None:
        return next((c for c in self.chapters if c.kind == "synopsis"), None)


class Adapter(Protocol):
    site_id: str
    adapter_version: str
    # One "site" is several hosts (text host, download hosts, cover host, mirrors).
    hosts: tuple[str, ...]
    user_agent: str
    needs_browser: bool = False
    politeness: Politeness
    transforms: tuple[Step, ...] = ()
    # The body container, declared rather than buried in code: fixtures and the doctor
    # check the site's shape without reading the adapter.
    body_tag: str
    body_attrs: tuple[tuple[str, str], ...]

    def matches(self, url: str) -> bool: ...
    def probe(self, fetch: Fetcher, url: str) -> ProbeResult: ...
    def chapter(self, fetch: Fetcher, ref: ChapterRef) -> Chapter: ...
    def bulk(self, fetch: Fetcher, meta: NovelMeta) -> BulkDownload | None: ...


def host_of(url: str) -> str:
    """The host a URL points at, without the port and without the credentials.

    `hostname`, not the authority: a site answering on :8080 is the same site to pace, to allowlist and
    to route to. With the port left in the string, `matches()` returned false for every URL served on a
    non-standard port — a lab, a mirror, a site behind a forwarded port — and the failure read as an
    adapter that did not know its own site rather than a helper that had taken the URL too literally.
    """
    from urllib.parse import urlparse

    return (urlparse(url or "").hostname or "").lower()


def cross_check(probe: ProbeResult, bulk: BulkDownload) -> list[str]:
    """Bulk split vs the site's own index list. A mismatch is an integrity signal
    (truncated/edited/differently-watermarked file), never something to average away."""
    problems: list[str] = []
    idx = [(c.number, c.title) for c in probe.numbered]
    got = [(c.number, c.title) for c in bulk.doc.chapters if c.number is not None]
    if len(idx) != len(got):
        problems.append(f"count: index {len(idx)} vs bulk {len(got)}")
    if [n for n, _ in idx] != [n for n, _ in got]:
        problems.append("chapter numbers differ between index and bulk")
    title_mismatch = [
        n for (n, a), (m, b) in zip(idx, got, strict=False) if a.strip() != b.strip() and n == m
    ]
    if title_mismatch:
        problems.append(f"titles differ at chapters {title_mismatch[:8]}")
    if bulk.doc.unparsed_headings:
        problems.append(f"unparsed headings: {bulk.doc.unparsed_headings[:5]}")
    return problems
