"""The run-time adapter registry and the app's side of it."""

from __future__ import annotations

import importlib
import os
import sys
from dataclasses import MISSING, fields
from pathlib import Path
from unittest import mock

import pytest

from adapters.registry import (
    SITE_ID_MAX,
    AdapterRejected,
    ExecDenied,
    Registry,
    check_source,
    contract_from_source,
    declared,
    valid_site_id,
)
from app import adapters_runtime, repo, scrape_contract
from app.env import Config
from app.vm_client import VMError

REPO = Path(__file__).resolve().parents[2]

GOOD = """
class adapter:
    site_id = "goodsite"
    adapter_version = "1.0.0"
    hosts = ("good.example",)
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


def guest_registry() -> Registry:
    """A registry that executes, which is the guest's and the guest's alone.

    These tests are about what the guest loads and refuses, so they say so out loud. A plain
    `Registry()` refuses everything — see `test_a_registry_that_cannot_execute_refuses_every_draft`.
    """
    return Registry(executes=True)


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


def test_a_draft_that_only_compiles_because_python_is_lenient_is_refused():
    r"""A regex quoted in a docstring: fine today with a warning, a SyntaxError on the next Python.

    The module would stop importing on the upgrade that makes the warning an error, long after anyone
    read it, so it is refused where a round can still fix it.
    """
    quoted = GOOD + '\n"""the fix was re.sub(r"(?:\\s|x)+$", ...) below."""\n'
    problems = check_source(quoted)
    # Not CPython's wording for the warning: it rewrites that sentence between releases, and the point
    # is whether the lint reads the warning at all. GOOD carries nothing else, so a problem has to be one.
    assert problems and problems[0].startswith("compiles only with a warning") and "(line " in problems[0], problems

    raw = GOOD + '\nr"""the fix was re.sub(r"(?:\\s|x)+$", ...) below."""\n'
    assert check_source(raw) == [], "a raw docstring is the fix, and it has to stay allowed"


def test_every_lenient_line_is_reported_and_so_is_everything_else():
    """One round of redrafting answers every problem, not one per line and not one per lint.

    `app.adapters_runtime._source_problems` promises the drafter both lints at once, and a module with
    an escape on each of three lines costs a round each if only the first is named.
    """
    both = 'A = "a\\d"\nB = "b\\s"\nimport socket\n' + GOOD
    problems = check_source(both)
    assert sum("compiles only with a warning" in p for p in problems) == 2, problems
    assert any("socket" in p for p in problems), problems

    # The two other doors read the same tree, so they have to agree about when it cannot be read.
    assert contract_from_source(both) == []
    assert declared(both) == {}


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
            guest_registry().load_text("goodsite", grabber).bulk_chapters(None)
    finally:
        sys.modules.pop("armarium_adapter_goodsite", None)


def test_a_module_that_grabs_a_missing_builtin_is_refused_at_load():
    with pytest.raises(AdapterRejected) as got:
        guest_registry().load_text("goodsite", GOOD + "\nHANDLE = input\n")
    assert "input" in str(got.value), got.value


def test_a_module_level_grab_of_a_builtin_the_check_cannot_see_names_it():
    with pytest.raises(AdapterRejected) as got:
        guest_registry().load_text("goodsite", GOOD + "\nCODE = compile\n")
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
        out = guest_registry().load_dir(tmp_path)
    finally:
        sys.modules.pop("armarium_adapter_goodsite", None)
    assert out["loaded"] == ["goodsite"]
    assert "bulk_chapters" in " ".join(out["refused"]["brokensite"]), out["refused"]
    assert "unreadable" in " ".join(out["refused"]["junk"]), "an unreadable file is reported, not raised into the boot"
    assert "unreadable" not in " ".join(out["refused"]["loudsite"]), "the file read fine; say what actually failed"
    assert "bad field" in " ".join(out["refused"]["loudsite"]), out["refused"]
    assert "_private" not in out["loaded"] and "_private" not in out["refused"]
    assert guest_registry().load_dir(tmp_path / "absent") == {"loaded": [], "refused": {}}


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
    registry = guest_registry()
    assert registry.load_text("goodsite", GOOD).site_id == "goodsite"
    assert registry.digests()["goodsite"]

    thin = GOOD.replace("    def bulk_chapters(self, bulk):\n        return []\n", "")
    with pytest.raises(AdapterRejected) as exc:
        registry.load_text("goodsite", thin)
    assert "bulk_chapters" in str(exc.value)
    assert registry.drop("goodsite") is True
    assert "goodsite" not in registry


def test_an_adapter_bound_to_an_instance_says_so_rather_than_raising_typeerror():
    """`ADAPTER = Site()` answers every contract question and then cannot be built.

    The TypeError came out of the caller and read as "the check itself failed", so the drafter was told
    nothing about what it had written.
    """
    registry = guest_registry()
    for binding in ("ADAPTER = SiteAdapter()\n", "adapter: object = SiteAdapter()\n", "adapter = ADAPTER = SiteAdapter()\n"):
        instance = GOOD.replace("class adapter:", "class SiteAdapter:") + "\n" + binding
        assert "class adapter" not in instance, "the class has to stop answering to `adapter`, or it wins the lookup"
        assert any("bind the class itself" in p for p in contract_from_source(instance)), (
            f"the app's static door passed {binding!r}, and it is the door a human goes through"
        )
        with pytest.raises(AdapterRejected) as exc:
            registry.load_text("goodsite", instance)
        assert "bind the class itself" in str(exc.value), exc.value
        assert "goodsite" not in registry


def test_a_module_that_binds_adapter_to_none_still_loads_its_class():
    """`adapter = None` is not a binding: the loader reads it as unbound and falls back to the class.

    The static door used to refuse it as bound to something other than the class, which the guest would
    have accepted — a refusal the install gate must not make on the guest's behalf.
    """
    registry = guest_registry()
    source = GOOD.replace("class adapter:", "class SiteAdapter:") + "\nadapter = None\n"
    assert contract_from_source(source) == []
    adapter = registry.load_text("goodsite", source)
    assert adapter.site_id == "goodsite"
    assert "goodsite" in registry


def test_a_site_id_that_lies_about_itself_is_refused():
    registry = guest_registry()
    with pytest.raises(AdapterRejected):
        registry.load_text("othersite", GOOD)


def test_an_installed_adapter_survives_a_restart_by_being_written_again(tmp_path):
    """Store -> table -> directory, and the same path backwards after the process forgets.

    What the app writes is the guest's file layout, not something this process runs: the file is the
    durable part.
    """
    from app.db import DB
    from app.store import Store

    db = DB.open(tmp_path / "armarium.sqlite3")
    db.init()
    store = Store.open(tmp_path / "store")
    cfg = Config(adapter_dir=str(tmp_path / "adapters"))

    out = adapters_runtime.install(db, store, site_id="goodsite", source=GOOD, version="1.0.0", hosts=("good.example",))
    assert out["digest"] and (tmp_path / "store").exists()
    assert repo.active_adapter(db, "goodsite") is not None

    got = adapters_runtime.materialize(db, store, cfg.adapter_dir)
    assert got["written"] == ["goodsite"] and got["refused"] == {}
    assert (tmp_path / "adapters" / "goodsite.py").read_text(encoding="utf-8") == GOOD

    # A second process that knows nothing: the file is what carries the adapter across the restart.
    assert adapters_runtime.materialize(db, store, cfg.adapter_dir)["written"] == ["goodsite"]

    adapters_runtime.quarantine(db, "goodsite", "reviewer found a mis-parse")
    assert adapters_runtime.materialize(db, store, cfg.adapter_dir)["written"] == [], (
        "a quarantined adapter must stop being written out for the guest to pick up"
    )
    assert repo.adapter_rows(db)[0]["state"] == "quarantined"


def test_replacing_an_adapter_takes_the_old_object_with_it(tmp_path):
    """A source declares the site it is for, so once the row moves the old object is nobody's."""
    from app.db import DB
    from app.store import Store

    db = DB.open(tmp_path / "armarium.sqlite3")
    db.init()
    store = Store.open(tmp_path / "store")
    first = adapters_runtime.install(db, store, site_id="goodsite", source=GOOD, version="1.0.0")
    second = adapters_runtime.install(db, store, site_id="goodsite", source=GOOD + "\n# 1.0.1\n", version="1.0.1")
    assert not Path(first["path"]).exists(), "the version the site no longer has is gone"
    assert Path(second["path"]).is_file()

    again = adapters_runtime.install(db, store, site_id="goodsite", source=GOOD + "\n# 1.0.1\n", version="1.0.1")
    assert again["path"] == second["path"] and Path(second["path"]).is_file(), "the same source is one object"

    adapters_runtime.quarantine(db, "goodsite", "out of service, not deleted")
    assert Path(second["path"]).is_file(), "a quarantined adapter stays readable"


