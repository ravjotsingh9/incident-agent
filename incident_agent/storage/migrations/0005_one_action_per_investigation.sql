-- One action per investigation. Only a retry sets an undecided action aside, as superseded.
ALTER TABLE remediation_actions ADD COLUMN superseded BOOLEAN NOT NULL DEFAULT FALSE;

UPDATE remediation_actions SET superseded = TRUE
WHERE status = 'blocked' AND reason = 'superseded by a retry';

-- Keep one row of each duplicate: running, then waiting for approval, then finished.
-- A duplicate that has not started must not start. One that runs still finishes or rolls back.
WITH ranked AS (
  SELECT id, ROW_NUMBER() OVER (
    PARTITION BY investigation_id
    ORDER BY
      CASE
        WHEN status IN ('executing', 'verifying_health') THEN 0
        WHEN status = 'awaiting_approval' THEN 1
        WHEN status = 'requested' THEN 3
        ELSE 2
      END,
      requested_at DESC, id
  ) AS place
  FROM remediation_actions WHERE NOT superseded
)
UPDATE remediation_actions AS duplicate
SET superseded = TRUE,
    reason = CASE WHEN status IN ('requested', 'awaiting_approval')
                  THEN 'duplicate of another action' ELSE reason END,
    status = CASE WHEN status IN ('requested', 'awaiting_approval') THEN 'blocked' ELSE status END
FROM ranked WHERE ranked.id = duplicate.id AND ranked.place > 1;

CREATE UNIQUE INDEX remediation_actions_one_per_investigation_idx
  ON remediation_actions (investigation_id) WHERE NOT superseded;
