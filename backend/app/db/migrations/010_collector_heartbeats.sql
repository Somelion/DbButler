-- Clarity (Sprint 10): one row per target per metrics collection cycle,
-- so the Time Machine can tell "nothing happened" from "nothing was
-- collected". A gap between two heartbeats longer than three intervals
-- means the collector (the backend) was down; a run of 'unreachable' rows
-- means the backend was up but could not connect to the database.
-- Additive only: a new table the previous backend never reads.
--   status            'ok'           the cycle connected (some queries may still have failed)
--                     'unreachable'  the connect failed, or the target was in connect backoff
--   interval_seconds  the collection_cycle interval when the row was written, so a later
--                     cadence change doesn't turn old history into false gaps (NULL = unknown)
CREATE TABLE IF NOT EXISTS collector_heartbeats (
    target_id        UUID NOT NULL REFERENCES targets(id) ON DELETE CASCADE,
    beat_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    status           TEXT NOT NULL,
    interval_seconds INTEGER
);

CREATE INDEX IF NOT EXISTS collector_heartbeats_target_beat_idx
    ON collector_heartbeats (target_id, beat_at);