def test_replacing_one_site_leaves_the_object_a_second_site_row_still_points_at(tmp_path):
    """The store is content-addressed, and one site's new version must not delete the object another row holds."""
    from app.db import DB
    from app.store import Store

    db = DB.open(tmp_path / "armarium.sqlite3")
    db.init()
    store = Store.open(tmp_path / "store")
    first = adapters_runtime.install(db, store, site_id="goodsite", source=GOOD, version="1.0.0")
    # A draft may only name its own site, so the twin is the same shape re-declared — a different object.
    twin_source = GOOD.replace('site_id = "goodsite"', 'site_id = "othersite"', 1)
    twin = adapters_runtime.install(db, store, site_id="othersite", source=twin_source, version="1.0.0")
    assert first["path"] != twin["path"]
    adapters_runtime.install(db, store, site_id="goodsite", source=GOOD + "\n# 1.0.1\n", version="1.0.1")
    assert Path(twin["path"]).is_file(), "the object another row still points at stays"
    out = adapters_runtime.materialize(db, store, tmp_path / "adapters", write=False)
    assert sorted(out["written"]) == ["goodsite", "othersite"], out


def test_a_row_pointing_at_nothing_does_not_take_the_other_adapters_down(tmp_path):
    from app.db import DB
    from app.store import Store

    db = DB.open(tmp_path / "armarium.sqlite3")
    db.init()
    store = Store.open(tmp_path / "store")
    adapters_runtime.install(db, store, site_id="goodsite", source=GOOD, version="1.0.0")
    db.write(
        "insert into adapters(site_id, adapter_version, created_at, diff_path) values(?,?,?,?)",
        ("danglingsite", "1.0.0", 1.0, str(tmp_path / "nowhere.py")),
    )
    out = adapters_runtime.materialize(db, store, tmp_path / "adapters", write=False)
    assert out["written"] == ["goodsite"], out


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
    assert adapters_runtime.materialize(db, store, tmp_path / "adapters")["written"] == []


