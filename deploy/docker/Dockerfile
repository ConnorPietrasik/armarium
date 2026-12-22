# Build context: the repository root (see compose.yaml).
#
# The image carries the checkout, not just the installed package. app/api/ui.py resolves static/ as
# Path(__file__).resolve().parent.parent.parent / "static" and app/agent_config.py resolves
# agent-config/roles.json from parent.parent — both are source-tree lookups, so a plain
# `pip install .` into site-packages loses both silently: the UI serves its "static/ missing" 404 and
# every translation role fails the translate contract for want of a tool list. Hence the tree at
# /opt/armarium-repo and a .pth on sys.path pointing at it (Servitor's guest/build.sh does the same),
# not a copy of the package into site-packages.
FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/tmp

WORKDIR /opt/armarium-repo

# Dependencies first, from pyproject.toml alone (Portcullis's panel-frontend installs from its
# manifests before copying the source, for the same reason). This layer is cached until
# pyproject.toml changes or the deps age floor rolls over, so a code-only rebuild downloads
# nothing. pyproject.toml's ranges are the contract: pip resolves the newest release inside each
# >=x,<MAJOR line when this layer runs — on a pyproject edit, on the age floor, or a --no-cache
# build — the same float Portcullis and Servitor run; a major is a deliberate edit to
# pyproject.toml, and deploy/update.sh gates the result on health + doctor and rolls back to the
# previous sha's image on failure. --only-binary keeps a release with no cp314 wheel a build
# failure here rather than a compiler quietly present in the running image.
# ARMARIUM_DEPS_BUCKET is the age floor (Servitor's IMAGE_MAX_AGE_DAYS, default 7): Makefile and
# deploy/update.sh pass epoch // (ARMARIUM_DEPS_MAX_AGE_DAYS * 86400), so the first build in a new
# bucket re-resolves and every build in the same bucket reuses the cached layer. Referencing it
# here is what makes a bucket change bust this layer (and, layers being linear, the code layers
# after it too — they re-run but fetch nothing). A re-run starts from the layer before this COPY,
# i.e. a fresh base with no previous deps installed, so a plain pip install already resolves the
# newest releases in range; there is no previous deps layer to upgrade away from. The guard makes
# a direct `docker compose build` (which sets no bucket) fail here instead of silently keying the
# layer to an empty bucket.
ARG ARMARIUM_DEPS_BUCKET=
COPY pyproject.toml ./
RUN [ -n "$ARMARIUM_DEPS_BUCKET" ] || { echo "ARMARIUM_DEPS_BUCKET is unset: build via make image or deploy/update.sh" >&2; exit 1; } && echo "deps bucket $ARMARIUM_DEPS_BUCKET" && python3 -c "import subprocess, sys, tomllib; deps = tomllib.load(open('pyproject.toml', 'rb'))['project'].get('dependencies', []); assert deps, 'pyproject.toml declares no dependencies'; subprocess.check_call([sys.executable, '-m', 'pip', 'install', '--no-cache-dir', '--only-binary=:all:', *deps])"

# Code only: the .pth makes the tree itself importable, so no build backend runs and nothing is
# fetched on a code-only rebuild. sysconfig's purelib is the one directory the interpreter
# actually reads .pth files from; the second command runs from /tmp, away from the checkout, so
# '' on sys.path cannot mask a missing .pth — the import must come through the .pth, and a wrong
# purelib fails the build instead of the container.
COPY . /opt/armarium-repo
RUN python3 -c "import os, sysconfig; purelib = sysconfig.get_path('purelib'); assert os.path.isdir(purelib), purelib; open(purelib + '/armarium.pth', 'w').write('/opt/armarium-repo\n')" && cd /tmp && python3 -c "import app, adapters; assert app.__file__.startswith('/opt/armarium-repo/'), app.__file__; assert adapters.__file__.startswith('/opt/armarium-repo/'), adapters.__file__"

# Nothing here is a credential: ARMARIUM_EDGE_KEY, ARMARIUM_SUBMIT_TOKEN and ARMARIUM_LLM_API_KEY
# arrive by compose env_file, and .dockerignore keeps .env out of the context.
CMD ["python", "-m", "app.main", "--role", "ui"]
