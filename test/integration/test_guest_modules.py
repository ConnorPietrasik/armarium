"""The guest's module list, checked the way the guest will actually be booted."""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
BUILD = REPO / "deploy" / "guest" / "build.sh"
INTERNAL = ("app.", "adapters.")
FORBIDDEN = ("app.db", "app.repo", "app.store", "app.jobs", "app.api", "app.pipeline.loop")


def _guest_modules() -> list[str]:
    block = BUILD.read_text(encoding="utf-8").split("GUEST_MODULES=(", 1)[1].split("\n)", 1)[0]
    return re.findall(r"(?:app|adapters)/[\w/]+\.py", block)


def _top_level_imports(path: Path) -> set[str]:
    """Names imported when the module is imported — not the ones inside functions."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            out |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            out.add(node.module)
            if node.module == "app" or node.module == "adapters" or node.module.startswith(INTERNAL):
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
    """Every module the guest's modules import at import time must be in the image."""
    mods = set(_guest_modules())
    missing: list[str] = []
    for m in sorted(mods):
        for name in sorted(_top_level_imports(REPO / m)):
            if not name.startswith(INTERNAL):
                continue
            target = _resolve(name)
            if target is None:
                continue
            if target not in mods:
                missing.append(f"{m} imports {name} -> {target}, which is not in the image")
    assert not missing, "\n".join(missing)


def test_nothing_the_guest_runs_can_reach_the_apps_state():
    """The boundary, stated as a prohibition over the source rather than a list of files."""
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
                if name in forbidden or name.split(".")[0] in forbidden:
                    offenders.append(f"{m}: imports {name}")
    assert not offenders, f"an adapter reached for the network: {offenders}"


@pytest.mark.parametrize("brief", ["translator", "reviewer", "fixer", "librarian"])
def test_every_role_the_guest_can_run_has_a_brief_in_the_repo(brief):
    roles = json.loads((REPO / "agent-config" / "roles.json").read_text(encoding="utf-8"))
    entry = roles["roles"][brief]
    path = REPO / "agent-config" / entry["brief"]
    assert path.is_file(), f"{brief} names a brief that does not exist: {entry['brief']}"
    assert len(path.read_text(encoding="utf-8").strip()) > 200, f"{brief}'s brief is a stub"
