# Build context: the repository root (see compose.yaml).
#
# The image carries the checkout, not just the installed package. app/api/ui.py resolves static/ as
# Path(__file__).resolve().parent.parent.parent / "static" and app/agent_config.py resolves
# agent-config/roles.json from parent.parent — both are source-tree lookups, so a plain
# `pip install .` into site-packages loses both silently: the UI serves its "static/ missing" 404 and
# every translation role fails the translate contract for want of a tool list. Hence the tree at
# /opt/armarium-repo and the editable install, which is also the exact analogue of the
# "restage the venv" step this replaces.
FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/tmp

WORKDIR /opt/armarium-repo

COPY . /opt/armarium-repo

# pyproject.toml's ranges are the contract: pip resolves the newest release inside each
# >=x,<MAJOR line at build time, the same float Portcullis and Servitor run — a major is a deliberate
# edit to pyproject.toml, and deploy/update.sh gates the result on health + doctor and rolls back to
# the previous sha's image on failure. --only-binary keeps a release with no cp314 wheel a build
# failure here rather than a compiler quietly present in the running image.
#
# No layer is split for dependencies: the editable install needs the source tree to exist, so the
# deps and the code share a layer. The repo is small and has no build step, so a rebuild is seconds.
RUN pip install --no-cache-dir --only-binary=:all: -e .

# Nothing here is a credential: ARMARIUM_EDGE_KEY, ARMARIUM_SUBMIT_TOKEN and ARMARIUM_LLM_API_KEY
# arrive by compose env_file, and .dockerignore keeps .env out of the context.
CMD ["python", "-m", "app.main", "--role", "ui"]
