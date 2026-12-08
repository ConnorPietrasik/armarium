"""The run-time adapter registry and the app's side of it.

Adapters are no longer files in a repository, so the machinery that accepts them is the security
boundary and the availability boundary at once: it decides what the one internet-facing box is allowed
to execute, and it decides whether a site still has an adapter at all. Both directions get tested here —
what gets refused, and what survives a restart.
"""

from __future__ import annotations

import pytest

from adapters.registry import AdapterRejected, Registry, check_source
from app import adapters_runtime, repo
from app.env import Config

GOOD = """
from adapters.base import Politeness


class adapter:
    site_id = "goodsite"
    adapter_version = "1.0.0"
    hosts = ("good.example",)
    user_agent = "Mozilla/5.0 ArmariumTest/1.0"
    politeness = Politeness(tier="safe")
    transforms = ()
    body_tag = "div"
    body_attrs = (("id", "Content"),)

    def matches(self, url):
        return True

    def probe(self, fetch, url):
        return None

    def chapter(self, fetch, ref):
        return None

    def bulk_links(self, fetch, meta):
        return ()

    def bulk(self, fetch, meta):
        return None

    def bulk_chapters(self, bulk):
        return []
"""


def _mutate(source: str, old: str, new: str) -> str:
    assert old in source
    return source.replace(old, new, 1)


def test_an_adapter_that_wants_its_own_egress_is_refused_by_name():
    """`import socket` is the obvious one; `getattr` is what a model writes when the first is refused."""
    for bad, why in (
        ("import socket\n", "socket"),
        ("import httpx\n", "httpx"),
        ("from urllib.request import urlopen\n", "urllib.request"),
        ("import subprocess\n", "subprocess"),
        ("import pathlib\n", "pathlib"),
        ("from app.db import DB\n", "app.db"),
    ):
        problems = check_source(GOOD + "\n" + bad)
        assert problems and any(why in p for p in problems), f"{why} slipped through: {problems}"


def test_the_indirect_routes_are_refused_too():
    for bad in ("x = eval('1+1')\n", "f = open('/etc/passwd')\n", "cls = adapter.__subclasses__\n"):
        assert check_source(GOOD + "\n" + bad), bad


def test_the_shape_a_real_adapter_needs_is_allowed():
    """The allowed list is not so tight that honest code cannot be written on it: URL joining, the text
    machinery and the contract itself all have to be importable, or every draft fails the same gate."""
    honest = _mutate(
        GOOD,
        "from adapters.base import Politeness",
        "import re\nfrom dataclasses import dataclass\nfrom urllib.parse import urljoin\n\n"
        "from adapters.base import Politeness\nfrom app.text.html_extract import extract_blocks\n"
        "from app.text.split import split_bulk",
    )
    assert check_source(honest) == []


def test_the_registry_refuses_an_adapter_that_does_not_satisfy_the_contract():
    """A missing `bulk_chapters` is not a style problem: the worker calls it on every bulk visit."""
    registry = Registry()
    assert registry.load_text("goodsite", GOOD).site_id == "goodsite"
    assert registry.digests()["goodsite"]

    thin = GOOD.replace("    def bulk_chapters(self, bulk):\n        return []\n", "")
    with pytest.raises(AdapterRejected) as exc:
        registry.load_text("goodsite", thin)
    assert "bulk_chapters" in str(exc.value)
    assert registry.drop("goodsite") is True
    assert "goodsite" not in registry


def test_a_site_id_that_lies_about_itself_is_refused():
    registry = Registry()
    with pytest.raises(AdapterRejected):
        registry.load_text("othersite", GOOD)


def test_an_installed_adapter_survives_a_restart_by_being_written_again(tmp_path):
    """Store -> table -> directory -> registry, and the same path backwards after the process forgets.

    The store is the only durable copy: the directory is rebuilt, the guest's copy is tmpfs. So the
    restart test is not about restarting a machine, it is about whether anything was ever *derived* from
    a single source of truth.
    """
    from app.db import DB
    from app.store import Store

    db = DB.open(tmp_path / "armarium.sqlite3")
    db.init()
    store = Store.open(tmp_path / "store")
    cfg = Config(adapter_dir=str(tmp_path / "adapters"))

    out = adapters_runtime.install(
        db, store, site_id="goodsite", source=GOOD, version="1.0.0", hosts=("good.example",)
    )
    assert out["digest"] and (tmp_path / "store").exists()
    assert repo.active_adapter(db, "goodsite") is not None

    registry = Registry()
    got = adapters_runtime.materialize(db, store, cfg.adapter_dir, registry)
    assert got["loaded"] == ["goodsite"] and got["refused"] == {}
    assert registry["goodsite"].adapter_version == "1.0.0"
    assert (tmp_path / "adapters" / "goodsite.py").read_text(encoding="utf-8") == GOOD

    registry.clear()  # a process restart: nothing loaded, nothing but the store left
    assert adapters_runtime.materialize(db, store, cfg.adapter_dir, registry)["loaded"] == ["goodsite"]

    adapters_runtime.quarantine(db, "goodsite", "reviewer found a mis-parse")
    adapters_runtime.materialize(db, store, cfg.adapter_dir, registry)
    assert "goodsite" not in registry, "a quarantined adapter must stop be runnable in this process"
    assert repo.adapter_rows(db)[0]["state"] == "quarantined"


def test_a_source_that_fails_the_check_never_reaches_the_table(tmp_path):
    """Refusing after the write would leave a row saying a site has an adapter that nothing can load."""
    from app.db import DB
    from app.store import Store

    db = DB.open(tmp_path / "armarium.sqlite3")
    db.init()
    store = Store.open(tmp_path / "store")
    with pytest.raises(AdapterRejected):
        adapters_runtime.install(db, store, site_id="bad", source=GOOD + "\nimport socket\n", version="1.0.0")
    assert repo.adapter_rows(db) == []
    assert adapters_runtime.materialize(db, store, tmp_path / "adapters", Registry())["loaded"] == []


def test_materialize_reports_a_refused_adapter_instead_of_dying(tmp_path):
    """One adapter the loader dislikes must not take the working sites down with it - and must not be
    silently skipped either, or the operator reads 'installed' where the truth is 'refused'."""
    from app.db import DB
    from app.store import Store

    db = DB.open(tmp_path / "armarium.sqlite3")
    db.init()
    store = Store.open(tmp_path / "store")
    adapters_runtime.install(db, store, site_id="goodsite", source=GOOD, version="1.0.0")
    broken = GOOD.replace("    def bulk(self, fetch, meta):", "    def bulk(self, fetch, meta): broken(")
    row_id = repo.record_adapter(
        db, "brokensite", "1.0.0", diff_path=store.put_text("adapters", 0, broken, ext="py")[1]
    )
    out = adapters_runtime.materialize(db, store, tmp_path / "adapters", Registry())
    assert out["loaded"] == ["goodsite"]
    assert "brokensite" in out["refused"], f"row {row_id}: refused silently"
