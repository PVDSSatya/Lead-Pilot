# LeadPilot AI — Operations Runbook & Release Verification

## 1. System Topology & Safety Defaults

- **Services:** PostgreSQL (`postgres:16.16-alpine`), FastAPI (`api`), Mailpit (`axllent/mailpit:v1.35.0`), and n8n (`2.41.4`).
- **Database Isolation:** Application tables live in database `leadpilot` (user `leadpilot`); n8n state lives in isolated database `n8n` (user `n8n_worker`). Never point n8n directly at the `leadpilot` application DB.
- **Dry-Run & Kill Switches:**
  - `LLM_DRY_RUN=true`, `CRM_DRY_RUN=true`, `EMAIL_DRY_RUN=true` default on until client sign-off.
  - `EXTERNAL_ACTIONS_PAUSED=true` halts CRM writes and outbound emails pre-dispatch (`retry_wait` without consuming attempts).
- **Web Routes & Endpoints:**
  - Health / Readiness: `GET /healthz`, `GET /readyz`
  - Reviewer UI: `/login`, `/review`, `/review/{id}`, `/reports`, `/jobs`, `/settings`
  - Public/Source Intake: `POST /v1/intake` (`INTAKE_SOURCE_TOKEN` Bearer auth, 32 KB limit)
  - Internal n8n Worker API: `POST /internal/jobs/claim`, `POST /internal/jobs/{id}/run`, `POST /internal/maintenance`, `POST /internal/alerts/workflow-error` (`N8N_SERVICE_TOKEN` Bearer auth)
  - Admin Operations: `POST /v1/jobs/{id}/reconcile`, `GET /v1/reports/export`, `POST /v1/admin/contacts/{id}/suppress`, `GET /v1/admin/contacts/{id}/export`, `POST /v1/admin/contacts/{id}/erase`, `POST /v1/admin/maintenance/retention`

---

## 2. Deployment, Migration & n8n Provisioning

1. **Apply Migrations First (before starting API replicas):**
   ```bash
   cd infra
   docker compose up -d postgres mailpit
   docker compose run --rm api alembic upgrade head
   ```
2. **Start API & n8n:**
   ```bash
   docker compose up -d api n8n
   docker compose ps
   ```
3. **Provision n8n Credentials & Import Workflows (`WF-01`..`WF-05`):**
   ```bash
   sh scripts/import_n8n_workflows.sh
   ```
   Workflow JSON exports in `workflows/` contain **no secrets**; runtime credentials (`leadpilot-n8n-service-token`, `leadpilot-intake-source-token`, `leadpilot-webhook-header-auth`) are injected into n8n's encrypted credential store from `infra/.env` at import time.

---

## 3. Incident Playbooks

### 3.1 Emergency Pause (Kill Switch)
1. Set `EXTERNAL_ACTIONS_PAUSED=true` in runtime config and recreate `api` (`docker compose up -d api`).
2. Verify `GET /healthz` reports `"external_actions_paused": true` before touching queues or DB state.
3. Optional full schedule stop: unpublish workflows or stop worker container (`docker compose stop n8n`).

### 3.2 LLM Unavailable or Repeated Malformed Outputs
- Qualification jobs automatically enter `retry_wait` with bounded exponential backoff (`30s, 2m, 10m, 30m` + jitter, max 5 attempts) and respect provider `Retry-After`.
- After attempt exhaustion, the inquiry transitions to `needs_review` with a generic manual-fallback template; reviewers can enter verified facts and save/approve via `/review/{id}`.

### 3.3 HubSpot Outage, `401/403` Auth Failure, or `unknown` CRM Write
- **401/403 or 400 schema failure:** Jobs transition to `dead` and dependent `email_send` jobs are automatically cancelled (`crm_failed`). Update `HUBSPOT_TOKEN` / portal scopes, restart `api`, then call `POST /v1/jobs/{job_id}/reconcile` (`retry_now` if approval is still valid, or `reopen_review` if expired).
- **Ambiguous write (`unknown`) or expired `sending` lease:** Inspect the HubSpot contact directly by email. Call `POST /v1/jobs/{job_id}/reconcile` with `confirm_succeeded` (supplying `provider_reference` + `hubspot_id`), `confirm_failed`, or `reopen_review`.

