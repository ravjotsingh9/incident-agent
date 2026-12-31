-- Leases, bounded attempts, structured diagnosis, and an explicit closed state.
ALTER TABLE investigations ADD COLUMN closed_at TIMESTAMPTZ;
ALTER TABLE investigations ADD COLUMN lease_token TEXT;
ALTER TABLE investigations ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0;
ALTER TABLE investigations ADD COLUMN remediation_attempts INTEGER NOT NULL DEFAULT 0;
ALTER TABLE investigations ADD COLUMN diagnosis_detail JSONB;
ALTER TABLE investigations ADD COLUMN confidence_facts JSONB;
ALTER TABLE investigations ADD COLUMN alert_state TEXT NOT NULL DEFAULT 'firing';
ALTER TABLE investigations ADD COLUMN outcome_reason TEXT;

UPDATE investigations SET closed_at = NOW()
WHERE status IN ('closed', 'unresolved', 'budget_stopped', 'provider_failed');

-- One open investigation per fingerprint. Close older duplicates before adding the index.
UPDATE investigations AS duplicate
SET status = 'closed', closed_at = NOW(), outcome_reason = 'duplicate of an older open investigation'
WHERE duplicate.closed_at IS NULL
  AND EXISTS (
    SELECT 1 FROM investigations AS kept
    WHERE kept.correlation_key = duplicate.correlation_key
      AND kept.closed_at IS NULL
      AND (kept.opened_at, kept.id) < (duplicate.opened_at, duplicate.id)
  );

CREATE UNIQUE INDEX investigations_open_correlation_idx
  ON investigations (correlation_key) WHERE closed_at IS NULL;
CREATE INDEX investigations_status_idx ON investigations (status, opened_at);
CREATE UNIQUE INDEX queue_jobs_investigation_idx ON queue_jobs (investigation_id);

ALTER TABLE alerts ADD COLUMN alert_name TEXT;

-- Actions keep the values they replaced, so a rollback can restore them.
ALTER TABLE remediation_actions ADD COLUMN prior_values JSONB;
ALTER TABLE remediation_actions ADD COLUMN reason TEXT;
ALTER TABLE remediation_actions ADD COLUMN requested_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
CREATE INDEX remediation_actions_investigation_idx ON remediation_actions (investigation_id);
CREATE INDEX remediation_actions_service_idx ON remediation_actions (service, executed_at);

ALTER TABLE policy_checks ADD COLUMN stage TEXT NOT NULL DEFAULT 'request';
ALTER TABLE policy_checks ADD COLUMN position INTEGER NOT NULL DEFAULT 0;
CREATE INDEX policy_checks_action_idx ON policy_checks (action_id);
CREATE INDEX approvals_action_idx ON approvals (action_id);

CREATE INDEX evidence_investigation_idx ON evidence (investigation_id);
CREATE INDEX llm_turns_investigation_idx ON llm_turns (investigation_id);
CREATE INDEX hypotheses_investigation_idx ON hypotheses (investigation_id);
CREATE INDEX audit_log_investigation_idx ON audit_log (investigation_id, at);

-- Delivery is tracked per channel, so one failing channel does not repeat another.
ALTER TABLE notification_outbox ADD COLUMN seq BIGSERIAL;
ALTER TABLE notification_outbox ADD COLUMN created_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
CREATE UNIQUE INDEX notification_outbox_seq_idx ON notification_outbox (seq);
CREATE INDEX notification_outbox_pending_idx ON notification_outbox (seq) WHERE delivered_at IS NULL;

CREATE TABLE notification_deliveries (
  notification_id TEXT NOT NULL REFERENCES notification_outbox(id),
  channel TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',
  attempts INTEGER NOT NULL DEFAULT 0,
  next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  last_error TEXT,
  PRIMARY KEY (notification_id, channel)
);
