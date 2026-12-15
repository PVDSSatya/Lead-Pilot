# LeadPilot AI — specification package

Human-supervised inbound lead qualification engine using n8n, Python/FastAPI, HubSpot, an LLM API and PostgreSQL.

## Start here

- `PRD.md` — product scope, requirements, acceptance criteria and milestones.
- `TECHNICAL_DOCUMENTATION.md` — architecture, API contracts, workflow recipes, scoring, integration, tests and runbook.
- `schema.sql` — proposed initial PostgreSQL DDL; convert to a migration and test.
- `AGENT_BUILD_GUIDE.md` — master prompt and staged implementation instructions for an AI coding agent.

Create an empty Git repository, copy these documents into it, and use the agent guide to begin with foundation only. Keep all external actions in dry-run until the approval system and provider integration tests pass.

This is a design and implementation planning package, not an application. No actual CRM, email, LLM or n8n account was connected, no migrations were executed, and no workflow exports or runnable application code are included. Provider versions, credentials, client ICP, communication policy, retention and deployment choices must be confirmed before production.