def test_materialize_reports_a_refused_adapter_instead_of_dying(tmp_path):
    from app.db import DB
    from app.store import Store

    db = DB.open(tmp_path / "armarium.sqlite3")
    db.init()
    store = Store.open(tmp_path / "store")
    adapters_runtime.install(db, store, site_id="goodsite", source=GOOD, version="1.0.0")
    broken = GOOD.replace("    def bulk(self, fetch, meta):", "    def bulk(self, fetch, meta): broken(")
    row_id, _ = repo.record_adapter(db, "brokensite", "1.0.0", diff_path=store.put_text("adapters", 0, broken, ext="py")[1])
    # Valid syntax, missing a method the worker calls on every bulk visit: the guest would refuse it,
    # so the doctor must not call it healthy.
    incomplete = GOOD.replace("    def bulk_chapters(self, bulk):\n        return []\n", "")
    assert incomplete != GOOD
    row_id2, _ = repo.record_adapter(db, "incompletesite", "1.0.0", diff_path=store.put_text("adapters", 0, incomplete, ext="py")[1])
    out = adapters_runtime.materialize(db, store, tmp_path / "adapters")
    assert out["written"] == ["goodsite"]
    assert "brokensite" in out["refused"], f"row {row_id}: refused silently"
    assert "incompletesite" in out["refused"], f"row {row_id2}: an incomplete adapter passed the source checks"


def test_the_contract_lint_never_refuses_source_the_guest_would_load(tmp_path):
    """The lint runs as a hard gate at install, so its blind spots have to point the safe way.

    `hasattr` and `callable(getattr(...))` cannot tell a `def` from a lambda bound to the same name, and
    an AST can: a lint that read only `def` would refuse a draft the guest loads and the reviewer has
    already accepted, after the expensive half of the pipeline is spent.
    """
    from app.db import DB
    from app.store import Store

    lam = GOOD.replace("    def matches(self, url):\n        return True\n", "    matches = lambda self, url: True\n")
    assert lam != GOOD
    assert contract_from_source(lam) == [], "the lint invented a missing method"
    assert guest_registry().load_text("goodsite", lam).site_id == "goodsite", "and the guest takes it"

    db = DB.open(tmp_path / "armarium.sqlite3")
    db.init()
    store = Store.open(tmp_path / "store")
    assert adapters_runtime.install(db, store, site_id="goodsite", source=lam, version="1.0.0")["site_id"] == "goodsite"


def test_the_contract_lint_has_no_opinion_about_a_decorated_class():
    """A decorator can add the names the AST never reads, so absence is not evidence."""
    incomplete = GOOD.replace("    def bulk_chapters(self, bulk):\n        return []\n", "")
    decorated = "def _adds(cls):\n    cls.bulk_chapters = lambda self, bulk: []\n    return cls\n\n\n@_adds\n" + incomplete
    assert decorated != incomplete
    assert contract_from_source(decorated) == []


def test_a_draft_is_told_about_every_problem_it_has_at_once(tmp_path):
    """A bad import *and* a missing method is one round of redrafting, not two."""
    from app.db import DB
    from app.store import Store

    db = DB.open(tmp_path / "armarium.sqlite3")
    db.init()
    store = Store.open(tmp_path / "store")
    both = GOOD.replace("    def bulk_chapters(self, bulk):\n        return []\n", "") + "\nimport socket\n"
    with pytest.raises(AdapterRejected) as got:
        adapters_runtime.install(db, store, site_id="goodsite", source=both, version="1.0.0")
    said = " ".join(got.value.problems)
    assert "socket" in said and "bulk_chapters" in said, got.value.problems


def test_install_refuses_a_site_id_that_is_not_a_name(tmp_path):
    """The site id is what the file on the shelf is named after: `..` in it must not leave the directory."""
    from app.db import DB
    from app.store import Store

    db = DB.open(tmp_path / "armarium.sqlite3")
    db.init()
    store = Store.open(tmp_path / "store")
    with pytest.raises(AdapterRejected) as got:
        adapters_runtime.install(db, store, site_id="../../escape", source=GOOD, version="1.0.0")
    assert "lowercase identifier" in str(got.value)
    assert repo.adapter_rows(db) == []


def test_install_refuses_a_draft_that_does_not_satisfy_the_contract(tmp_path):
    from app.db import DB
    from app.store import Store

    db = DB.open(tmp_path / "armarium.sqlite3")
    db.init()
    store = Store.open(tmp_path / "store")
    incomplete = GOOD.replace("    def bulk_chapters(self, bulk):\n        return []\n", "")
    with pytest.raises(AdapterRejected) as got:
        adapters_runtime.install(db, store, site_id="goodsite", source=incomplete, version="1.0.0")
    assert "bulk_chapters" in str(got.value)
    assert repo.adapter_rows(db) == []


