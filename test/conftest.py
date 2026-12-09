"""Shared fixtures. Everything here is offline: fixtures + mocks, no network, no VM,
no model, no server. `pytest` must pass on a laptop with the cable unplugged.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

# Rule 18, as an executable: **a test must never see a developer's `.env`.** The defence used to be that
# the app loads `.env` from its *working directory* and the subprocess tests run with a `cwd` outside the
# checkout — which held until `make test` grew a loader that `export`s the repo's own `.env` into the
# suite's environment, and put an edge key, a store prefix, a router and a VM address into the
# environment of tests written to assume there were none. So the offline suite starts by removing every
# `ARMARIUM_*` name it was handed: a test that only passes because of a value in somebody's `.env` now
# fails here, on their machine, instead of passing there and failing on the clone.
#
# `make test-live` (which sets `ARMARIUM_LIVE=1`) is the one suite that reads the deployment's own
# configuration — `test/live/live_provider.py` needs `ARMARIUM_DB` to find the provider row at all — so it
# keeps what it was given, and prints where its router came from.
if not os.environ.get("ARMARIUM_LIVE"):
    _inherited = sorted(k for k in os.environ if k.startswith("ARMARIUM_"))
    if _inherited:
        for _name in _inherited:
            del os.environ[_name]
        print(
            f"conftest: dropped {len(_inherited)} ARMARIUM_* variable(s) inherited from the shell "
            f"({', '.join(_inherited[:4])}{' …' if len(_inherited) > 4 else ''}) — offline tests must "
            "not read a developer's .env (AGENTS rule 18)"
        )

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from adapters.examples import shape_a, shape_b  # noqa: E402
from adapters.registry import REGISTRY  # noqa: E402
from app import repo  # noqa: E402
from app.db import DB  # noqa: E402
from app.fetch import HttpFetcher  # noqa: E402
from app.llm import LLM, Provider  # noqa: E402
from app.store import Store  # noqa: E402
from test.mocks.llm_server import MOCK_KEY, MockRouter  # noqa: E402
from test.mocks.site_server import BOOK_ID, MockSite  # noqa: E402
from test.mocks.synthetic_site import chapter_titles, pilot_like  # noqa: E402

#: the chapter-1 title the generated site serves, minus the 第N章 marker
CHAPTER_ONE_TITLE = chapter_titles(61, "shape-a|titles")[0].split(" ", 1)[1]


@pytest.fixture(scope="session", autouse=True)
def reference_adapters_installed():
    """Install the two reference adapters into the run-time registry for the whole session.

    Nothing in the repository is an adapter any more: they are built per site at run time, stored as
    objects and pointed at by the `adapters` table. A test suite that needs "a site is installed" says
    so to the registry, which is the same call the app makes when it materialises a stored adapter - so
    the registry is exercised by every integration test rather than discovered on first use.
    """
    REGISTRY.clear()
    REGISTRY.register_class(shape_a.ShapeAAdapter, "shape_a")
    REGISTRY.register_class(shape_b.ShapeBAdapter, "shape_b")
    yield
    REGISTRY.clear()


@pytest.fixture
def site() -> MockSite:
    with MockSite() as s:
        yield s


@pytest.fixture
def router() -> MockRouter:
    with MockRouter() as r:
        yield r


@pytest.fixture
def db(tmp_path) -> DB:
    handle = DB.open(tmp_path / "armarium.sqlite3")
    yield handle
    handle.close()


@pytest.fixture
def store(tmp_path) -> Store:
    return Store.open(tmp_path / "store")


@pytest.fixture
def adapter() -> shape_a.ShapeAAdapter:
    return shape_a.ShapeAAdapter()


@pytest.fixture
def fetcher() -> HttpFetcher:
    with HttpFetcher() as f:
        yield f


@pytest.fixture
def llm(router, monkeypatch) -> LLM:
    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", MOCK_KEY)
    provider = Provider.from_settings(
        {
            "base_url": router.base_url,
            "model": "radiance",
            "api_key_env": "ARMARIUM_LLM_API_KEY",
            "retries": 1,
        }
    )
    client = LLM(provider)
    yield client
    client.close()


@pytest.fixture
def novel(db) -> int:
    return repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书", author="示例作者")


def chapter_fixture_text() -> str:
    """The committed pilot chapter, extracted (same code path as a live fetch)."""
    from app.text.html_extract import extract_blocks

    html = pilot_like(book_id=BOOK_ID).text(pilot_like(book_id=BOOK_ID).sample)
    body = extract_blocks(html, tag="span", attrs=(("id", "Content"),))
    return body.markdown()


@pytest.fixture
def chapter(db, store, novel) -> tuple[int, int]:
    """A novel + one extracted chapter (chapter 1), as ingest would leave it."""
    from app.text.html_extract import extract_blocks

    site = pilot_like(book_id=BOOK_ID)
    html = site.paths[site.sample]
    body = extract_blocks(html.decode("utf-8"), tag="span", attrs=(("id", "Content"),))
    text = body.markdown()
    chapter_id, _ = repo.upsert_chapter(
        db, novel, number=1, title=CHAPTER_ONE_TITLE, url="https://shape-a.example/read/27965/2.html"
    )
    _, raw_path = store.put_raw(novel, html)
    digest, text_path = store.put_text("txt", novel, text)
    rev = repo.add_revision(
        db,
        chapter_id,
        raw_html_path=raw_path,
        extracted_text_path=text_path,
        content_hash=digest,
        fetch_metadata={"adapter": "shape_a@1.0.0"},
        adapter_version="1.0.0",
    )
    repo.set_current_revision(db, chapter_id, rev, content_hash=digest, word_count=len(text))
    repo.set_chapter_state(db, chapter_id, "extracted")
    return novel, chapter_id


def book_url(site: MockSite, n: int = 2) -> str:
    return site.url(f"/read/{BOOK_ID}/{n}.html")
