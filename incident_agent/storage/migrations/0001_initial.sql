CREATE TABLE IF NOT EXISTS investigations (
  id TEXT PRIMARY KEY,
  status TEXT NOT NULL,
  correlation_key TEXT NOT NULL,
  service TEXT NOT NULL,
  opened_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  claimed_by TEXT,
  lease_expires_at TIMESTAMPTZ,
  token_used INTEGER NOT NULL DEFAULT 0,
  cost_used DOUBLE PRECISION NOT NULL DEFAULT 0,
  verdict TEXT,
  provider_error TEXT,
  provider_attempts INTEGER NOT NULL DEFAULT 0,
  diagnosis TEXT,
  confidence DOUBLE PRECISION,
  cited_handles JSONB NOT NULL DEFAULT '[]'::jsonb,
  trace_context JSONB
);

CREATE TABLE IF NOT EXISTS alerts (
  alert_id TEXT PRIMARY KEY,
  fingerprint TEXT,
  service TEXT NOT NULL,
  payload JSONB NOT NULL,
  received_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  investigation_id TEXT REFERENCES investigations(id)
);

CREATE TABLE IF NOT EXISTS investigation_alerts (
  investigation_id TEXT NOT NULL REFERENCES investigations(id),
  alert_id TEXT NOT NULL REFERENCES alerts(alert_id),
  PRIMARY KEY (investigation_id, alert_id)
);

CREATE TABLE IF NOT EXISTS queue_jobs (
  id TEXT PRIMARY KEY,
  investigation_id TEXT NOT NULL REFERENCES investigations(id),
  available_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  locked_at TIMESTAMPTZ,
  locked_by TEXT
);

CREATE TABLE IF NOT EXISTS evidence (
  id TEXT PRIMARY KEY,
  investigation_id TEXT NOT NULL REFERENCES investigations(id),
  tool_name TEXT NOT NULL,
  args JSONB NOT NULL,
  payload JSONB NOT NULL,
  summary TEXT NOT NULL,
  observed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS hypotheses (
  id TEXT PRIMARY KEY,
  investigation_id TEXT NOT NULL REFERENCES investigations(id),
  statement TEXT NOT NULL,
  status TEXT NOT NULL,
  evidence_ids JSONB NOT NULL DEFAULT '[]'::jsonb
);

CREATE TABLE IF NOT EXISTS llm_turns (
  id TEXT PRIMARY KEY,
  investigation_id TEXT NOT NULL REFERENCES investigations(id),
  role TEXT NOT NULL,
  provider TEXT NOT NULL,
  model TEXT NOT NULL,
  input_tokens INTEGER NOT NULL,
  output_tokens INTEGER NOT NULL,
  cost DOUBLE PRECISION NOT NULL,
  started_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS service_dependencies (
  service TEXT NOT NULL,
  depends_on TEXT NOT NULL,
  kind TEXT NOT NULL,
  PRIMARY KEY (service, depends_on)
);

CREATE TABLE IF NOT EXISTS incident_notes (
  id TEXT PRIMARY KEY,
  service TEXT NOT NULL,
  cause TEXT NOT NULL,
  notes TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS changes (
  id TEXT PRIMARY KEY,
  service TEXT NOT NULL,
  kind TEXT NOT NULL,
  commit_sha TEXT,
  occurred_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS remediation_actions (
  id TEXT PRIMARY KEY,
  investigation_id TEXT NOT NULL REFERENCES investigations(id),
  mode TEXT NOT NULL,
  action TEXT NOT NULL,
  status TEXT NOT NULL,
  health_result TEXT,
  service TEXT,
  executed_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS policy_checks (
  id TEXT PRIMARY KEY,
  action_id TEXT NOT NULL REFERENCES remediation_actions(id),
  check_name TEXT NOT NULL,
  passed BOOLEAN,
  reason TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS approvals (
  id TEXT PRIMARY KEY,
  action_id TEXT NOT NULL REFERENCES remediation_actions(id),
  actor TEXT NOT NULL,
  decision TEXT NOT NULL,
  decided_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS diagnosis_feedback (
  id TEXT PRIMARY KEY,
  investigation_id TEXT NOT NULL REFERENCES investigations(id),
  rating TEXT NOT NULL,
  actor TEXT NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS audit_log (
  id TEXT PRIMARY KEY,
  at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  actor TEXT NOT NULL,
  investigation_id TEXT,
  event TEXT NOT NULL,
  detail JSONB NOT NULL
);

CREATE TABLE IF NOT EXISTS notification_outbox (
  id TEXT PRIMARY KEY,
  investigation_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  body JSONB NOT NULL,
  delivered_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS budget_ledger (
  investigation_id TEXT NOT NULL,
  role TEXT NOT NULL,
  provider TEXT NOT NULL,
  model TEXT NOT NULL,
  input_tokens INTEGER NOT NULL,
  output_tokens INTEGER NOT NULL,
  cost DOUBLE PRECISION NOT NULL
);

CREATE INDEX IF NOT EXISTS investigations_correlation_idx ON investigations (correlation_key, status);
CREATE INDEX IF NOT EXISTS queue_jobs_available_idx ON queue_jobs (available_at, locked_at);

-- Databases created before migrations were numbered may lack these columns.
ALTER TABLE investigations ADD COLUMN IF NOT EXISTS provider_attempts INTEGER NOT NULL DEFAULT 0;
ALTER TABLE investigations ADD COLUMN IF NOT EXISTS trace_context JSONB;
ALTER TABLE remediation_actions ADD COLUMN IF NOT EXISTS service TEXT;
ALTER TABLE remediation_actions ADD COLUMN IF NOT EXISTS executed_at TIMESTAMPTZ;
