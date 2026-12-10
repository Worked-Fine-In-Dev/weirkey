FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.14 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
COPY migrations ./migrations
COPY alembic.ini ./
RUN uv sync --frozen --no-dev

RUN useradd --system --uid 10001 weirkey && mkdir -p /app/data && chown weirkey /app/data
ENV WEIRKEY_DATABASE_URL=sqlite:////app/data/weirkey.db
USER weirkey

EXPOSE 8000
CMD ["sh", "-c", "alembic upgrade head && uvicorn weirkey.main:app --host 0.0.0.0 --port 8000"]
