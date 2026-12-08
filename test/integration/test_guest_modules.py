"""The guest's module list, checked the way the guest will actually be booted.

`deploy/guest/build.sh` installs an explicit list of modules into the image — that list *is* the
guest's capability boundary, because a guest that can `import app.repo` is a guest that can open the
chapter table — and it verifies the result by importing `app.guest.agent` inside the half-built disk.
That is the right check and the wrong place for it: it fires about ten minutes into a build, on a
loop-mounted root, as root, which is late and expensive enough that nobody runs it until something has
already gone wrong. Two real omissions cost a build each before this file existed: a second site's adapter
left out of the list, and `note_new_names` imported from `app.library`, whose ledger writes through
`app.db` — a module the guest must not have.

These checks are static rather than a child interpreter importing a copied tree, because an editable
install of this repo (which is what `make venv` does) puts the working tree on the import path in a way
a subprocess cannot be insulated from: a copied-tree import test here reported a healthy guest while
`adapters.sshuku` was being loaded from the repository, which is precisely the false green this suite
exists to prevent. Parsing the import graph instead says the same thing in milliseconds, offline, and
cannot be answered by the wrong copy of the code.
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
BUILD = REPO / "deploy" / "guest" / "build.sh"
INTERNAL = ("app.", "adapters.")
# State that belongs to the app container. Not in the list, and not importable by anything in it:
# the guest's whole design is that it holds no DB handle, no store, and no path to the edge key.
FORBIDDEN = ("app.db", "app.repo", "app.store", "app.jobs", "app.api", "app.pipeline.loop")


def _guest_modules() -> list[str]:
    block = BUILD.read_text(encoding="utf-8").split("GUEST_MODULES=(", 1)[1].split("\n)", 1)[0]
    return re.findall(r"(?:app|adapters)/[\w/]+\.py", block)


def _top_level_imports(path: Path) -> set[str]:
    """Names imported when the module is imported — not the ones inside functions.

    That distinction is the semantics being tested: the build check is `import app.guest.agent`, and an
    import a function performs only matters if the guest can reach that function. `app.library`'s
    lazy `note_new_names` accessor is the case that stays legal because the guest never asks for it,
    and the test below is what keeps it honest about that.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            out |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            out.add(node.module)
            # `app` and `adapters` themselves: `from app import x` has "app" as its module, and
            # "app".startswith("app.") is false — which is how a module on that line escaped the check.
            if node.module == "app" or node.module == "adapters" or node.module.startswith(INTERNAL):
                # Every name, not just the first. `from app import env, guest_evidence, scrape_contract`
                # is one statement and the one this check once read was `app.env` — so a module added to
                # that import line was invisible to the boundary check, and the guest discovered it at
                # boot with a ModuleNotFoundError. A name that is a symbol rather than a module resolves
                # to None below and is skipped, which is what keeps `from app.library import for_novel`
                # legal.
                out |= {f"{node.module}.{alias.name}" for alias in node.names}
    return out


def _resolve(name: str) -> str | None:
    """The file a dotted import names, or None if it names a symbol rather than a module."""
    parts = name.split(".")
    while parts:
        stem = "/".join(parts)
        for candidate in (f"{stem}.py", f"{stem}/__init__.py"):
            if (REPO / candidate).is_file():
                return candidate
        parts.pop()
    return None


def test_the_guest_module_list_is_a_list_of_files_that_exist():
    mods = _guest_modules()
    assert len(mods) > 15, f"the list looks truncated rather than curated: {mods}"
    for m in mods:
        assert (REPO / m).is_file(), f"{m} is in GUEST_MODULES but not in the repo"