### 3.4 Uncertain Email Send (`unknown`, `T18`)
- Any socket drop/timeout during SMTP `DATA` transmission or lease expiration in `sending` marks the job `unknown` and leaves the inquiry at `crm_synced` (**never** `completed`, and **never** auto-retried).
- Inspect provider logs / Mailpit / SMTP logs for the `Message-ID` / `X-LeadPilot-Action-Key`.
- Reconcile explicitly via `/jobs` or `POST /v1/jobs/{job_id}/reconcile` (`confirm_succeeded`, `confirm_failed`, or admin-authorized `retry_now` only when confirmed unsent and permission/suppression remain valid).

### 3.5 Privacy, Suppression & Retention
- **Immediate suppression (`T17`):** `POST /v1/admin/contacts/{contact_id}/suppress` sets `suppressed=true`, `communication_permission='denied'`, and cancels queued/retry_wait `email_send` jobs atomically.
- **GDPR Export & Erasure (`T23`):** `GET /v1/admin/contacts/{contact_id}/export` retrieves stored records; `POST /v1/admin/contacts/{contact_id}/erase` cancels queued jobs, clears contact/payload PII while retaining the suppressed tombstone, and flags external CRM/email records for manual retention handling.
- **Automated Retention (`FR-14`):** `WF-05` invokes `POST /internal/maintenance` with `run_retention=true` daily (`RAW_DATA_RETENTION_DAYS=90`, `AUDIT_RETENTION_DAYS=180`), or admins can run `POST /v1/admin/maintenance/retention` / UI `/settings`.

### 3.6 Backup, Restore (`T25`) & Secret Rotation
1. **Backup:** `sh scripts/backup.sh` creates a custom-format PostgreSQL dump (`pg_dump -Fc`).
2. **Restore Safeguard (`scripts/restore.sh`):**
   - Stop `n8n` (`docker compose stop n8n`) and set `EXTERNAL_ACTIONS_PAUSED=true` (required by `scripts/restore.sh`).
   - Run `sh scripts/restore.sh <backup.dump>`.
   - Inspect `unknown` / `leased` / `sending` jobs via `GET /jobs` or `POST /internal/maintenance` and reconcile external provider outcomes **before** setting `EXTERNAL_ACTIONS_PAUSED=false` and restarting `n8n`.
3. **Token Rotation:** Update tokens in `infra/.env`, restart `api`, re-run `scripts/import_n8n_workflows.sh` to update n8n credentials cleanly.

---

## 4. P0 Requirements & QA Traceability Matrix

| ID / Test | Requirement / Scenario | Automated Verification |
|---|---|---|
| `FR-01` / `T01–T03, T06` | Durable intake (`202` after commit), replay, `409` conflict, `503` on DB loss | `test_intake_api.py`, `test_intake_concurrency.py` |
| `FR-02` / `T05` | Validation bounds, size limit, no AI/CRM writes on `422` | `test_intake_validation.py`, `test_health.py` |
| `FR-03` / `T04, T24` | Case/IDN email normalization, concurrent dedupe, separate inquiries | `test_intake_concurrency.py`, `test_end_to_end_pipeline_and_load.py` |
| `FR-04` / `T09, T10` | Strict LLM JSON schema, repair attempt, manual fallback on refusal/timeout | `test_scoring_and_llm.py`, `test_qualification_jobs.py` |
| `FR-05` / `T07, T08` | Deterministic Python rubric (`ICP-001`), tier boundaries, unknown never inflated | `test_scoring_and_llm.py`, `test_db_constraints.py` |
| `FR-06` | Pre-review CRM lookup summary with graceful unavailable fallback | `test_hubspot_adapter.py` |
| `FR-07` / `T09` | Plain-text inquiry-grounded draft validation, injection guard | `test_scoring_and_llm.py` |
| `FR-08` / `T11–T13` | Authenticated reviewer UI, CSRF, revision locking, immutable snapshots | `test_review_and_approvals.py`, `test_auth_sessions.py` |
| `FR-09` / `T14–T16, T20` | HubSpot v3 adapter, allowlist, conflict detection, timeout ambiguity reconcile | `test_hubspot_adapter.py`, `test_crm_sync_and_reconcile.py` |
| `FR-10` / `T17, T18, T20` | Plain-text SMTP/Mailpit, dependency gate, late suppression cancel, `unknown` send | `test_email_adapter.py`, `test_email_dispatch_and_mailpit.py` |
| `FR-11` / `T19, T21` | `SKIP LOCKED` lease, CAS `sending`, backoff + `Retry-After`, admin reconcile | `test_qualification_jobs.py`, `test_crm_sync_and_reconcile.py` |
| `FR-12` / `T22` | Reports dashboard, job monitor, settings, XSS escape & CSV formula escape | `test_csv_and_reporting.py`, `test_reports_privacy_retention.py` |
| `FR-13` | Redacted structured logs and immutable audit metadata | `test_logging_and_errors.py`, integration tests |
| `FR-14` / `T23, T25` | Suppression, privacy export/erasure, retention purge, backup/restore drill | `test_reports_privacy_retention.py`, T25 manual restore drill |
| `FR-15` | Reviewer manual fact/draft fallback & UI workflow | `test_review_and_approvals.py`, `test_end_to_end_pipeline_and_load.py` |
| `WF-01`..`WF-05` | Version-compatible n8n workflows, no secrets, error workflow, maintenance | `test_n8n_workflows.py`, `test_maintenance_and_alerts.py`, live n8n `2.41.4` tests |
| Pre-Prod Controls | TLS gateway (`compose.prod.yaml`), OIDC + Admin MFA, 120-case eval, HubSpot ops, DNS/STARTTLS, signed alert webhook, AES-256 backups | `test_preprod_readiness.py`, `test_oidc_mfa_and_alerts.py` |

