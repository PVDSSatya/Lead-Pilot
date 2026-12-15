# LeadPilot AI

Human-supervised B2B inbound lead qualification engine built with FastAPI, PostgreSQL, n8n (`2.41.4`), HubSpot v3 contacts adapter, pluggable structured-output LLM adapter, and plain-text SMTP email adapter.

> **Safety default:** Phases 1–8 are implemented and verified with `LLM_DRY_RUN=true`, `CRM_DRY_RUN=true`, and `EMAIL_DRY_RUN=true` by default so no external mutations or outbound emails occur until explicitly enabled and signed off.

## Architecture & Repository Layout

- `docs/` — Product requirements ([`PRD.md`](docs/PRD.md)), technical architecture ([`TECHNICAL_DOCUMENTATION.md`](docs/TECHNICAL_DOCUMENTATION.md)), initial SQL reference ([`schema.sql`](docs/schema.sql)), phased build guide ([`AGENT_BUILD_GUIDE.md`](docs/AGENT_BUILD_GUIDE.md)), and operational runbook ([`OPERATIONS_RUNBOOK.md`](docs/OPERATIONS_RUNBOOK.md)).
- `backend/` — Python 3.13 FastAPI application, SQLAlchemy 2.x models, Alembic migrations, Jinja2 accessible reviewer/admin UI (`/login`, `/review`, `/reports`, `/jobs`, `/settings`), and unit/integration/E2E test suite.
- `workflows/` — Version-compatible `n8n` `2.41.4` workflow exports (`01-intake.json` through `05-expiry-and-report.json`) with zero committed secrets.
- `infra/` — Docker Compose development stack (`compose.yaml`), production TLS reverse-proxy overlay (`compose.prod.yaml` + `nginx/leadpilot.conf`), environment template (`.env.example`), and isolated PostgreSQL DB initialization (`leadpilot` + `n8n`).
- `config/` — Versioned ICP scoring rubrics (`icp-001.json`) and 120-case labeled evaluation dataset (`eval_dataset_120.json`).
- `prompts/` — Untrusted-data extraction and plain-text reply drafting prompts.
- `scripts/` — Operational scripts: demo seeding (`seed_demo.sh`), n8n provisioning (`import_n8n_workflows.sh`), AES-256 backups/restore (`backup.sh`, `restore.sh`), 120-lead evaluation (`evaluate_qualification.py`), HubSpot property provisioning (`hubspot_provision_and_smoke.py`), and DNS/STARTTLS readiness (`verify_email_readiness.py`).

## Local Quickstart (Docker Compose)

1. **Create your local environment file** (never commit `infra/.env`):

   ```bash
   cp infra/.env.example infra/.env
   ```

2. **Generate random local secrets** and replace every `CHANGE_ME_*` value in `infra/.env`:

   ```bash
   python -c "import secrets; print('\n'.join(secrets.token_urlsafe(32) for _ in range(6)))"
   ```

   > If port `5678` is already bound on your host by another n8n instance, set `N8N_PORT_HOST=5679` in `infra/.env`.

3. **Start PostgreSQL and Mailpit**:

   ```bash
   cd infra
   docker compose up -d postgres mailpit
   ```

4. **Apply database migrations** (one-off before starting API replicas):

   ```bash
   docker compose run --rm api alembic upgrade head
   ```

5. **Seed synthetic demonstration data** (development/test only; blocked in staging/production):

   ```bash
   docker compose run --rm api python -m app.db.seed
   ```

   > Demo credentials are read from `DEMO_ADMIN_PASSWORD` / `DEMO_REVIEWER_PASSWORD` in `infra/.env` (admin: `admin@example.com`, reviewer: `reviewer@example.com`).

6. **Start API and n8n, and provision the 5 workflows**:

   ```bash
   docker compose up -d api n8n
   sh ../scripts/import_n8n_workflows.sh
   docker compose ps
   ```

7. **Verify health, UI, and tests**:

   - API & Docs: `http://127.0.0.1:8000/healthz`, `http://127.0.0.1:8000/readyz`, `http://127.0.0.1:8000/docs`
   - Reviewer UI: `http://127.0.0.1:8000/login` (`/review`, `/reports`, `/jobs`, `/settings`)
   - Mailpit UI: `http://127.0.0.1:8025`
   - n8n UI: `http://127.0.0.1:5678` (or configured `N8N_PORT_HOST`)

   > Pause background `n8n` polling before running the full PostgreSQL integration suite against the shared local DB (`docker compose stop n8n`, run `docker compose exec api pytest -v`, then `docker compose up -d n8n`).

## Local Development Without Building API Container

From `backend/`:

```bash
uv sync --frozen --dev
uv run alembic upgrade head
uv run python -m app.db.seed
uv run ruff format --check app tests alembic
uv run ruff check app tests alembic
uv run mypy app
uv run bandit -r app -q
uv run pytest -v
```
