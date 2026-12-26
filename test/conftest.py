from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

if not os.environ.get("ARMARIUM_LIVE"):
    _inherited = sorted(k for k in os.environ if k.startswith("ARMARIUM_"))
    if _inherited:
        for _name in _inherited:
            del os.environ[_name]
        print(
            f"conftest: dropped {len(_inherited)} ARMARIUM_* variable(s) inherited from the shell "
            f"({', '.join(_inherited[:4])}{' …' if len(_inherited) > 4 else ''}) — offline tests must "
            "not read a developer's .env"
        )

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from adapters.examples import shape_a, shape_b, shape_c  # noqa: E402
from app import repo  # noqa: E402
from app.db import DB, DEFAULT_SETTINGS  # noqa: E402
from app.fetch import HttpFetcher  # noqa: E402
from app.guest.agent import REGISTRY  # noqa: E402
from app.llm import LLM, Provider  # noqa: E402
from app.store import Store  # noqa: E402
from app.text.normalize import word_count  # noqa: E402
from test.mocks.llm_server import MOCK_KEY, MockRouter  # noqa: E402
from test.mocks.site_server import BOOK_ID, MockSite  # noqa: E402
from test.mocks.synthetic_site import chapter_titles, pilot_like  # noqa: E402

CHAPTER_ONE_TITLE = chapter_titles(61, "shape-a|titles")[0].split(" ", 1)[1]


@pytest.fixture(scope="session", autouse=True)
def reference_adapters_installed():
    """Install the reference adapters the way the app installs any adapter: source through the gate."""
    REGISTRY.clear()
    for module in (shape_a, shape_b, shape_c):
        REGISTRY.load_text(module.SITE_ID, Path(module.__file__).read_text(encoding="utf-8"))
    yield
    REGISTRY.clear()


@pytest.fixture(autouse=True)
def no_leftover_guest_refusals():
    """The app remembers a digest the guest refused for the life of the process, so one test's refusal
    is not the next test's reason to skip a push.
    """
    from app import adapters_runtime

    adapters_runtime.clear_refusals()
    yield
    adapters_runtime.clear_refusals()


@pytest.fixture(scope="session", autouse=True)
def dark_period_off():
    """Pin the quiet window off for the whole suite, and let a test turn it back on by setting it.

    The dark period is on by default and it is wall-clock: with it live, every test that scrapes a
    mock site fails for a reason that has nothing to do with what any of them are testing.
    """
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(DEFAULT_SETTINGS, "quiet_window", {"enabled": False})
        yield


@pytest.fixture
def site() -> MockSite:
    with MockSite() as s:
        yield s


@pytest.fixture
def router() -> MockRouter:
    with MockRouter() as r:
        yield r


@pytest.fixture
def db(tmp_path, router) -> DB:
    """A database whose provider points at the local mock router.

    The seeded default is a real host, and the worker's model gate asks `/models` before
    every agent claim: an offline test must never ask a real router, so the fixture swaps
    the default for the one that lives here. A test that exercises the provider sets its
    own, and its key.
    """
    handle = DB.open(tmp_path / "armarium.sqlite3")
    provider = json.loads(json.dumps(DEFAULT_SETTINGS["provider"]))
    provider["providers"]["default"].update({"base_url": router.base_url, "model": "radiance"})
    handle.set_setting("provider", provider)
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
            "retries": 1,
        }
    )
    client = LLM(provider)
    yield client
    client.close()


@pytest.fixture
def novel(db) -> int:
    return repo.create_novel(db, "https://shape-a.example/read/27965/", title="例书", author="示例作者")


@pytest.fixture
def chapter(db, store, novel) -> tuple[int, int]:
    """A novel + one extracted chapter (chapter 1), as ingest would leave it."""
    from app.text.html_extract import extract_blocks

    site = pilot_like(book_id=BOOK_ID)
    html = site.paths[site.sample]
    body = extract_blocks(html.decode("utf-8"), tag="span", attrs=(("id", "Content"),))
    text = body.markdown()
    chapter_id, _ = repo.upsert_chapter(db, novel, number=1, title=CHAPTER_ONE_TITLE, url="https://shape-a.example/read/27965/2.html")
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
    repo.set_current_revision(db, chapter_id, rev, content_hash=digest, word_count=word_count(text))
    repo.set_chapter_state(db, chapter_id, "extracted")
    return novel, chapter_id