def test_a_multi_name_import_names_every_module_it_imports():
    """The hole this check had, kept shut.

    `app/guest/agent.py` imports several modules in one statement, and the helper used to look at the
    first name only — so `app/guest_evidence.py`, added to that line, was not in the image and nothing
    here said so. A boundary check that reads half a statement is worse than none, because it is believed.
    """
    names = _top_level_imports(REPO / "app/guest/agent.py")
    assert {"app.env", "app.guest_evidence", "app.scrape_contract", "app.translate_contract"} <= names, names
    listed = set(_guest_modules())
    for name in sorted(names):
        target = _resolve(name)
        if target and name.startswith(INTERNAL):
            assert target in listed, (
                f"app/guest/agent.py imports {name} -> {target}, missing from GUEST_MODULES"
            )


def test_the_guest_tree_is_closed_under_import():
    """Every module the guest's modules import at import time must be in the image.

    This is the check that would have caught both real failures: an adapter in the registry that the
    image does not carry, and a package `__init__` reaching for a module the boundary deliberately
    excludes. The build catches them too, ten minutes later and as root.
    """
    mods = set(_guest_modules())
    missing: list[str] = []
    for m in sorted(mods):
        for name in sorted(_top_level_imports(REPO / m)):
            if not name.startswith(INTERNAL):
                continue
            target = _resolve(name)
            if target is None:  # a symbol, e.g. `from app.library import for_novel`
                continue
            if target not in mods:
                missing.append(f"{m} imports {name} -> {target}, which is not in the image")
    assert not missing, "\n".join(missing)


def test_nothing_the_guest_runs_can_reach_the_apps_state():
    """The boundary, stated as a prohibition over the source rather than a list of files.

    Checked over the whole text of each module, lazy imports included: a guest that can name
    `app.db` in a function has a path to the chapter table that depends only on someone deciding the
    function is a good idea. `app.library.ledger` is the live example — legal to exist, illegal to
    reach from inside the box.
    """
    in_list = set(_guest_modules())
    for forbidden_file in ("app/db.py", "app/repo.py", "app/store.py", "app/jobs.py", "app/api/ui.py"):
        assert forbidden_file not in in_list, f"{forbidden_file} would hand the guest state it must not hold"

    reaches: list[str] = []
    for m in sorted(in_list):
        tree = ast.parse((REPO / m).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for name in names:
                if any(name == f or name.startswith(f + ".") for f in FORBIDDEN):
                    reaches.append(f"{m}: line {node.lineno} imports {name}")
    assert not reaches, "the guest can import app state:\n" + "\n".join(reaches)


def test_the_guest_gets_no_way_out_to_the_network_beyond_its_proxy():
    """The proxy is the only way out of that box, so an adapter that reaches for a socket is not a
    style problem: it is a component whose whole job is to return data acquiring egress."""
    forbidden = {"socket", "httpx", "requests", "urllib3", "aiohttp", "urllib.request"}
    offenders: list[str] = []
    for m in _guest_modules():
        if not m.startswith("adapters/"):
            continue
        tree = ast.parse((REPO / m).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names: set[str] = set()
            if isinstance(node, ast.Import):
                names = {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = {node.module}
            for name in sorted(names):
                # `urllib.parse` is how a URL gets put back together; `urllib.request` is how a
                # module goes out to the network on its own. The AST distinguishes them; grepping
                # the source text for "import socket" cannot, and used to fail on a docstring.
                if name in forbidden or name.split(".")[0] in forbidden:
                    offenders.append(f"{m}: imports {name}")
    assert not offenders, f"an adapter reached for the network: {offenders}"


@pytest.mark.parametrize("brief", ["translator", "reviewer", "fixer", "librarian"])
def test_every_role_the_guest_can_run_has_a_brief_in_the_repo(brief):
    """`roles.json` names the briefs and the build copies that directory read-only; if a brief is
    missing the image still builds, the role is still offered a job, and `pi` starts with no card."""
    roles = json.loads((REPO / "agent-config" / "roles.json").read_text(encoding="utf-8"))
    entry = roles["roles"][brief]
    path = REPO / "agent-config" / entry["brief"]
    assert path.is_file(), f"{brief} names a brief that does not exist: {entry['brief']}"
    assert len(path.read_text(encoding="utf-8").strip()) > 200, f"{brief}'s brief is a stub"
