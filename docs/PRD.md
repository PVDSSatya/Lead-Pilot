# LeadPilot AI — Product Requirements Document

**Version:** 1.0 · **Status:** Proposed MVP specification · **Date:** 14 December 2026  
**Product type:** Human-supervised B2B inbound lead automation  
**Audience:** Product owner, developer, AI coding agent, QA engineer, agency client

## 1. Executive summary

LeadPilot AI transforms inbound sales inquiries into validated, prioritized, reviewable prospects. It captures inquiries from a website or connected form, deduplicates contacts and submissions, extracts buying signals using an LLM, calculates a transparent qualification score, drafts a personalized reply, and routes the proposed CRM update and email to an authorized reviewer. Once approved, it synchronizes the contact to HubSpot and, if separately authorized, sends the approved reply through a connected email provider. It records every outcome and surfaces failures rather than hiding them.

**Value proposition:** Respond to qualified inquiries faster without letting AI invent facts, send unapproved messages, overwrite valuable CRM records or silently lose leads.

**MVP positioning:** An internal sales operations assistant for a single small B2B agency or SaaS team. The initial customer uses HubSpot and receives inbound inquiries. Deploy one isolated installation per client. A portfolio demo uses synthetic prospects and a sandbox or test CRM.

## 2. Problem and opportunity

Sales teams receive inconsistent form submissions, manually check whether prospects are worth pursuing, copy information into CRM systems and write similar replies. Delays, duplicate contacts and inconsistent qualification make follow-up unreliable. Unsupervised AI introduces additional risks: hallucinated budgets, unauthorized CRM edits, privacy leaks and inappropriate automated messages.

LeadPilot solves the repetitive processing steps while keeping commercial judgment and external side effects under human control. It is not a scraping, cold outreach, autonomous negotiation or spam engine.

## 3. Goals and success metrics

The following are proposed pilot targets, not validated results or guarantees. Measure a one-week manual baseline before rollout, then review after 100 valid inquiries or four weeks, whichever comes later.

| Metric | Definition | MVP target |
|---|---|---|
| Processing latency | p95 from durable intake to review-ready, excluding human wait and declared provider outage | ≤ 60 seconds under 10 concurrent submissions |
| Capture integrity | Durably recorded submissions / acknowledged submissions | 100% |
| Qualification agreement | Human agreement with recommended tier / labeled valid inquiries | ≥ 85% on at least 100 representative cases |
| CRM duplicate creation | New duplicate CRM contacts caused by replay | 0 in replay/concurrency tests |
| Approval compliance | External CRM writes and sends with valid matching approval / all such actions | 100% |
| CRM sync success | Approved CRM actions completed within 24 hours / approved CRM actions, including provider failures | ≥ 99% pilot target |
| Review time | Median time actively spent reviewing one inquiry | ≤ 2 minutes |
| Manual workload | Reduction in processing minutes per valid lead vs baseline | ≥ 50% |
| Follow-up performance | Sent messages / approved send actions; report reply and meeting rates separately where manually recorded | Track, no conversion promise |

Non-goals: replacing sales staff; guaranteed conversion uplift; perfect email deliverability; autonomous external web research; complex enterprise enrichment; financial or demographic profiling.

## 4. Users and permissions

| Persona | Need | Allowed actions |
|---|---|---|
| Prospect | Submit inquiry, receive a relevant response | Public form only |
| Sales reviewer | Inspect evidence, adjust draft, approve or reject | View assigned review queue, decide on proposed actions, report sent/replied outcome |
| Sales admin | Manage rules and exceptions | Reviewer rights, version ICP, configure integrations, reconcile jobs, export metrics and initiate retention requests |
| System worker | Execute bounded automation | Internal endpoints only; no arbitrary tools or unapproved external writes |

MVP: all authorized reviewers share one workspace queue. Admin invites named accounts; no public registration. The business supplies the ideal customer profile (ICP), routing rules, sender identity and permitted communication purpose.

## 5. Scope and priorities

