-- LeadPilot AI v1.0: proposed initial PostgreSQL schema (16+).
-- Review and convert to Alembic migration. Not executed or production-tested.
BEGIN;
CREATE TABLE icp_versions (
 id text PRIMARY KEY, config jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE reviewers (
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(), email text NOT NULL UNIQUE,
 identity_subject text UNIQUE, password_hash text,
 role text NOT NULL CHECK (role IN ('reviewer','admin')),
 active boolean NOT NULL DEFAULT true, created_at timestamptz NOT NULL DEFAULT now(),
 CHECK (identity_subject IS NOT NULL OR password_hash IS NOT NULL)
);
CREATE TABLE contacts (
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(), email_normalized text UNIQUE,
 display_name text, company text, hubspot_id text UNIQUE,
 communication_permission text NOT NULL DEFAULT 'unknown' CHECK (communication_permission IN ('allowed','denied','unknown')),
 suppressed boolean NOT NULL DEFAULT false, erased_at timestamptz,
 created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
 CHECK (email_normalized IS NOT NULL OR erased_at IS NOT NULL)
);
CREATE TABLE inquiries (
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(), contact_id uuid NOT NULL REFERENCES contacts(id),
 source text NOT NULL, source_event_id text NOT NULL, request_hash char(64),
 raw_payload jsonb, privacy_notice_version text, revision int NOT NULL DEFAULT 1 CHECK (revision>0),
 status text NOT NULL CHECK (status IN ('received','invalid','quarantined','queued','processing','needs_review','pending_review','approved','rejected','expired','crm_synced','completed','failed')),
 received_at timestamptz NOT NULL DEFAULT now(), review_ready_at timestamptz,
 updated_at timestamptz NOT NULL DEFAULT now(), UNIQUE(source,source_event_id)
);
CREATE TABLE assessments (
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(), inquiry_id uuid NOT NULL REFERENCES inquiries(id),
 revision int NOT NULL CHECK (revision>0), rubric_version text NOT NULL REFERENCES icp_versions(id),
 model_id text, prompt_version text, facts jsonb, evidence jsonb, score_parts jsonb,
 score smallint CHECK (score BETWEEN 0 AND 100), tier text CHECK (tier IN ('hot','warm','cold')),
 flags jsonb NOT NULL DEFAULT '[]', proposed_payload jsonb,
 edited_by uuid REFERENCES reviewers(id), created_at timestamptz NOT NULL DEFAULT now(),
 UNIQUE(inquiry_id,revision),
 CHECK ((score IS NULL AND tier IS NULL) OR (score IS NOT NULL AND tier IS NOT NULL AND
 tier=CASE WHEN score>=75 THEN 'hot' WHEN score>=45 THEN 'warm' ELSE 'cold' END))
);
CREATE TABLE approvals (
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(), inquiry_id uuid NOT NULL, revision int NOT NULL,
 reviewer_id uuid NOT NULL REFERENCES reviewers(id), decision text NOT NULL CHECK (decision IN ('approve','reject')),
 approve_crm boolean NOT NULL DEFAULT false, approve_email boolean NOT NULL DEFAULT false,
 snapshot jsonb, snapshot_hash char(64), reason text NOT NULL,
 decided_at timestamptz NOT NULL DEFAULT now(), expires_at timestamptz NOT NULL,
 revoked_at timestamptz,
 UNIQUE(inquiry_id,revision), UNIQUE(id,inquiry_id,revision),
 FOREIGN KEY (inquiry_id,revision) REFERENCES assessments(inquiry_id,revision),
 CHECK (expires_at>decided_at),
 CHECK ((decision='approve' AND approve_crm AND snapshot IS NOT NULL AND snapshot_hash IS NOT NULL)
 OR (decision='reject' AND NOT approve_crm AND NOT approve_email))
);
CREATE TABLE jobs (
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(), inquiry_id uuid NOT NULL REFERENCES inquiries(id),
 revision int NOT NULL CHECK (revision>0), approval_id uuid,
 kind text NOT NULL CHECK (kind IN ('qualify','crm_sync','email_send')),
 action_key text NOT NULL UNIQUE, depends_on uuid REFERENCES jobs(id),
 status text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','leased','sending','retry_wait','succeeded','dead','unknown','cancelled')),
 payload jsonb, payload_hash char(64), attempts int NOT NULL DEFAULT 0 CHECK (attempts>=0),
 max_attempts int NOT NULL DEFAULT 5 CHECK (max_attempts>0),
 run_after timestamptz NOT NULL DEFAULT now(), lease_token uuid, leased_until timestamptz,
 provider_reference text, outcome text, last_error_code text,
 created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
 FOREIGN KEY (approval_id,inquiry_id,revision) REFERENCES approvals(id,inquiry_id,revision),
 CHECK ((kind='qualify' AND approval_id IS NULL) OR (kind IN ('crm_sync','email_send') AND approval_id IS NOT NULL AND payload_hash IS NOT NULL)),
 CHECK (kind<>'email_send' OR depends_on IS NOT NULL),
 CHECK (depends_on IS NULL OR depends_on<>id),
 CHECK (attempts<=max_attempts),
 CHECK (status NOT IN ('leased','sending') OR (lease_token IS NOT NULL AND leased_until IS NOT NULL))
);
CREATE TABLE audit_events (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, inquiry_id uuid REFERENCES inquiries(id), job_id uuid REFERENCES jobs(id),
 actor_type text NOT NULL CHECK (actor_type IN ('system','reviewer','admin','source')),
 actor_id text, event_type text NOT NULL, correlation_id text NOT NULL,
 metadata jsonb NOT NULL DEFAULT '{}', created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX inquiries_queue_idx ON inquiries(status,received_at);
CREATE INDEX inquiries_contact_idx ON inquiries(contact_id,received_at);
CREATE INDEX jobs_due_idx ON jobs(kind,run_after) WHERE status IN ('queued','retry_wait');
CREATE INDEX jobs_lease_idx ON jobs(leased_until) WHERE status IN ('leased','sending');
CREATE INDEX audit_inquiry_idx ON audit_events(inquiry_id,created_at);
CREATE INDEX audit_retention_idx ON audit_events(created_at);
-- App transaction/policy enforcement still required: immutable approvals except
-- revocation and controlled retention redaction; approved decision and correct
-- action flags; exact payload hash; valid expiry, current revision, dependency
-- same approval and CRM kind, suppression and lease fencing. Database FKs alone
-- do not enforce those cross-row rules. Implement and test them in services.
-- For erasure, revoke approvals/cancel jobs first, redact sensitive snapshots
-- and associated hashes in a privileged retention transaction; adapt approval
-- constraints via a reviewed redaction design or delete expired rows in FK order.
-- Restrict audit INSERT to application role, UPDATE/DELETE to retention role.
COMMIT;