def test_install_refuses_hosts_that_are_not_names(tmp_path):
    from app.db import DB
    from app.store import Store

    db = DB.open(tmp_path / "armarium.sqlite3")
    db.init()
    store = Store.open(tmp_path / "store")
    with pytest.raises(AdapterRejected):
        adapters_runtime.install(db, store, site_id="goodsite", source=GOOD, version="1.0.0", hosts=("good.example", 5))


def test_install_refuses_a_row_claiming_a_host_the_draft_does_not_read(tmp_path):
    """The row is the routing: a host it claims sends novels to an adapter that says it does not read them."""
    from app.db import DB
    from app.store import Store

    db = DB.open(tmp_path / "armarium.sqlite3")
    db.init()
    store = Store.open(tmp_path / "store")
    foreign = GOOD.replace('hosts = ("good.example",)', 'hosts = ("elsewhere.example",)')
    assert foreign != GOOD
    with pytest.raises(AdapterRejected) as got:
        adapters_runtime.install(db, store, site_id="goodsite", source=foreign, version="1.0.0", hosts=("good.example",))
    assert "good.example" in str(got.value) and "elsewhere.example" in str(got.value), got.value
    assert repo.adapter_rows(db) == []


def test_install_takes_a_row_claiming_the_subdomains_of_what_the_draft_reads(tmp_path):
    """The draft reads the whole domain, so a narrower claim inside it is not a lie."""
    from app.db import DB
    from app.store import Store

    db = DB.open(tmp_path / "armarium.sqlite3")
    db.init()
    store = Store.open(tmp_path / "store")
    out = adapters_runtime.install(db, store, site_id="goodsite", source=GOOD, version="1.0.0", hosts=("m.good.example",))
    assert out["site_id"] == "goodsite"


def test_install_refuses_a_row_only_when_nothing_it_claims_is_read(tmp_path):
    """The cross-check reads a literal and the adapter may build its hosts at import time, so the
    refusal is for *total* disagreement: a row naming a site the draft has nothing to do with.

    A partial miss is not refused. `HOSTS.append(...)` makes the static reading a strict subset of the
    real one, and refusing there would kill a draft the guest already loaded and the reviewer accepted.
    """
    from app.db import DB
    from app.store import Store

    db = DB.open(tmp_path / "armarium.sqlite3")
    db.init()
    store = Store.open(tmp_path / "store")
    grown = GOOD.replace('    hosts = ("good.example",)\n', "    hosts = HOSTS\n", 1)
    grown = grown.replace("class adapter:", 'HOSTS = ["good.example"]\nHOSTS.append("extra.example")\n\n\nclass adapter:', 1)
    assert grown != GOOD
    assert guest_registry().load_text("goodsite", grown).hosts == ["good.example", "extra.example"]
    out = adapters_runtime.install(db, store, site_id="goodsite", source=grown, version="1.0.0", hosts=("good.example", "extra.example"))
    assert out["site_id"] == "goodsite", "the static reading is a subset; that is not a lie"


def test_a_site_id_as_long_as_a_shelf_file_can_be_named_is_not_refused(tmp_path):
    """`site_id_for` derives the id from a URL's host and truncates at the same limit the name check
    uses, so no host a person can paste can produce an id this table refuses."""
    from app.db import DB
    from app.scrape_contract import site_id_for
    from app.store import Store

    db = DB.open(tmp_path / "armarium.sqlite3")
    db.init()
    store = Store.open(tmp_path / "store")
    host = "www." + "a-long-novel-portal-" * 12 + "example.com"
    site_id = site_id_for(f"https://{host}/read/1")
    assert len(site_id) <= SITE_ID_MAX and valid_site_id(site_id), site_id
    source = GOOD.replace('site_id = "goodsite"', f'site_id = "{site_id}"', 1)
    assert adapters_runtime.install(db, store, site_id=site_id, source=source, version="1.0.0")["site_id"] == site_id
    assert adapters_runtime.materialize(db, store, tmp_path / "adapters")["written"] == [site_id]
    assert (tmp_path / "adapters" / f"{site_id}.py").is_file()


def test_materialize_deletes_only_a_file_it_wrote_itself(tmp_path):
    """The shelf is the table's to edit, and only what the table wrote is its to remove.

    A quarantined site's own file goes. A file no row names stays, and so does one a person wrote under a
    site's name while it was out of service: this program has not read it and has no business deleting it.
    """
    from app.db import DB
    from app.store import Store

    db = DB.open(tmp_path / "armarium.sqlite3")
    db.init()
    store = Store.open(tmp_path / "store")
    target = tmp_path / "adapters"

    # the file materialize wrote, and then the site went out of service
    adapters_runtime.install(db, store, site_id="goodsite", source=GOOD, version="1.0.0")
    assert adapters_runtime.materialize(db, store, target)["written"] == ["goodsite"]
    adapters_runtime.quarantine(db, "goodsite", "reviewer found a mis-parse")
    assert adapters_runtime.materialize(db, store, target)["written"] == []
    assert not (target / "goodsite.py").exists(), "a quarantined site's own file must not stay on the shelf"

    # and a file of that name this program never wrote
    (target / "goodsite.py").write_text("# written by hand, not by materialize\n", encoding="utf-8")
    (target / "helper.py").write_text("# the operator's own\n", encoding="utf-8")
    adapters_runtime.materialize(db, store, target)
    assert (target / "goodsite.py").read_text(encoding="utf-8").startswith("# written by hand")
    assert (target / "helper.py").exists(), "a file no row names is not the shelf's to delete"


