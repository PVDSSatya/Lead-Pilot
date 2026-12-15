# LeadPilot AI — AI coding agent build guide

## Master implementation prompt

You are a senior backend engineer, automation architect, security engineer and QA lead. Build LeadPilot AI in this repository according to PRD.md, TECHNICAL_DOCUMENTATION.md and schema.sql. Treat these documents as proposed requirements; if they conflict, prefer the PRD's product behavior and the technical guide's safety invariants, document the conflict and select the least risky implementation. Do not treat sample code as tested. Use a single-client architecture with Python FastAPI, PostgreSQL, n8n, HubSpot, a pluggable LLM and email adapter, and a server-rendered reviewer UI. Use current official provider docs for exact API and n8n node versions. Pin dependencies and write migrations. Build in small, reviewable phases rather than generating a giant untested application.

Constraints: Never expose secrets to the LLM or browser. Never execute arbitrary commands from lead content. No CRM mutation or email without matching, current human approval. No blind retries of uncertain email sends. Default all external actions to dry-run with mocks or test resources. Make scores deterministic, evidence-based and explainable. Implement database-backed idempotency and audit. Do not claim tests passed unless actually run. Do not deploy publicly or connect production accounts without owner approval.

At each phase: read relevant requirements; produce an implementation plan; implement the smallest complete slice; write tests; run checks; report files changed, actual test outputs, unresolved issues and the next action. Maintain a checklist mapping FR IDs to tests. Stop before using paid/live provider resources unless explicitly approved.

## Phased execution commands (give these to your coding agent one at a time)

1. **Foundation:** Scaffold repo, Docker Compose, environment validation, DB migrations, local test SMTP, CI and readme. Create safe defaults and seed synthetic demo data. Verify services start and migration/tests run.
2. **Intake:** Implement source auth, request contracts, durable event capture, contact dedupe, exact replay/conflict handling, and atomic job creation. Run real PostgreSQL concurrency tests.
3. **Qualification:** Implement leased job dispatcher, LLM mock and structured output adapter, evidence verification, deterministic scoring and drafting. Test unknown values, injection, refusal and all tier boundaries.
4. **Review:** Build sign-in, queue, detail, proposal editing, revision-safe decisions and immutable approval snapshots. Test unauthorized, stale and double approvals, expiry and suppression.
5. **CRM:** Implement dry-run and test HubSpot adapter, allowed fields, read-before-write and reconciliation. Test 429, conflict, timeout after write, credential error and replay.
6. **Email:** Implement approved send dependency, provider interface, SMTP test sink, pre-dispatch policy checks, durable sending marker and uncertain outcome reconciliation. Prove unapproved/rejected/expired sends cannot happen.
7. **n8n:** Create and export the five version-compatible workflow JSON files, without secrets. Import into pinned n8n instance, configure credentials and validate trigger, error and schedule behavior. Confirm actual import and executions.
8. **Reporting and release:** Add metrics, dashboard, CSV, retention, alerts, backup restore, load and E2E tests. Write operations runbook and demo script. Review P0 acceptance criteria and record gaps before production.

## First session task

Implement phase 1 only. Read the docs. Show the intended file tree and implementation plan, then create the scaffold, migrations, local Compose setup and test configuration. Run tests in the actual environment. Do not implement HubSpot or real email/LLM calls yet. At the end, report exact commands to launch the local environment and verify it. Wait for the developer to approve moving to phase 2.
