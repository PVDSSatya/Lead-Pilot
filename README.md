# LeadPilot AI

**Human-supervised B2B inbound lead qualification, CRM sync, and outbound email automation platform** built with **FastAPI**, **PostgreSQL 16**, **n8n (`2.41.4`)**, **HubSpot v3**, **pluggable structured-output LLMs**, and **plain-text SMTP**.

Engineered around durability, idempotency, prompt-injection defense, and strict human-in-the-loop approval before any external CRM mutation or customer email ever fires.

> **Safe-by-default:** `LLM_DRY_RUN=true`, `CRM_DRY_RUN=true`, and `EMAIL_DRY_RUN=true` default on across local/demo runs so you can demonstrate the full intake → AI scoring → human review → CRM/email workflow with zero risk of external mutations or accidental outbound emails.

---

## Architecture Overview

```mermaid
flowchart LR
    Intake["Webhook / POST /v1/intake"] --> PG[("PostgreSQL 16<br/>Durable Outbox + Audit")]
    Intake --> WF1["n8n WF-01<br/>Intake Allowlist"]
    WF1 --> Intake
    PG -->|"SKIP LOCKED claim"| WF2["n8n WF-02<br/>Qualification Worker"]
    WF2 -->|"Untrusted extract +<br/>Python ICP-001 score"| Review["Reviewer UI (/review)<br/>Argon2id / OIDC + MFA"]
    Review -->|"Immutable Approval<br/>Snapshot"| WF3["n8n WF-03<br/>Dispatch Worker"]
    WF3 -->|"1. Sync allowlist"| CRM["HubSpot v3 Adapter"]
    CRM -->|"2. Gate passed"| Email["SMTP / Mailpit Adapter"]
    WF4["n8n WF-04<br/>Redacted Error Handler"] --> Alerts["HMAC Alert Webhook"]
    WF5["n8n WF-05<br/>Expiry & Retention Sweep"] --> PG
```

---

## Core Engineering & Security Highlights

- **Durable Intake & Idempotency (`POST /v1/intake`):** Returns `202` only after PostgreSQL commit (`503` on DB unavailability), deduplicates concurrent replays (`409` on payload conflict), normalizes case/IDN emails, and enforces 32 KB body and source token boundaries.
- **Injection-Resistant Qualification (`ICP-001`):** Treats inbound inquiry text as untrusted input—isolating LLM JSON extraction from deterministic Python scoring (`hot` / `warm` / `cold` / `needs_review` / `quarantined`), rejecting fabricated evidence quotes and non-USD inflation, flagging prompt injections, and falling back to safe manual review when providers fail.
- **Human-in-the-Loop Governance (`/review`, `/jobs`, `/reports`, `/settings`):** Role-based Reviewer and Admin console with Argon2id sessions, external **OIDC PKCE (`S256`) + JWKS (`RS256`/`ES256`) + Admin MFA (`amr`/`acr`)**, CSRF tokens, optimistic revision locking, and immutable approval snapshots binding approved facts, score, and reply text.
- **Failure-Safe External Dispatch:** PostgreSQL `SKIP LOCKED` job leases, compare-and-set `sending` locks preventing duplicate sends, HubSpot v3 property allowlisting + timeout ambiguity detection (`unknown` reconciliation UI/API), dependency gating (email blocked until CRM succeeds), late suppression cancellation, and a global `EXTERNAL_ACTIONS_PAUSED` kill switch.
- **Privacy, Auditability & Operations:** Immediate contact suppression, GDPR data export and erasure tombstones, scheduled raw-payload/audit retention sweeps, PII-scrubbed structured JSON logs, HMAC-SHA256 signed incident alerts, TLS Nginx reverse-proxy perimeter (`compose.prod.yaml` + `leadpilot.conf`), and AES-256-CBC PBKDF2 encrypted backups (`backup.sh` / `restore.sh`).

---

## Verified Quality Gates

Validated inside the containerized CI/runtime environment (`leadpilot-api`, Python 3.13 + PostgreSQL 16.16):

| Check | Scope | Result |
|---|---|---|
| `pytest -v` | Unit, PostgreSQL integration, concurrency & E2E tests | **112 passed** |
| `ruff format --check` & `ruff check` | Code formatting & lint rules across app, tests, migrations, scripts | **Passed (0 issues)** |
| `mypy app` | Static type checking across 43 backend source files | **0 errors** |
| `bandit -r app -q` | Static application security scan | **0 issues** |
| `evaluate_qualification.py` | 120-case labeled synthetic B2B benchmark (`config/eval_dataset_120.json`) | **120 / 120 matched (dry-run)** |
| `alembic check` & round-trip | Migration drift detection (`upgrade head` -> `downgrade base` -> `upgrade head`) | **Passed in CI** |
| Production perimeter & DR | Multi-stage `runtime` image, `nginx -t` gateway config, AES-256 `pg_dump`/`pg_restore` drill | **Verified** |

CI automation in [`.github/workflows/ci.yml`](.github/workflows/ci.yml) continuously runs secret detection, Ruff, Mypy, Bandit, Alembic round-trip checks, idempotent seed verification, PostgreSQL integration tests, and Docker build checks.

---

## Portfolio Demo Flow