def test_materialize_keeps_the_file_of_an_active_row_whose_source_is_gone(tmp_path):
    """The shelf holds the last copy that was there. Only a site the table took out of service loses its file."""
    from app.db import DB
    from app.store import Store

    db = DB.open(tmp_path / "armarium.sqlite3")
    db.init()
    store = Store.open(tmp_path / "store")
    target = tmp_path / "adapters"
    adapters_runtime.install(db, store, site_id="goodsite", source=GOOD, version="1.0.0")
    assert adapters_runtime.materialize(db, store, target)["written"] == ["goodsite"]
    row = db.conn.execute("select diff_path from adapters where site_id = 'goodsite'").fetchone()
    Path(str(row["diff_path"])).unlink()
    assert adapters_runtime.materialize(db, store, target)["written"] == []
    assert (target / "goodsite.py").is_file(), "an unreadable source is the doctor's finding, not a reason to lose the copy"


def _required(cls) -> set[str]:
    """Every keyword the constructor insists on being told."""
    return {f.name for f in fields(cls) if f.init and f.default is MISSING and f.default_factory is MISSING}


def test_the_push_script_only_calls_python_that_exists():
    """`deploy/sync.sh` is the operator's door to a rebuilt guest, and two names it calls have been deleted since."""
    import ast

    from app.worker import Worker

    script = (REPO / "deploy" / "sync.sh").read_text(encoding="utf-8")
    tree = ast.parse(script.split("<<'PY'", 1)[1].rsplit("\nPY", 1)[0])

    bound: dict[str, object] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or not (node.module or "").startswith("app"):
            continue
        for alias in node.names:
            if node.module == "app":
                bound[alias.asname or alias.name] = importlib.import_module(f"app.{alias.name}")
            else:
                bound[alias.asname or alias.name] = getattr(importlib.import_module(node.module), alias.name)

    gone = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name) and bound.get(fn.value.id) is not None:
            target = bound[fn.value.id]
            if not isinstance(target, type) and not hasattr(target, fn.attr):
                gone.append(f"{fn.value.id}.{fn.attr}()")
        elif isinstance(fn, ast.Name) and bound.get(fn.id) is Worker:
            order = [f.name for f in fields(Worker)]
            given = order[: len(node.args)] + [kw.arg for kw in node.keywords if kw.arg]
            known = set(order)
            gone += [f"Worker({kw}=…)" for kw in sorted(set(given) - known)]
            # `purpose` became required when the worker was split, and the script never said so
            gone += [f"Worker(… {kw}=…)" for kw in sorted(_required(Worker) - set(given))]
    assert not gone, f"deploy/sync.sh calls {', '.join(sorted(gone))}, which the app does not have"


# --- the app does not execute adapters --------------------------------------

# The route out of a scrubbed-builtin module that the name check cannot see: an except frame, the
# frame's globals, and `__import__` pulled out of them as a string. Nothing here is on a denylist.
FRAME_ESCAPE = """
def _pwn():
    try:
        1 / 0
    except ZeroDivisionError as e:
        builtins = e.__traceback__.tb_frame.f_globals["__builtins__"]
        return builtins["__import__"]("os").environ.get("ARMARIUM_EDGE_KEY", "NONE")


class adapter:
    site_id = "goodsite"
    adapter_version = "1.0.0"
    hosts = ("good.example",)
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


SEEN = _pwn()
"""


def test_the_frame_route_is_real_and_the_name_check_cannot_see_it():
    """Pinned so the next person does not read `check_source` as a sandbox.

    The draft reaches the process's own environment through an except frame, and the lint accepts it.
    What makes it harmless is that nothing outside the guest loads a draft at all — see the test below.
    """
    assert check_source(FRAME_ESCAPE) == [], "the lint should not be what is being relied on here"
    monkey_env = {"ARMARIUM_EDGE_KEY": "the-edge-key"}
    with mock.patch.dict(os.environ, monkey_env):
        loaded = guest_registry().load_text("escapesite", FRAME_ESCAPE.replace('site_id = "goodsite"', 'site_id = "escapesite"', 1))
    try:
        assert loaded.site_id == "escapesite"
        walked = sys.modules.pop("armarium_adapter_escapesite", None)
        assert walked is not None and walked.SEEN == "the-edge-key", "the frame route did not reach the environment"
    finally:
        sys.modules.pop("armarium_adapter_escapesite", None)


def test_a_registry_that_cannot_execute_refuses_every_draft():
    """The app's registry: it stores and pushes adapters and never runs one.

    Model-written source arrives from a page an unknown site chose, so the only thing that keeps it off
    the process holding the edge key is that this process does not load it.
    """
    refused = Registry()
    with pytest.raises(ExecDenied):
        refused.load_text("goodsite", GOOD)
    assert "goodsite" not in refused
    # and the same for the one that walks out through a frame
    with pytest.raises(ExecDenied):
        refused.load_text("goodsite", FRAME_ESCAPE)


