-- EXPLAIN ANALYZE as a background job with a history (Queries → EXPLAIN
-- History, routers/explain.py). One row per run; pruned after RETENTION_DAYS
-- like query_analyses (scheduler.py::RETENTION_RULES).
--
-- Additive only: one new table. The previous backend never reads it and
-- keeps running EXPLAIN in the request (POST …/explain, still there).
--   status      pending | done | error
--   findings    the plan findings (app/explain_analysis.py), as JSON
--   created_by  who started it (username), for the history list
CREATE TABLE IF NOT EXISTS explain_runs (
    id                 UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    target_id          UUID NOT NULL REFERENCES targets(id) ON DELETE CASCADE,
    query              TEXT NOT NULL,
    status             TEXT NOT NULL DEFAULT 'pending',
    plan_text          TEXT,
    execution_time_ms  DOUBLE PRECISION,
    findings           JSONB,
    error              TEXT,
    created_by         TEXT,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at       TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS explain_runs_target_created_idx
    ON explain_runs (target_id, created_at DESC);