1. **Sign In (`/login`):** Log in as demo admin (`admin@example.com`) or reviewer (`reviewer@example.com`).
2. **Review Queue (`/review`):** Inspect the 7 seeded inquiries across `hot`, `warm`, `cold`, `needs_review` (prompt-injection fallback), `quarantined`, `rejected`, and `queued` states.
3. **Inspect Evidence & Score (`/review/{id}`):** View CRM lookup summary, deterministic score breakdown against `ICP-001`, quoted evidence snippets, and edit or approve the plain-text reply draft.
4. **Orchestration & Capture (`n8n` + `Mailpit`):** Watch `WF-02` and `WF-03` claim leased jobs via `/internal/jobs/claim`, run HubSpot dry-run sync, dispatch SMTP mail to **Mailpit** (`http://127.0.0.1:8025`), and audit outcomes in `/jobs` and `/reports` (including formula-safe CSV export).

---

## Repository Layout

- [`docs/`](docs/) — Product requirements ([`PRD.md`](docs/PRD.md)), technical architecture ([`TECHNICAL_DOCUMENTATION.md`](docs/TECHNICAL_DOCUMENTATION.md)), SQL schema reference ([`schema.sql`](docs/schema.sql)), build plan ([`AGENT_BUILD_GUIDE.md`](docs/AGENT_BUILD_GUIDE.md)), and ops runbook ([`OPERATIONS_RUNBOOK.md`](docs/OPERATIONS_RUNBOOK.md)).
- [`backend/`](backend/) — FastAPI application, SQLAlchemy 2.x models, Alembic migrations, Jinja2 accessible UI, multi-stage [`Dockerfile`](backend/Dockerfile), and unit/integration/E2E tests.
- [`workflows/`](workflows/) — Secret-free `n8n` `2.41.4` workflow definitions (`01-intake.json` through `05-expiry-and-report.json`) and [`workflows/README.md`](workflows/README.md).
- [`infra/`](infra/) — Docker Compose dev stack ([`compose.yaml`](infra/compose.yaml)), production TLS proxy overlay ([`compose.prod.yaml`](infra/compose.prod.yaml) + [`leadpilot.conf`](infra/nginx/leadpilot.conf)), env template ([`.env.example`](infra/.env.example)), and multi-DB Postgres init script.
- [`config/`](config/) — Versioned ICP rubric ([`icp-001.json`](config/icp-001.json)) and 120-case labeled evaluation dataset ([`eval_dataset_120.json`](config/eval_dataset_120.json)).
- [`prompts/`](prompts/) — Structured extraction and plain-text reply drafting prompts.
- [`scripts/`](scripts/) — Demo seeder (`seed_demo.sh`), n8n importer (`import_n8n_workflows.sh`), AES-256 backup/restore (`backup.sh`, `restore.sh`), 120-lead evaluator (`evaluate_qualification.py`), HubSpot setup (`hubspot_provision_and_smoke.py`), and DNS/STARTTLS readiness (`verify_email_readiness.py`).

---

## Local Quickstart (Docker Compose)

1. **Create your local environment file** (never commit `infra/.env`):

   ```bash
   cp infra/.env.example infra/.env
   ```

   *(Windows PowerShell: `Copy-Item infra\.env.example infra\.env`)*

2. **Generate random local secrets** and replace every `CHANGE_ME_*` value in `infra/.env` (also set `DEMO_ADMIN_PASSWORD` and `DEMO_REVIEWER_PASSWORD`):

   ```bash
   python -c "import secrets; print('\n'.join(secrets.token_urlsafe(32) for _ in range(6)))"
   ```

   > If port `5678` is already bound on your host by another n8n instance, set `N8N_PORT_HOST=5679` in `infra/.env`.

3. **Start PostgreSQL and Mailpit:**

   ```bash
   cd infra
   docker compose up -d postgres mailpit
   ```

4. **Apply database migrations** (before starting API replicas):

   ```bash
   docker compose run --rm api alembic upgrade head
   ```

5. **Seed synthetic demonstration data** (development/test only; blocked in staging/production):

   ```bash
   docker compose run --rm api python -m app.db.seed
   ```

6. **Start API and n8n, and provision all 5 workflows:**

   ```bash
   docker compose up -d api n8n
   sh ../scripts/import_n8n_workflows.sh
   docker compose ps
   ```

7. **Open the local interfaces:**
   - **Reviewer UI:** `http://127.0.0.1:8000/login` (`/review`, `/reports`, `/jobs`, `/settings`)
   - **API Health & Docs:** `http://127.0.0.1:8000/healthz`, `/readyz`, `/docs`
   - **Mailpit Inbox:** `http://127.0.0.1:8025`
   - **n8n Workflows:** `http://127.0.0.1:5678` (or your `N8N_PORT_HOST`, e.g. `5679`)

   > Pause background `n8n` polling before running the full PostgreSQL test suite against the shared local DB (`docker compose stop n8n`, run `docker compose exec api pytest -v`, then `docker compose up -d n8n`).

---

## Local Development Without Building API Container

From `backend/` (with PostgreSQL running and environment variables set):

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

---

## Production Cutover & Operations

For production deployment with TLS termination (`infra/compose.prod.yaml` + Nginx), OIDC + Admin MFA, HubSpot property provisioning, DNS/STARTTLS verification, external alert webhooks, and AES-256 encrypted backups, follow [`docs/OPERATIONS_RUNBOOK.md`](docs/OPERATIONS_RUNBOOK.md).