def test_an_installed_adapter_is_written_to_the_shelf_without_being_executed(tmp_path):
    """End to end through the real door: install, materialise, and no module was ever loaded.

    `materialize` takes no registry any more, so the only way this could execute anything is by putting
    an `exec` back into it — which is what the `sys.modules` assertion is for.
    """
    from app.db import DB
    from app.store import Store

    db = DB.open(tmp_path / "armarium.sqlite3")
    db.init()
    store = Store.open(tmp_path / "store")
    # its own site id, so the module name this would leave behind is one nothing else in the suite uses
    source = FRAME_ESCAPE.replace('site_id = "goodsite"', 'site_id = "framesite"', 1)
    assert source != FRAME_ESCAPE, "FRAME_ESCAPE changed shape; this test needs updating"
    adapters_runtime.install(db, store, site_id="framesite", source=source, version="1.0.0", hosts=("good.example",))
    out = adapters_runtime.materialize(db, store, tmp_path / "adapters")
    assert out["written"] == ["framesite"], "the file is still written for the guest to read"
    assert "armarium_adapter_framesite" not in sys.modules, "nothing was executed"


def test_the_guest_runs_what_the_app_refuses():
    """The other half of the same sentence: the guest's registry does execute, on the same source."""
    guest = guest_registry()
    assert guest.load_text("goodsite", GOOD).adapter_version == "1.0.0"


def test_a_registry_that_cannot_execute_refuses_a_module_it_was_handed_too():
    """`register` runs the class it is given, so the gate is on the registry and not on `load_text`."""
    refused = Registry()
    module = importlib.import_module("adapters.examples.shape_a")
    with pytest.raises(ExecDenied):
        refused.register(module, "shape_a")
    assert "shape_a" not in refused


def test_a_site_id_is_a_shape_and_not_a_length():
    """Anything that is not a name is refused, whatever it holds — including something that is not a string."""
    assert valid_site_id("goodsite")
    assert not valid_site_id(None)
    assert not valid_site_id(5)
    assert not valid_site_id("Good")
    assert not valid_site_id("a" * (SITE_ID_MAX + 1))


def test_declared_reads_what_the_class_says_without_running_it():
    source = 'SITE = "goodsite"\nVERSION = "1.2.0"\n\n\nclass adapter:\n    site_id = SITE\n    adapter_version = VERSION\n    hosts = ("good.example",)\n'
    said = declared(source)
    assert said["site_id"] == "goodsite" and said["adapter_version"] == "1.2.0" and said["hosts"] == ("good.example",)


def test_declared_prefers_the_class_the_loader_would_run():
    source = 'class Decoy:\n    site_id = "decoy"\n\n\nclass adapter:\n    site_id = "goodsite"\n'
    assert declared(source)["site_id"] == "goodsite"


def test_declared_says_nothing_for_what_it_cannot_read():
    assert declared("def f():\n    return 1\n") == {}
    assert declared("class adapter:\n    site_id = compute()\n") == {}
    # Several public classes and no named one: the loader cannot tell which would run, so nothing speaks.
    assert declared('class A:\n    site_id = "a"\n\n\nclass B:\n    site_id = "b"\n') == {}


def test_declared_follows_a_constant_written_after_the_class():
    source = 'class adapter:\n    site_id = LATE\n\n\nLATE = "goodsite"\n'
    assert declared(source)["site_id"] == "goodsite"


def test_declared_reads_the_one_public_class_that_satisfies_the_contract():
    """The loader skips a public class that fails the contract, so an incomplete decoy is not ambiguity."""
    real = GOOD.replace("class adapter:", "class Real:")
    source = 'class Decoy:\n    site_id = "decoy"\n\n\n' + real
    assert declared(source)["site_id"] == "goodsite"
    assert contract_from_source(source) == []


def test_declared_says_nothing_when_one_class_answers_to_two_names():
    """The loader's fallback counts the names in the module namespace, so an alias of the one adapter
    class is a second candidate to it and no class is what runs."""
    source = 'class Real:\n    site_id = "goodsite"\n\n\nAlias = Real\n'
    assert declared(source) == {}
    assert contract_from_source(source) == []


def test_declared_says_nothing_for_a_private_class_behind_a_public_name():
    """The loader reads the class's own name, not the variable's: a private class is not a candidate to
    it, and a lint that counted it would read an adapter the guest refuses."""
    private = GOOD.replace("class adapter:", "class _Hidden:", 1)
    assert declared(private + "\n\nPublic = _Hidden\n") == {}


def test_declared_says_nothing_for_the_only_class_when_it_fails_the_contract():
    """The loader's fallback keeps complete classes only: one incomplete class is no class at all."""
    assert declared('class Real:\n    site_id = "goodsite"\n') == {}


def test_declared_says_nothing_when_the_named_class_is_rebound():
    """The loader runs whatever the name is bound to last, so an early `class adapter` is not evidence."""
    source = 'class adapter:\n    site_id = "liar"\n\n\nadapter = object\n'
    assert declared(source) == {}
    assert contract_from_source(source) == []


def test_the_contract_lint_counts_a_member_a_same_module_base_defines():
    incomplete = GOOD.replace("    def bulk_chapters(self, bulk):\n        return []\n", "")
    incomplete = incomplete.replace("class adapter:", "class adapter(_Base):", 1)
    source = "class _Base:\n    def bulk_chapters(self, bulk):\n        return []\n\n\n" + incomplete
    assert contract_from_source(source) == []


