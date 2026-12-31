-- One remediator at a time works on an action. A claim that is not renewed expires.
ALTER TABLE remediation_actions ADD COLUMN claimed_by TEXT;
ALTER TABLE remediation_actions ADD COLUMN claim_expires_at TIMESTAMPTZ;
