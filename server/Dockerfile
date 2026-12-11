FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.14 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

# Build from the repository root: docker build -f server/Dockerfile .
COPY pyproject.toml uv.lock ./
COPY server/pyproject.toml server/README.md server/
COPY sdk-python/pyproject.toml sdk-python/README.md sdk-python/
RUN uv sync --frozen --no-dev --package weirkey-server --no-install-workspace

COPY server/src server/src
COPY server/migrations server/migrations
COPY server/alembic.ini server/
RUN uv sync --frozen --no-dev --package weirkey-server

RUN useradd --system --uid 10001 weirkey && mkdir -p /app/data && chown weirkey /app/data
ENV WEIRKEY_DATABASE_URL=sqlite:////app/data/weirkey.db
USER weirkey

EXPOSE 8000
CMD ["sh", "-c", "alembic -c server/alembic.ini upgrade head && uvicorn weirkey_server.main:app --host 0.0.0.0 --port 8000"]
