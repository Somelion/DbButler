-- History and baselines (Sprint 13). Additive only: nullable columns and one
-- new table. The previous backend names its columns explicitly in every
-- INSERT and SELECT, so it keeps running unchanged against an upgraded store
-- (its rows simply leave the new columns NULL).

-- Query History's deeper per-query counters. The last_* columns are the
-- cumulative baseline (summed per queryid, like last_calls); NULL on rows
-- recorded before this migration, or when the target's pg_stat_statements
-- version doesn't have the column. last_sumsq_exec_ms is the sum of squared
-- execution times, rebuilt from stddev and mean, so an interval's stddev can
-- be computed from two baselines (app/query_history_delta.py).
ALTER TABLE tracked_queries ADD COLUMN IF NOT EXISTS last_sumsq_exec_ms DOUBLE PRECISION;
ALTER TABLE tracked_queries ADD COLUMN IF NOT EXISTS last_total_plan_ms DOUBLE PRECISION;
ALTER TABLE tracked_queries ADD COLUMN IF NOT EXISTS last_shared_blks_hit BIGINT;
ALTER TABLE tracked_queries ADD COLUMN IF NOT EXISTS last_shared_blks_read BIGINT;
ALTER TABLE tracked_queries ADD COLUMN IF NOT EXISTS last_temp_blks_written BIGINT;

-- The same counters per interval. NULL when either end of the interval
-- didn't have them.
ALTER TABLE query_stat_snapshots ADD COLUMN IF NOT EXISTS stddev_exec_ms DOUBLE PRECISION;
ALTER TABLE query_stat_snapshots ADD COLUMN IF NOT EXISTS mean_plan_ms DOUBLE PRECISION;
ALTER TABLE query_stat_snapshots ADD COLUMN IF NOT EXISTS shared_blks_hit BIGINT;
ALTER TABLE query_stat_snapshots ADD COLUMN IF NOT EXISTS shared_blks_read BIGINT;
ALTER TABLE query_stat_snapshots ADD COLUMN IF NOT EXISTS temp_blks_written BIGINT;

-- Index usage as DbButler observed it, one row per index per day. scans is
-- the number of index scans counted that day (the idx_scan delta between
-- readings; after a statistics reset, the scans since the reset); idx_scan is
-- the last cumulative reading, the baseline for the next delta. Because the
-- deltas are stored, "0 scans in 90 days" survives pg_stat_reset(), which
-- sets every idx_scan back to 0. Written by the table metrics job
-- (scheduler.py::_record_index_usage), read by the unused-index check
-- (app/index_usage_history.py). Kept for INDEX_USAGE_RETENTION_DAYS.
CREATE TABLE IF NOT EXISTS index_usage_snapshots (
    target_id    UUID NOT NULL REFERENCES targets(id) ON DELETE CASCADE,
    schema_name  TEXT NOT NULL,
    table_name   TEXT NOT NULL,
    index_name   TEXT NOT NULL,
    day          DATE NOT NULL,
    scans        BIGINT NOT NULL DEFAULT 0,
    idx_scan     BIGINT NOT NULL,
    PRIMARY KEY (target_id, schema_name, index_name, day)
);

CREATE INDEX IF NOT EXISTS index_usage_snapshots_target_day_idx
    ON index_usage_snapshots (target_id, day);
