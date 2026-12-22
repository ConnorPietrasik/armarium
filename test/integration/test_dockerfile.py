"""deploy/docker/Dockerfile's layering contract, checked statically (no docker in the gate).

The deps layer must come first and install only pyproject.toml's dependencies, the code layer
must follow via a .pth into sysconfig's purelib, and both the empty-bucket guard and the
build-time import check must be present — a wrong purelib or a direct `docker compose build`
must fail the build, not the container.
"""

from __future__ import annotations

from pathlib import Path

DOCKERFILE = Path(__file__).resolve().parent.parent.parent / "deploy" / "docker" / "Dockerfile"


def _text() -> str:
    return DOCKERFILE.read_text(encoding="utf-8")


def test_deps_layer_precedes_code_layer():
    text = _text()
    assert text.index("ARG ARMARIUM_DEPS_BUCKET=") < text.index("COPY pyproject.toml ./")
    assert text.index("COPY pyproject.toml ./") < text.index("pip', 'install'")
    assert text.index("pip', 'install'") < text.index("COPY . /opt/armarium-repo")
    assert text.index("COPY . /opt/armarium-repo") < text.index("armarium.pth")


def test_deps_layer_installs_pyproject_dependencies_only():
    text = _text()
    deps_run = text[text.index("COPY pyproject.toml ./") : text.index("COPY . /opt/armarium-repo")]
    assert "tomllib" in deps_run
    assert "['project'].get('dependencies'" in deps_run
    assert "--only-binary=:all:" in deps_run
    # A re-run starts from the layer before the COPY (a fresh base), so there is no previous
    # deps layer to upgrade away from; --upgrade must not creep back in.
    assert "--upgrade" not in deps_run
    assert "pip install" not in deps_run  # the install goes through `python -m pip` only


def test_empty_bucket_fails_the_build():
    text = _text()
    deps_run = text[text.index("COPY pyproject.toml ./") : text.index("COPY . /opt/armarium-repo")]
    assert '[ -n "$ARMARIUM_DEPS_BUCKET" ]' in deps_run
    assert "build via make image or deploy/update.sh" in deps_run


def test_pth_uses_sysconfig_purelib_and_is_verified_by_import():
    text = _text()
    code_run = text[text.index("COPY . /opt/armarium-repo") :]
    assert "sysconfig.get_path('purelib')" in code_run
    assert "getsitepackages" not in code_run
    assert "os.path.isdir(purelib)" in code_run
    assert "armarium.pth" in code_run
    # A fresh interpreter must import through the .pth, or the build fails here — and it must
    # run away from the checkout, or '' on sys.path (the WORKDIR) masks a missing .pth.
    assert code_run.index("cd /tmp") < code_run.index("import app, adapters")
    assert 'cd /tmp && python3 -c "import app, adapters' in code_run
    assert "startswith('/opt/armarium-repo/')" in code_run