| Capability | Priority | Release boundary |
|---|---|---|
| Website/form webhook capture, API intake | P0 | One generic form contract |
| Syntax validation, normalization, idempotency, contact dedupe | P0 | No guessed identity merges |
| AI extraction and evidence-based deterministic scoring | P0 | One provider adapter; configurable rubric |
| Human review, edit, approve, reject, expiry | P0 | Authenticated review page, immutable approval snapshot |
| HubSpot contact lookup and approved upsert | P0 | Contact only, safe property allowlist |
| Personalized email draft | P0 | Draft from observed inquiry facts |
| Approved follow-up delivery and send history | P0 | SMTP or one email API; explicit opt-in action; demo defaults to dry-run |
| Retries, dead-letter queue, audit trail | P0 | Operator reconciliation for uncertain sends |
| Basic dashboard and CSV | P0 | Inquiry counts, tiers, approvals, outcome latency, failures |
| Reminder for unanswered inquiry | P1 | Internal reminder only; new email requires new approval |
| Optional MX lookup, company enrichment | P1 | Evidence source and timestamp required |
| Slack/Teams review notifications, deal creation | P1 | Separate scoped approval for deals |
| Multi-tenant SaaS, OAuth onboarding, billing, sequences | P2 | Separate design and licensing review |

## 6. End-to-end experience

```mermaid
flowchart TD
  A[Inbound form] --> B[Validate and persist]
  B --> C{Valid?}
  C -- No --> D[Invalid or quarantined]
  C -- Yes --> E[Deduplicate and queue]
  E --> F[AI extraction]
  F --> G[Deterministic score and reply draft]
  G --> H[Authenticated human review]
  H -- Reject or expire --> I[No external write]
  H -- Approve CRM --> J[CRM contact sync]
  J --> K{Send also approved?}
  K -- No --> L[Complete: CRM only]
  K -- Yes --> M[Check contact permission and approved snapshot]
  M --> N[Send exact approved email]
  N --> O[Record outcome and metrics]
  J -- Failure --> P[Retry or reconcile]
  N -- Uncertain outcome --> P
```

1. A prospect submits name, work email, company, inquiry text and optional budget/timeline. The form records a privacy notice version and declared communication permission. The API returns a submission reference only after persistence.
2. Python normalizes the email and checks required fields, limits and explicit spam signals. An exact source-event replay returns the original reference. A fresh inquiry from an existing contact remains a distinct inquiry linked to that contact.
3. The model extracts facts with source references and produces a draft. Python validates the evidence, applies the versioned rubric and determines the tier. If the AI fails, the lead is flagged for manual review rather than discarded.
4. A reviewer sees the original inquiry, score explanation, data quality flags, CRM lookup summary, proposed contact fields, draft and permission status. They edit or reject, or approve CRM sync with an optional explicit email send selection.
5. A job writes the approved CRM changes, then a separate dependent job sends the approved email if eligible. The UI displays real states, including partial completion and unknown delivery outcome.
6. Reports show workflow volume, timing and delivery status. A new inquiry or revised approved draft requires a new review.

## 7. Functional requirements and acceptance criteria

| ID | Requirement | Acceptance criteria |
|---|---|---|
| FR-01 | Durable lead intake | Valid source request with stable event ID returns 202 after DB commit; unavailable DB returns 503; identical replay returns same ID. Changed payload for same source event returns 409. |
| FR-02 | Validation | Missing/invalid email, oversize message or disallowed source fails with safe reason; no LLM call or CRM write for rejected input. Email syntax is not proof of mailbox ownership. |
| FR-03 | Identity deduplication | Case-normalized email identifies a single local contact; simultaneous identical emails cannot create duplicate local contacts; separate event IDs create separate inquiries. |
| FR-04 | AI extraction | Output matches a strict schema, facts cite provided fields and unknowns remain null. Malformed output retries once then routes to manual review. |
| FR-05 | Scoring | Same validated facts and rubric version produce same score/tier; each component contributes a bounded number of points; missing information never becomes a fabricated positive signal. |
| FR-06 | CRM read | Look up by approved contact email before review where possible; if CRM is unavailable, show a warning and defer definitive lookup to sync. |
| FR-07 | Draft | A plain-text subject/body is generated from the inquiry; no invented results, pricing, customer names or promises; no send capability in the model. |
| FR-08 | Approval | An authenticated reviewer approves the exact versioned contact payload and optional email payload; stale revision or double decision returns 409; expiry and actor recorded. |
| FR-09 | CRM write | Without approval, zero writes. Approved job updates existing contact or creates one if absent; conflicting identity or changed CRM-owned fields routes to operator review. |
| FR-10 | Follow-up | Send requires approved CRM completion, approved exact recipient/subject/body, current permission and non-suppressed recipient. On ambiguous provider result, no blind resend. |
| FR-11 | Retry/reconciliation | Temporary failures back off with bounded attempts; permanent failures and unknown sends are visible with a reason; admin replay uses original idempotency key and approval validity check. |
| FR-12 | Dashboard | Filter by date, status, tier and source; display approval queue, failed jobs, CRM-only and email outcomes; CSV is permission restricted and safe for spreadsheet opening. |
| FR-13 | Audit | Log transitions, versioned rubric/model, decision actor, correlation ID, approved payload hash and provider reference without credentials or raw PII in logs. |
| FR-14 | Privacy | Delete or anonymize records per retention policy and block queued work on deletion/suppression; admin can export a contact's data. External deletions handled explicitly. |
| FR-15 | Manual fallback | Reviewer can enter supported facts and draft when AI is unavailable; record human provenance and use the same approval controls. |

