# LeadPilot AI — n8n Workflows (n8n 2.41.4)

Version-compatible workflow exports without committed secrets:

- `01-intake.json` (`leadpilot-wf-01-intake`) — **WF-01:** `Webhook` (`POST /lead-intake`, header auth) -> `Edit Fields` (strict field allowlist) -> `HTTP Request` (`POST http://api:8000/v1/intake`, `neverError: true`) -> `Respond to Webhook` (preserves 202/409/422, falls back to 503 on connection failure).
- `02-qualify.json` (`leadpilot-wf-02-qualify`) — **WF-02:** `Schedule Trigger` (every 15s) -> `POST /internal/jobs/claim` (`qualify`, limit 5) -> `Split Out` -> `POST /internal/jobs/{id}/run` -> `If` (`needs_review` / `dead`) -> redacted internal alert or `NoOp`.
- `03-dispatch-approved.json` (`leadpilot-wf-03-dispatch-approved`) — **WF-03:** `Schedule Trigger` (every 15s) -> `POST /internal/jobs/claim` (`crm_sync`, `email_send`, limit 5) -> `Split Out` -> `POST /internal/jobs/{id}/run` -> `If` (`dead` / `unknown`) -> redacted admin alert or `NoOp`.
- `04-error-handler.json` (`leadpilot-wf-04-error-handler`) — **WF-04:** `Error Trigger` -> redacted metadata payload (`workflow_id`, `execution_id`, `error_category`, `timestamp`) -> `POST /internal/alerts/workflow-error`. Attached as `errorWorkflow` to WF-01, WF-02, WF-03, and WF-05.
- `05-expiry-and-report.json` (`leadpilot-wf-05-expiry-and-report`) — **WF-05:** Every 5m maintenance sweep (`POST /internal/maintenance`) + alert check; daily retention & aggregate counts digest.

## Provisioning Credentials & Importing

Use `scripts/import_n8n_workflows.sh` (reads runtime secrets from `infra/.env` without writing them into Git):

1. Provision credentials (`leadpilot-n8n-service-token`, `leadpilot-intake-source-token`, `leadpilot-webhook-header-auth`).
2. Import all 5 workflows via `n8n import:workflow`.
3. Publish all 5 workflows via `n8n publish:workflow`.