---

## 5. Production Cutover Controls & External Prerequisites

All pre-production engineering controls are implemented and verified offline / against test containers:

1. **TLS Gateway & Perimeter (`infra/compose.prod.yaml`, `infra/nginx/leadpilot.conf`):**
   - Run production overlay with TLS certs mounted at `infra/certs/{tls.crt,tls.key}`, `APP_ENV=production`, `APP_BASE_URL=https://...`, HSTS enabled, `/internal/*` and `/docs` denied at proxy (`403`), `/healthz` private-network restricted, and n8n restricted publicly to `/webhook/lead-intake` only (32 KB cap + rate limits).
2. **External OIDC SSO & Admin MFA (`app/auth_oidc.py`):**
   - Set `OIDC_ENABLED=true`, HTTPS issuer/JWKS/token/authorize/redirect URIs, `OIDC_REQUIRE_ADMIN_MFA=true`, and optionally `ALLOW_LOCAL_PASSWORD_LOGIN=false`. Verifies PKCE S256, JWKS RS256/ES256 signatures, nonce binding, invited `Reviewer` match, and admin MFA `amr`/`acr` claims.
3. **Provider Cutover & Evaluation Tooling:**
   - **120-Lead Evaluation (`scripts/evaluate_qualification.py`, `config/eval_dataset_120.json`):** Run offline (`--min-agreement 0.85`) or `--live` once `LLM_API_KEY` is configured before flipping `LLM_DRY_RUN=false`.
   - **HubSpot Portal Setup (`scripts/hubspot_provision_and_smoke.py`):** Provisions `leadpilot_score`, `leadpilot_tier`, `leadpilot_source` via CRM Properties v3 API and runs a read/write/verify portal smoke check once `HUBSPOT_TOKEN` is configured.
   - **Email Readiness (`scripts/verify_email_readiness.py`):** Verifies non-placeholder `EMAIL_FROM`, MX, SPF, DMARC, DKIM DNS records, and SMTP STARTTLS handshake before flipping `EMAIL_DRY_RUN=false`.
4. **Incident Paging & Encrypted Off-Host Backups:**
   - Set `ALERT_DRY_RUN=false`, `ALERT_WEBHOOK_URL=https://...`, and `ALERT_WEBHOOK_SECRET` to forward HMAC-signed, PII-free alerts from `WF-04`/maintenance sweeps.
   - Set `BACKUP_ENCRYPTION_KEY` (required in `staging`/`production` by `scripts/backup.sh`) and `BACKUP_OFFHOST_DIR` for AES-256-CBC PBKDF2 `.dump.enc` + `.sha256` off-host backups.

> **External Cutover Prerequisite (requires deployment-time client accounts):** Supply real client credentials/DNS records (`tls.crt`/`tls.key`, OIDC client credentials, `HUBSPOT_TOKEN`, `LLM_API_KEY`, verified sender domain SPF/DKIM/DMARC, and `ALERT_WEBHOOK_URL`) and run the three readiness scripts against those live accounts before disabling `*_DRY_RUN`.