## 8. Qualification model (version ICP-001)

Default example ICP: small B2B businesses requesting website development, AI automation or integration services. This is an assumption to customize for each client. Only business-relevant attributes are scored; never use protected characteristics, personal demographics or proxies for them. A free email domain alone is not a disqualifier.

| Factor | Max | Full / partial / zero criteria |
|---|---:|---|
| Service fit | 30 | Direct in-scope request 30; adjacent request 15; unknown/out-of-scope 0 |
| Buying intent | 25 | Explicit quote/demo/project request 25; exploratory 12; unknown/other 0 |
| Budget fit | 20 | Explicitly meets client minimum 20; explicit lower but negotiable 10; unknown or incompatible 0 |
| Timeline | 15 | ≤ 30 days 15; 31–90 days 8; later/unknown 0 |
| Decision role | 10 | Explicit decision-maker 10; explicit influencer 5; unknown 0 |
| Total | 100 | Sum, never LLM-generated total |

Hot: 75–100; Warm: 45–74; Cold: 0–44. Independently flag unknown critical facts, suspect evidence, and low confidence as `needs_review`; all tiers still require review. Explicit spam, unsubscribe and security abuse go to quarantine/suppression, not automatic sales follow-up. For the demo, minimum budget is USD 1,000; compare only explicitly known USD amounts (other currencies require reviewer input or configured conversion). No currency guessing.

Example: prospect requests a website automation quote, budget USD 2,000, start in 20 days, role unknown. Score = 30 + 25 + 20 + 15 + 0 = 90 (Hot). Review still required. Budget absent would reduce this to 70 (Warm), not imply inability to pay.

## 9. User interface specification

| Screen | Content / behavior |
|---|---|
| Sign-in | Named accounts, secure session, no public reviewer registration |
| Overview | Counts by tier/status, pending reviews, failed jobs, p95 intake latency, date filter |
| Review queue | Inquiry ID, source, company, tier, score, flags, age, reviewer; newest/oldest and tier sorting |
| Lead detail | Source text, extracted facts/evidence, component breakdown, prior CRM context, proposed contact diff, draft, communication status, audit timeline |
| Decision dialog | Explicit CRM action checkbox (required for approval); independent email checkbox disabled if permission unknown; exact recipient and text preview; approve/reject with reason |
| Job monitor | Failure category, attempts, next retry, CRM ID, provider reference, reconciliation action for admins |
| Settings | ICP version, minimum budget, sender, contact property allowlist, retention period, dry-run and kill switches; secrets not shown |
| Reports | Counts by received date, valid/invalid, unique contacts, tiers, decision and send outcomes, median review time; CSV export |

Accessibility: keyboard navigation, visible focus, semantic labels, non-color status indicators, screen-reader-readable validation errors. Mobile-responsive review page. No custom React UI required for MVP: server-rendered FastAPI/Jinja templates are sufficient; React dashboard is optional later.

## 10. State and decision model

Inquiry status: `received`, `invalid`, `quarantined`, `queued`, `processing`, `needs_review`, `pending_review`, `approved`, `rejected`, `expired`, `crm_synced`, `completed`, `failed`.

Typical valid path: received → queued → processing → pending_review → approved → crm_synced → completed. Needs_review → pending_review after reviewer correction. Rejected/expired records have no external actions. Permanent job failure sets failed; an admin may reopen for fresh approval, or retry the same still-valid approved action where safe. Completed can be CRM-only or email sent, distinguish via job history. Unknown send status is not completed; reconcile before closing.

Approval is one immutable decision per inquiry revision. Edits increment revision, supersede previous undecided proposals, and invalidate unsent actions tied to old versions. Once a side-effect job is in flight, edits cannot silently change its payload; an operator must reconcile and create a new review if necessary. Approval expires after 48 hours by default; check at each external action. A send in flight cannot be recalled.

