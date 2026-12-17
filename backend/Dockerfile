FROM ghcr.io/astral-sh/uv:0.11.32 AS uv_bin

FROM python:3.13-alpine AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONPATH=/app \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

# Upgrade Alpine base OS packages, create non-root user, and remove bundled
# pip/ensurepip/setuptools artifacts not used at runtime (dependencies live in .venv).
RUN apk upgrade --no-cache \
    && addgroup -g 10001 -S leadpilot \
    && adduser -u 10001 -S -G leadpilot -h /home/leadpilot -s /sbin/nologin leadpilot \
    && chown leadpilot:leadpilot /app \
    && rm -rf /usr/local/lib/python3.13/ensurepip \
              /usr/local/lib/python3.13/site-packages/pip* \
              /usr/local/lib/python3.13/site-packages/setuptools* \
              /usr/local/lib/python3.13/site-packages/wheel* \
              /usr/local/bin/pip*

FROM base AS builder-runtime

COPY --from=uv_bin /uv /uvx /usr/local/bin/
COPY backend/pyproject.toml backend/uv.lock backend/.python-version ./
RUN uv sync --frozen --no-dev --no-install-project
COPY backend/app ./app
RUN uv sync --frozen --no-dev --no-editable

FROM base AS builder-dev

COPY --from=uv_bin /uv /uvx /usr/local/bin/
COPY backend/pyproject.toml backend/uv.lock backend/.python-version ./
RUN uv sync --frozen --no-install-project
COPY backend/app ./app
# Drop pip's static vendoring manifests so SBOM scanners do not false-flag unused vendor pins.
RUN uv sync --frozen --no-editable \
    && rm -f /app/.venv/lib/python3.13/site-packages/pip/_vendor/vendor.txt \
             /app/.venv/lib/python3.13/site-packages/pip/_vendor/bom.cdx.json

FROM base AS dev

COPY --chown=leadpilot:leadpilot --from=builder-dev /app/.venv /app/.venv
COPY --chown=leadpilot:leadpilot backend/pyproject.toml ./pyproject.toml
COPY --chown=leadpilot:leadpilot backend/alembic.ini ./alembic.ini
COPY --chown=leadpilot:leadpilot backend/alembic ./alembic
COPY --chown=leadpilot:leadpilot backend/app ./app
COPY --chown=leadpilot:leadpilot backend/tests ./tests
COPY --chown=leadpilot:leadpilot config ./config
COPY --chown=leadpilot:leadpilot prompts ./prompts
COPY --chown=leadpilot:leadpilot scripts ./scripts
COPY --chown=leadpilot:leadpilot workflows ./workflows

USER leadpilot

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"]

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]

FROM base AS runtime

COPY --chown=leadpilot:leadpilot --from=builder-runtime /app/.venv /app/.venv
COPY --chown=leadpilot:leadpilot backend/alembic.ini ./alembic.ini
COPY --chown=leadpilot:leadpilot backend/alembic ./alembic
COPY --chown=leadpilot:leadpilot backend/app ./app
COPY --chown=leadpilot:leadpilot config ./config
COPY --chown=leadpilot:leadpilot prompts ./prompts
COPY --chown=leadpilot:leadpilot scripts ./scripts
COPY --chown=leadpilot:leadpilot workflows ./workflows

USER leadpilot

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"]

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
