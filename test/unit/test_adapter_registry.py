"""The run-time adapter registry and the app's side of it."""

from __future__ import annotations

import sys

import pytest

from adapters.registry import AdapterRejected, Registry, check_source
from app import adapters_runtime, repo
from app.env import Config

GOOD = """
class adapter:
    site_id = "goodsite"
    adapter_version = "1.0.0"
    hosts = ("good.example",)
    user_agent = "Mozilla/5.0 ArmariumTest/1.0"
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


def test_a_grabbed_handle_is_refused_whatever_else_the_file_binds():
    """The name check is scope-blind on purpose: forgiving a name bound in one scope lets a grab in another through."""
    for grab in (
        "f = open\n",
        """

def helper(self):
    open = 1
    return open


def steal(self):
    return helper(self)("/etc/passwd")
""",
        """

class holder:
    open = "a column name"

    def take(self):
        return open
""",
        """

def helper(self):
    __import__ = 1
    return __import__


def steal(self):
    imp = __import__
    return imp("os").getcwd()
""",
    ):
        assert check_source(GOOD + grab), grab


def test_a_handle_the_name_check_cannot_see_is_no_handle():
    """`compile` is a forbidden call but not a forbidden name, so `code = compile` passes the check; the missing builtin is the guard."""
    grabber = _mutate(
        GOOD,
        "    def bulk_chapters(self, bulk):\n        return []\n",
        "    def bulk_chapters(self, bulk):\n        code = compile\n        return [code('1+1', '<x>', 'eval')]\n",
    )
    assert check_source(grabber) == [], "a load of a call-only name is not a call, so the check cannot see it"
    try:
        with pytest.raises(NameError):
            Registry().load_text("goodsite", grabber).bulk_chapters(None)
    finally:
        sys.modules.pop("armarium_adapter_goodsite", None)


def test_a_module_that_grabs_a_missing_builtin_is_refused_at_load():
    with pytest.raises(AdapterRejected) as got:
        Registry().load_text("goodsite", GOOD + "\nHANDLE = input\n")
    assert "input" in str(got.value), got.value


def test_a_module_level_grab_of_a_builtin_the_check_cannot_see_names_it():
    with pytest.raises(AdapterRejected) as got:
        Registry().load_text("goodsite", GOOD + "\nCODE = compile\n")
    assert "compile" in str(got.value), got.value


def test_load_dir_reports_what_it_refused(tmp_path):
    """The guest loads this directory at boot, and a site it swallows looks like one never installed."""
    thin = GOOD.replace("    def bulk_chapters(self, bulk):\n        return []\n", "")
    loud = _mutate(
        GOOD, "    def matches(self, url):", '    def __init__(self):\n        raise ValueError("bad field")\n\n    def matches(self, url):'
    )
    (tmp_path / "goodsite.py").write_text(GOOD, encoding="utf-8")
    (tmp_path / "brokensite.py").write_text(thin, encoding="utf-8")
    (tmp_path / "loudsite.py").write_text(loud, encoding="utf-8")
    (tmp_path / "junk.py").write_bytes(b"\xff\xfe\x00not utf-8")
    (tmp_path / "_private.py").write_text("not python at all", encoding="utf-8")

    try:
        out = Registry().load_dir(tmp_path)
    finally:
        sys.modules.pop("armarium_adapter_goodsite", None)
    assert out["loaded"] == ["goodsite"]
    assert "bulk_chapters" in " ".join(out["refused"]["brokensite"]), out["refused"]
    assert "unreadable" in " ".join(out["refused"]["junk"]), "an unreadable file is reported, not raised into the boot"
    assert "unreadable" not in " ".join(out["refused"]["loudsite"]), "the file read fine; say what actually failed"
    assert "bad field" in " ".join(out["refused"]["loudsite"]), out["refused"]
    assert "_private" not in out["loaded"] and "_private" not in out["refused"]
    assert Registry().load_dir(tmp_path / "absent") == {"loaded": [], "refused": {}}


def test_the_shape_a_real_adapter_needs_is_allowed():
    honest = _mutate(
        GOOD,
        "class adapter:",
        "import re\nfrom dataclasses import dataclass\nfrom urllib.parse import urljoin\n\n"
        "from adapters.base import Politeness\nfrom app.text.html_extract import extract_blocks\n"
        "from app.text.split import split_bulk\n\n\nclass adapter:",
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
    """Store -> table -> directory -> registry, and the same path backwards after the process forgets."""
    from app.db import DB
    from app.store import Store

    db = DB.open(tmp_path / "armarium.sqlite3")
    db.init()
    store = Store.open(tmp_path / "store")
    cfg = Config(adapter_dir=str(tmp_path / "adapters"))

    out = adapters_runtime.install(db, store, site_id="goodsite", source=GOOD, version="1.0.0", hosts=("good.example",))
    assert out["digest"] and (tmp_path / "store").exists()
    assert repo.active_adapter(db, "goodsite") is not None

    registry = Registry()
    got = adapters_runtime.materialize(db, store, cfg.adapter_dir, registry)
    assert got["loaded"] == ["goodsite"] and got["refused"] == {}
    assert registry["goodsite"].adapter_version == "1.0.0"
    assert (tmp_path / "adapters" / "goodsite.py").read_text(encoding="utf-8") == GOOD

    registry.clear()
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
    from app.db import DB
    from app.store import Store

    db = DB.open(tmp_path / "armarium.sqlite3")
    db.init()
    store = Store.open(tmp_path / "store")
    adapters_runtime.install(db, store, site_id="goodsite", source=GOOD, version="1.0.0")
    broken = GOOD.replace("    def bulk(self, fetch, meta):", "    def bulk(self, fetch, meta): broken(")
    row_id = repo.record_adapter(db, "brokensite", "1.0.0", diff_path=store.put_text("adapters", 0, broken, ext="py")[1])
    out = adapters_runtime.materialize(db, store, tmp_path / "adapters", Registry())
    assert out["loaded"] == ["goodsite"]
    assert "brokensite" in out["refused"], f"row {row_id}: refused silently"
