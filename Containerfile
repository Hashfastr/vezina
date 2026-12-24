# Vezina container image. Built and run by compose.yaml (podman compose up -d);
# see README "Podman".
#
# The project is installed editable from /app: the code finds data/logos via its
# own path and team GIFs via the relative data/team_gifs, so it must run from
# the source tree with WORKDIR /app.
#
# Base images pinned by digest: a build uses exactly these, never whatever the
# tag points at today. To take OS and uv updates (on purpose, then test):
#   podman pull docker.io/library/python:3.12-slim-bookworm ghcr.io/astral-sh/uv:0.13
#   podman image inspect --format '{{.Digest}}' docker.io/library/python:3.12-slim-bookworm
#   podman image inspect --format '{{.Digest}}' ghcr.io/astral-sh/uv:0.13
# paste the two digests below, then rebuild (README "Podman", updating).
# python:3.12-slim-bookworm
FROM docker.io/library/python@sha256:139b4d7d7a59d354cc889099e972f4b3e1652b71ee03209024e74c76660d8ac7

# uv:0.13
COPY --from=ghcr.io/astral-sh/uv@sha256:8a8ced7a249d54afdfd379333702f195b60da67fed5c8889770fb02202ac6919 /uv /usr/local/bin/uv

ENV UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3.12 \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH=/app/.venv/bin:$PATH

WORKDIR /app

# dependencies first: this layer is reused until uv.lock changes
COPY pyproject.toml uv.lock .python-version ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

COPY src ./src
COPY data/logos ./data/logos
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev \
 && python -m compileall -q src \
 && mkdir -p var data/team_gifs

# Mount points (compose.yaml): config.toml, var/ (database), data/team_gifs/,
# datasets/, content/
# The bot closes cleanly on SIGTERM or SIGINT (vezina.bot.serve); SIGINT also
# works before that handler is in place, and as PID 1 (Python always handles it).
STOPSIGNAL SIGINT
CMD ["python", "-m", "vezina", "/app/config.toml"]
