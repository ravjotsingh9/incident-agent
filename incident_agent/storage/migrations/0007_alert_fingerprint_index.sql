-- A resolved alert is found by its fingerprint. Without this index, each one reads the whole table.
-- It needs one lock on one table, so it cannot deadlock with an intake that still runs. New alerts wait until it ends.
CREATE INDEX IF NOT EXISTS alerts_fingerprint_idx ON alerts (fingerprint);