## 11. Non-functional requirements

| Area | Requirement / target |
|---|---|
| Reliability | Durable acceptance, transactional job creation, at-least-once execution and idempotent external actions where possible; never claim exactly-once SMTP delivery |
| Capacity | Initial 1,000 valid inquiries/month and bursts of 10 concurrent submissions; load-test before increasing |
| Security | TLS, least privilege, encrypted secrets/storage, server-side authorization, CSRF protection, input bounds, rate limiting, audit and backups |
| Privacy | Minimize PII sent to model, redact logs, configure retention (default 90 days raw inquiry data; 180 days minimal audit metadata), verify business/legal basis by jurisdiction |
| Availability | Pilot target 99.5% monthly service availability, excluding planned maintenance; monitor externally |
| Recovery | Proposed RPO 24h, RTO 4h; nightly encrypted backup, test restoration monthly |
| Maintainability | Versioned workflows, migrations, provider interfaces, test fixtures, pinned dependencies, documented configuration |
| Observability | Structured correlation IDs, job backlog age, failure rate, provider error category, latency, token/cost estimates |

## 12. Risks and mitigations

| Risk | Mitigation |
|---|---|
| Prompt injection from prospect | Treat text as untrusted data; no LLM tool execution, schema and evidence verification, human approval |
| Duplicate CRM contacts | Unique email, read-before-write/upsert using supported identifier, serialized sync per contact and conflict handling |
| Duplicate emails | Stable action key, provider idempotency where available; uncertain send enters reconciliation rather than retry |
| Hallucinated qualifications | Exact evidence excerpts, deterministic rubric, labeled evaluation, unknown values remain unknown |
| Rate limits/outage | Durable queue, Retry-After, capped retry schedule, alert and operator recovery |
| Unwanted communication | Permission and suppression checks immediately before send, explicit reviewer selection, dry-run default |
| CRM overwrites | Allowlist, compare current CRM snapshot, avoid null overwrite, do not change owner/lifecycle automatically |
| Licensing or provider tier restrictions | Check current n8n commercial licensing and CRM/email entitlements before selling hosted access; use client-owned deployment initially |

## 13. Implementation milestones

Suggested four-week solo-developer plan (roughly 10–15 focused hours per week; actual duration depends on experience and integration access).

| Milestone | Deliverables | Exit gate |
|---|---|---|
| Week 1 — foundation | Repo, local Docker, migrations, intake, validation, dedupe, synthetic fixtures | Replays and concurrent requests pass |
| Week 2 — AI pipeline | LLM adapter, evidence checks, scoring, draft, review UI, manual fallback | Gold fixtures pass; no external credentials in model |
| Week 3 — integrations | Approval transaction, HubSpot adapter, email adapter, durable retry, error workflow | CRM test account success and uncertain-send test pass |
| Week 4 — hardening | Dashboard, permission tests, backup restore, security checks, demo and runbook | Release checklist signed; dry-run pilot ready |

Dependencies: test HubSpot portal and write scopes, email provider and verified sender, LLM API account, hosting and domain, approved ICP and privacy notice. Do not use real prospect data during initial development.

## 14. Release gate and definition of done

- P0 acceptance criteria FR-01–15 pass with evidence; no unresolved critical security or data integrity failures.
- Run unit, integration, concurrency, prompt injection and outage tests. Demonstrate rejection and approval paths.
- Evaluate at least 100 synthetic or appropriately authorized labeled inquiries before measuring tier agreement; investigate disagreements.
- Verify actual HubSpot field mapping and API entitlement against chosen portal; verify test delivery and unsubscribe/suppression behavior.
- Restore a backup into a clean environment, document rollback and test emergency pause.
- Record limitations and obtain business owner sign-off on scoring, data retention, sender identity and follow-up policy.

## 15. Decisions requiring client confirmation

MVP defaults are proposals: one client per instance, HubSpot contacts only, generic website intake, USD budget minimum, draft plain-text email, approval TTL 48h, no automatic outbound campaigns, no enrichment, no paid data sources. Choose email provider, LLM model, deployment region, user authentication provider, retention policy, production traffic, CRM ownership rules and ICP before deployment. Proposed metrics are not actual performance evidence.

Implementation details and official reference links are in `TECHNICAL_DOCUMENTATION.md`; initial schema and an agent build guide accompany this PRD.
