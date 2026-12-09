"""The pinned environment, checked against what the project declares it needs.

`constraints.txt` exists because the ranges in pyproject.toml are a statement of what the app *accepts*
and a deployment needs to know what was *tested*: `pip install -e .` on the server the week of the first
deploy pulls whatever is newest, and a FastAPI/Starlette minor that changes ASGI internals is a bad thing
to discover there. The file is only worth having if it cannot quietly stop covering the dependencies,
which is what these tests are.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent
LINE = re.compile(r"^([A-Za-z0-9._-]+)(?:\[[^\]]*\])?==([^ ;]+)")


def pinned() -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in (REPO / "constraints.txt").read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = LINE.match(line)
        assert m, f"constraints.txt has a line that is not a pin: {raw!r}"
        out[m.group(1).lower().replace("_", "-")] = m.group(2)
    return out


def declared() -> set[str]:
    py = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    names = set()
    for spec in py["project"]["dependencies"] + py["project"]["optional-dependencies"]["dev"]:
        names.add(re.split(r"[<>=!;\[]", spec)[0].strip().lower().replace("_", "-"))
    return names


def test_every_declared_dependency_is_pinned():
    missing = sorted(declared() - set(pinned()))
    assert not missing, f"constraints.txt does not pin: {missing} (run `make lock`)"


def test_the_constraints_file_installs_nothing_editable():
    """A constraint that points at a git checkout makes the "reproducible" environment depend on a repo
    state the file cannot describe, and `pip` refuses `-e` in a constraints file anyway."""
    # only the pins themselves: the header explains why the file exists by naming `pip install -e .`
    body = "\n".join(
        line
        for line in (REPO / "constraints.txt").read_text(encoding="utf-8").splitlines()
        if not line.startswith("#")
    )
    for token in ("-e ", "--editable", "git+", "file://"):
        assert token not in body, f"constraints.txt contains {token!r}"
    assert "armarium" not in pinned(), "the app itself is installed with -e; pinning it here is a lie"


def test_the_file_says_where_it_came_from_and_how_to_refresh_it():
    """An unexplained lockfile is a lockfile nobody regenerates, and then somebody deletes."""
    head = (REPO / "constraints.txt").read_text(encoding="utf-8").split("\n\n")[0]
    assert "make lock" in head and "make venv" in head


def test_the_pins_are_exactly_one_version_each():
    for name, version in pinned().items():
        assert re.fullmatch(r"[0-9][0-9a-zA-Z.]*", version), f"{name} is pinned to {version!r}"
