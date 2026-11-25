-- Host and I/O metrics, local by default (Sprint 14). Additive only: one new
-- configuration table and a data fix on ai_settings. The previous backend
-- never reads host_metric_sources, so it runs unchanged against an upgraded
-- store.

-- Optional host metrics source for a target, one row per target (like
-- pgbouncer_connections): a node_exporter scraped directly (url is its
-- /metrics address), or an on-prem Prometheus (url is its base address and
-- instance the node_exporter's instance label there). mountpoint picks the
-- filesystem for disk free/total; NULL means "the one holding the data
-- directory" (longest mount prefix of SHOW data_directory), else "/".
-- encrypted_token is an optional bearer token, Fernet-encrypted like target
-- passwords (app/crypto.py) and never returned by the API. Written by
-- routers/host_metrics.py, read by scheduler.py::_collect_host_metrics,
-- which stores the readings in metric_points (host_* metrics).
CREATE TABLE IF NOT EXISTS host_metric_sources (
    target_id          UUID PRIMARY KEY REFERENCES targets(id) ON DELETE CASCADE,
    kind               TEXT NOT NULL CHECK (kind IN ('node_exporter', 'prometheus')),
    url                TEXT NOT NULL,
    instance           TEXT,
    mountpoint         TEXT,
    encrypted_token    TEXT,
    last_test_ok       BOOLEAN,
    last_test_at       TIMESTAMPTZ,
    last_test_message  TEXT,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Two new background jobs, editable on the Settings screen like the others.
-- Postgres I/O counters (pg_stat_io, WAL, checkpoints) every 5 minutes;
-- host metrics every minute (only targets with a host source are scraped).
INSERT INTO scheduler_jobs (job_name, job_kind, interval_seconds) VALUES
    ('io_stats_cycle', 'interval', 300),
    ('host_metrics_cycle', 'interval', 60)
    ON CONFLICT (job_name) DO NOTHING;

-- Local by default: a fresh store is created with provider 'gemini'
-- (schema.sql, frozen). Gemini can't have been in use without an API key,
-- so every such row switches to the local provider; an install where an
-- admin entered a Gemini key keeps it. New rows (there are none — one row,
-- id 1) default to local too.
ALTER TABLE ai_settings ALTER COLUMN provider SET DEFAULT 'local';
UPDATE ai_settings
SET provider = 'local', model_name = 'llama3.1', updated_at = now()
WHERE provider = 'gemini' AND encrypted_api_key IS NULL;
