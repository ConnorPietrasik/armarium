"""check_dep_ranges: the floor must be satisfiable by the installed version, not just present."""

from __future__ import annotations

import importlib.metadata
import importlib.util
from pathlib import Path

import pytest

CHECK = Path(__file__).resolve().parent.parent.parent / "test" / "check_contract.py"


def _load():
    spec = importlib.util.spec_from_file_location("armarium_check_contract", CHECK)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def gate(tmp_path, monkeypatch):
    mod = _load()
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    versions = {"fastapi": "0.165.2"}

    def fake_version(name):
        if name not in versions:
            raise importlib.metadata.PackageNotFoundError(name)
        return versions[name]

    monkeypatch.setattr("importlib.metadata.version", fake_version)
    return mod, tmp_path, versions


def _run(gate, spec: str):
    mod, tmp_path, _ = gate
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\ndependencies = ["{spec}"]\n[project.optional-dependencies]\ndev = []\n',
        encoding="utf-8",
    )
    rep = mod.Report()
    mod.check_dep_ranges(rep)
    return rep


def test_a_floor_above_the_installed_version_fails(gate):
    rep = _run(gate, "fastapi>=999,<1")
    assert rep.failures, "a floor the installed version cannot satisfy must fail the gate"
    assert any("floor" in f for f in rep.failures)


def test_a_floor_above_the_ceiling_fails(gate):
    rep = _run(gate, "fastapi>=2,<1")
    assert rep.failures
    assert any("floor" in f for f in rep.failures)


def test_a_floor_above_the_installed_minor_fails(gate):
    rep = _run(gate, "fastapi>=0.165.3,<1")
    assert rep.failures
    assert any("floor" in f for f in rep.failures)


def test_a_floor_equal_to_the_installed_version_passes(gate):
    assert not _run(gate, "fastapi>=0.165.2,<1").failures


def test_a_shorter_floor_is_zero_padded(gate):
    assert not _run(gate, "fastapi>=0.165,<1").failures
