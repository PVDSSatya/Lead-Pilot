FROM ghcr.io/astral-sh/uv:0.11.32 AS uv_bin

FROM python:3.13-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONPATH=/app \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

RUN groupadd --gid 10001 leadpilot \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin leadpilot

FROM base AS builder-runtime

COPY --from=uv_bin /uv /uvx /usr/local/bin/
COPY backend/pyproject.toml backend/uv.lock backend/.python-version ./
RUN uv sync --frozen --no-dev --no-install-project

FROM base AS dev

COPY --from=uv_bin /uv /uvx /usr/local/bin/
COPY backend/pyproject.toml backend/uv.lock backend/.python-version ./
RUN uv sync --frozen --no-install-project

COPY backend/alembic.ini ./alembic.ini
COPY backend/alembic ./alembic
COPY backend/app ./app
COPY backend/tests ./tests
COPY config ./config
COPY prompts ./prompts
COPY scripts ./scripts
COPY workflows ./workflows

RUN uv sync --frozen --no-editable \
    && chown -R leadpilot:leadpilot /app

USER leadpilot

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"]

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]

FROM base AS runtime

COPY --from=builder-runtime /app/.venv /app/.venv
COPY backend/alembic.ini ./alembic.ini
COPY backend/alembic ./alembic
COPY backend/app ./app
COPY config ./config
COPY prompts ./prompts
COPY scripts ./scripts
COPY workflows ./workflows

RUN chown -R leadpilot:leadpilot /app

USER leadpilot

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"]

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
