-- First, in the order in which an alert is stored. An intake that still runs could deadlock with this otherwise.
LOCK TABLE alerts, investigations IN ACCESS EXCLUSIVE MODE;
-- Nothing ever read these. An installed `vector` extension stays, because another schema can use it.
ALTER TABLE evidence DROP COLUMN IF EXISTS embedding;
ALTER TABLE incident_notes DROP COLUMN IF EXISTS embedding;
-- `alerts.investigation_id` holds the same pairs.
DROP TABLE IF EXISTS investigation_alerts;
DROP TABLE IF EXISTS changes;
DROP TABLE IF EXISTS budget_ledger;