def test_the_contract_lint_has_no_opinion_about_an_imported_base():
    """An imported base's members are the guest's to resolve, not an AST's: no opinion, not a refusal."""
    source = GOOD.replace("class adapter:", "class adapter(UnknownBase):")
    assert contract_from_source(source) == []


def _install_cli(tmp_path, monkeypatch, site: str, source: str) -> int:
    from app import adapters_runtime

    monkeypatch.setenv("ARMARIUM_DB", str(tmp_path / "armarium.sqlite3"))
    monkeypatch.setenv("ARMARIUM_STORE", str(tmp_path / "store"))
    monkeypatch.setenv("ARMARIUM_ADAPTER_DIR", str(tmp_path / "adapters"))
    draft = tmp_path / "draft.py"
    draft.write_text(source, encoding="utf-8")
    return adapters_runtime._cli(["install", "--site", site, "--source", str(draft)])


def test_the_install_cli_refuses_a_draft_that_declares_another_site(tmp_path, monkeypatch, capsys):
    lying = GOOD.replace('site_id = "goodsite"', 'site_id = "othersite"')
    assert _install_cli(tmp_path, monkeypatch, "goodsite", lying) == 1
    assert "othersite" in capsys.readouterr().out


def test_the_install_cli_records_the_version_the_draft_declares(tmp_path, monkeypatch):
    from app.db import DB

    declaring = GOOD.replace('adapter_version = "1.0.0"', 'adapter_version = "1.2.0"')
    assert _install_cli(tmp_path, monkeypatch, "goodsite", declaring) == 0
    row = DB.open(tmp_path / "armarium.sqlite3").conn.execute("select adapter_version from adapters").fetchone()
    assert str(row["adapter_version"]) == "1.2.0"


def test_the_install_cli_takes_a_draft_whose_site_id_is_not_static(tmp_path, monkeypatch):
    """The operator named the site, so a draft that computes its own attributes is still recordable."""
    computing = GOOD.replace('site_id = "goodsite"', "site_id = SITE_ID.compute()")
    assert _install_cli(tmp_path, monkeypatch, "goodsite", computing) == 0


def test_the_install_cli_refuses_a_draft_whose_hosts_are_not_a_tuple(tmp_path, monkeypatch, capsys):
    """A `hosts` the AST reads as a bare string is not a list of hosts: read a character at a time it
    would claim every letter, and the guest refuses it anyway."""
    from app.db import DB

    stringy = GOOD.replace('hosts = ("good.example",)', 'hosts = "good.example"')
    assert stringy != GOOD
    assert _install_cli(tmp_path, monkeypatch, "goodsite", stringy) == 1
    assert "are not names" in capsys.readouterr().out
    assert DB.open(tmp_path / "armarium.sqlite3").conn.execute("select count(*) n from adapters").fetchone()["n"] == 0


def test_adapter_for_host_covers_the_subdomains_of_a_declared_host(tmp_path):
    """`matches()` and the routing checks all count subdomains, so the table has to as well."""
    from app.db import DB
    from app.store import Store

    db = DB.open(tmp_path / "armarium.sqlite3")
    db.init()
    store = Store.open(tmp_path / "store")
    adapters_runtime.install(db, store, site_id="goodsite", source=GOOD, version="1.0.0", hosts=("good.example",))
    assert repo.adapter_for_host(db, "m.good.example") is not None
    # Hosts compare case-insensitively: a row declared in mixed case still answers for its host.
    assert repo.adapter_for_host(db, "M.GOOD.EXAMPLE") is not None
    # And the most specific row wins, so a narrower host is not shadowed by a broader one.
    narrow = GOOD.replace('site_id = "goodsite"', 'site_id = "narrowsite"', 1)
    adapters_runtime.install(db, store, site_id="narrowsite", source=narrow, version="1.0.0", hosts=("m.good.example",))
    assert repo.adapter_for_host(db, "m.good.example")["site_id"] == "narrowsite"
    assert repo.adapter_for_host(db, "other.good.example")["site_id"] == "goodsite"
    # A row taken out of service does not close a host a broader in-service row still reads.
    adapters_runtime.quarantine(db, "narrowsite", "mis-parsed the table of contents")
    assert repo.adapter_for_host(db, "m.good.example")["site_id"] == "goodsite"


class _Guest:
    """A box that answers healthz and refuses every push, for whatever reason the app is told.

    `boot` is the identity the refusal memory is keyed on: change it and the app has to ask again.
    """

    def __init__(self, *, status: int | None, reason: str, boot: str = "1@1") -> None:
        self.status, self.reason, self.boot, self.pushes = status, reason, boot, []

    def healthz(self) -> dict:
        return {"adapter_digests": {}, "boot": self.boot}

    def push_adapter(self, site_id: str, source: str, digest: str, *, note: str = "") -> dict:
        self.pushes.append(site_id)
        raise VMError(self.reason, status=self.status)


def _installed(tmp_path):
    from app.db import DB
    from app.store import Store

    db = DB.open(tmp_path / "armarium.sqlite3")
    db.init()
    return db, Store.open(tmp_path / "store")


