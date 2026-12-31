-- Several alerts can share one investigation, so each alert records when it resolved.
ALTER TABLE alerts ADD COLUMN resolved_at TIMESTAMPTZ;
CREATE INDEX alerts_investigation_idx ON alerts (investigation_id);
