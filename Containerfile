# Vezina container image. Built and run by compose.yaml (podman compose up -d);
# see README "Podman".
#
# The project is installed editable from /app: the code finds data/logos via its
# own path and team GIFs via the relative data/team_gifs, so it must run from
# the source tree with WORKDIR /app.
FROM docker.io/library/python:3.12-slim-bookworm

COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /usr/local/bin/uv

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

# Mount points (compose.yaml): config.toml, var/ (database), data/team_gifs/
CMD ["python", "-m", "vezina", "/app/config.toml"]