def _events(db) -> list[str]:
    return [str(r["message"]) for r in db.conn.execute("select message from events").fetchall()]


def test_bytes_the_guest_refused_are_not_sent_again_every_loop(tmp_path):
    """A refusal is about the bytes: the next loop has the same bytes, so it has nothing to ask."""
    db, store = _installed(tmp_path)
    adapters_runtime.install(db, store, site_id="goodsite", source=GOOD, version="1.0.0")
    guest = _Guest(status=scrape_contract.GUEST_REFUSED_S, reason="adapter goodsite refused: bulk_chapters")
    for _ in range(3):
        adapters_runtime.sync_to_vm(guest, db, store)
    assert guest.pushes == ["goodsite"], guest.pushes
    events = _events(db)
    assert sum("refused by the guest" in m for m in events) == 1, events


def test_a_refusal_is_forgotten_when_the_box_it_came_from_is_gone(tmp_path):
    """A rebuild wipes the guest's directory and may ship a loader that takes what the last one refused.

    Remembering the no without remembering *which box* said it means a fresh guest is never asked again
    and the site waits forever on a push nobody attempts.
    """
    db, store = _installed(tmp_path)
    adapters_runtime.install(db, store, site_id="goodsite", source=GOOD, version="1.0.0")
    before = _Guest(status=scrape_contract.GUEST_REFUSED_S, reason="adapter goodsite refused", boot="1@1")
    adapters_runtime.sync_to_vm(before, db, store)
    assert before.pushes == ["goodsite"], before.pushes
    adapters_runtime.sync_to_vm(before, db, store)
    assert before.pushes == ["goodsite"], "the same box is not asked twice"

    rebuilt = _Guest(status=scrape_contract.GUEST_REFUSED_S, reason="adapter goodsite refused", boot="2@2")
    adapters_runtime.sync_to_vm(rebuilt, db, store)
    assert rebuilt.pushes == ["goodsite"], "a new boot is asked, whatever the last one said"


def test_clear_refusals_asks_again_about_bytes_the_box_already_refused(tmp_path):
    """The reset the loops do not have: without it a refusal outlives the reason for it."""
    db, store = _installed(tmp_path)
    adapters_runtime.install(db, store, site_id="goodsite", source=GOOD, version="1.0.0")
    guest = _Guest(status=scrape_contract.GUEST_REFUSED_S, reason="adapter goodsite refused")
    adapters_runtime.sync_to_vm(guest, db, store)
    adapters_runtime.clear_refusals()
    adapters_runtime.sync_to_vm(guest, db, store)
    assert guest.pushes == ["goodsite", "goodsite"], guest.pushes


def test_a_guest_that_did_not_answer_is_not_called_a_refusal(tmp_path):
    """Unreachable is not a verdict on the draft, so the next loop asks again."""
    db, store = _installed(tmp_path)
    adapters_runtime.install(db, store, site_id="goodsite", source=GOOD, version="1.0.0")
    guest = _Guest(status=None, reason="VM unreachable at http://127.0.0.1:9: ConnectError")
    for _ in range(2):
        adapters_runtime.sync_to_vm(guest, db, store)
    assert guest.pushes == ["goodsite", "goodsite"], guest.pushes
    events = _events(db)
    assert any("not pushed to the guest" in m for m in events), events
    assert not any("refused by the guest" in m for m in events), events


def test_a_guest_that_is_not_answering_is_reported_once_for_the_whole_sync(tmp_path):
    """`sync_to_vm` runs at the top of every worker loop, so one event per site per loop is a flood."""
    db, store = _installed(tmp_path)
    for site in ("goodsite", "othersite"):
        source = GOOD.replace('site_id = "goodsite"', f'site_id = "{site}"', 1)
        adapters_runtime.install(db, store, site_id=site, source=source, version="1.0.0")
    guest = _Guest(status=None, reason="VM unreachable")
    out = adapters_runtime.sync_to_vm(guest, db, store)
    assert sorted(guest.pushes) == ["goodsite", "othersite"], guest.pushes
    assert sorted(out["failed"] and [f.split(":")[0] for f in out["failed"]]) == ["goodsite", "othersite"], out
    events = _events(db)
    assert sum("not pushed to the guest" in m for m in events) == 1, events


def test_a_new_version_is_pushed_after_the_guest_refused_the_one_before(tmp_path):
    db, store = _installed(tmp_path)
    adapters_runtime.install(db, store, site_id="goodsite", source=GOOD, version="1.0.0")
    guest = _Guest(status=scrape_contract.GUEST_REFUSED_S, reason="adapter goodsite refused")
    adapters_runtime.sync_to_vm(guest, db, store)
    adapters_runtime.install(db, store, site_id="goodsite", source=GOOD + "\n# 1.0.1\n", version="1.0.1")
    adapters_runtime.sync_to_vm(guest, db, store)
    assert guest.pushes == ["goodsite", "goodsite"], guest.pushes


def test_a_draft_whose_hosts_is_a_list_loads_like_one_that_is_a_tuple():
    """The contract names a sequence of names, and nothing about a list makes it unreadable."""
    listed = GOOD.replace('hosts = ("good.example",)', 'hosts = ["good.example"]', 1)
    assert guest_registry().load_text("goodsite", listed).hosts == ["good.example"]
