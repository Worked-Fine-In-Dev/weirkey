# A named stage, so Dependabot (which reads FROM lines) keeps uv updated.
FROM ghcr.io/astral-sh/uv:0.13.14@sha256:c27ad011934a5ce853963fef628d402706dac38f6621bf9ccdae416e8fb225e8 AS uv

FROM python:3.15-alpine@sha256:b46dfd4fb463bacd6f036b9d3aa7022cd407eefcee67e238ae25d8ce5817b4e3 AS build

COPY --from=uv /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /app

# Build from the repository root: docker build -f server/Dockerfile .
COPY pyproject.toml uv.lock ./
COPY server/pyproject.toml server/README.md server/
COPY sdk-python/pyproject.toml sdk-python/README.md sdk-python/
RUN uv sync --frozen --no-dev --package weirkey-server --no-install-workspace

COPY server/src server/src
COPY server/migrations server/migrations
COPY server/alembic.ini server/
RUN uv sync --frozen --no-dev --package weirkey-server --no-editable

# Runtime image: no uv or pip, OS packages patched at build time.
FROM python:3.15-alpine@sha256:b46dfd4fb463bacd6f036b9d3aa7022cd407eefcee67e238ae25d8ce5817b4e3

# git commits approved changes for systems with config.gitops.
RUN apk upgrade --no-cache \
    && apk add --no-cache git \
    && python -m pip uninstall -y pip \
    && addgroup -S -g 10001 weirkey \
    && adduser -S -D -H -u 10001 -G weirkey weirkey \
    && mkdir -p /app/data && chown weirkey:weirkey /app/data

COPY --from=build /app/.venv /app/.venv

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    WEIRKEY_DATABASE_URL=sqlite:////app/data/weirkey.db

WORKDIR /app
USER 10001:10001

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s CMD ["python", "-c", "import urllib.request as u; u.build_opener(u.ProxyHandler({})).open('http://127.0.0.1:8000/healthz', timeout=3)"]
CMD ["weirkey-server", "--host", "0.0.0.0"]
