-- Server logs and backup status (Sprint 15). Additive only: three new
-- tables and two new scheduler jobs. The previous backend never reads them,
-- so it runs unchanged against an upgraded store.

-- Where a target's server log is read from, one row per target (like
-- host_metric_sources). An uploaded file needs no row.
--   directory     a log directory mounted read-only into the backend, under
--                 SERVER_LOG_ROOT (default /pglogs). path is that directory.
--   pg_read_file  the server's current log file (pg_current_logfile), read
--                 over SQL with pg_read_binary_file — needs a role allowed to
--                 call it. path is unused.
-- format is the log_destination the files are written in: csvlog or
-- jsonlog (stderr logs have no fixed format and aren't parsed).
-- cursor_file / cursor_offset: how far the reader got, so each cycle reads
-- only what was appended. Written by routers/server_logs.py, read and
-- advanced by scheduler.py::_read_server_log.
CREATE TABLE IF NOT EXISTS log_sources (
    target_id          UUID PRIMARY KEY REFERENCES targets(id) ON DELETE CASCADE,
    kind               TEXT NOT NULL CHECK (kind IN ('directory', 'pg_read_file')),
    path               TEXT,
    format             TEXT NOT NULL CHECK (format IN ('csvlog', 'jsonlog')),
    cursor_file        TEXT,
    cursor_offset      BIGINT,
    last_read_ok       BOOLEAN,
    last_read_at       TIMESTAMPTZ,
    last_read_message  TEXT,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Events parsed from a server log (app/server_logs.py): deadlocks, lock
-- waits, temp files, checkpoints, autovacuum runs, FATAL/PANIC errors and
-- slow statements (with their auto_explain plan). Raw log lines are never
-- stored: statement text, plans and deadlock queries are kept with their
-- literals masked, and DETAIL/parameter lines (bind values) are dropped.
-- fingerprint makes re-reading the same lines (an upload repeated, a
-- reader restarted) a no-op. queryid comes from the log's query_id when
-- compute_query_id is on; query_shape is the masked statement normalised
-- for matching a pg_stat_statements entry without it.
CREATE TABLE IF NOT EXISTS log_events (
    id           BIGSERIAL PRIMARY KEY,
    target_id    UUID NOT NULL REFERENCES targets(id) ON DELETE CASCADE,
    occurred_at  TIMESTAMPTZ NOT NULL,
    kind         TEXT NOT NULL,
    severity     TEXT NOT NULL,
    pid          INTEGER,
    summary      TEXT NOT NULL,
    detail       JSONB,
    queryid      BIGINT,
    query_shape  TEXT,
    source       TEXT NOT NULL,
    fingerprint  TEXT NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (target_id, fingerprint)
);
CREATE INDEX IF NOT EXISTS log_events_target_time_idx ON log_events (target_id, occurred_at);
CREATE INDEX IF NOT EXISTS log_events_target_queryid_idx ON log_events (target_id, queryid) WHERE queryid IS NOT NULL;

-- Optional backup tool status per target (app/backup_status.py): a
-- pgBackRest or WAL-G exporter scraped directly, or an on-prem Prometheus
-- that scrapes one (instance = the exporter's instance label there).
-- stanza narrows a pgBackRest exporter that reports several. max_age_hours:
-- the Backup tile turns critical when the newest full or differential
-- backup is older. last_status is the newest reading (completion times,
-- stanza state), kept here rather than in metric_points: only the latest
-- one is ever shown. encrypted_token as in host_metric_sources.
CREATE TABLE IF NOT EXISTS backup_sources (
    target_id          UUID PRIMARY KEY REFERENCES targets(id) ON DELETE CASCADE,
    tool               TEXT NOT NULL CHECK (tool IN ('pgbackrest', 'walg')),
    kind               TEXT NOT NULL CHECK (kind IN ('exporter', 'prometheus')),
    url                TEXT NOT NULL,
    instance           TEXT,
    stanza             TEXT,
    encrypted_token    TEXT,
    max_age_hours      INTEGER NOT NULL DEFAULT 36 CHECK (max_age_hours > 0),
    last_status        JSONB,
    last_status_at     TIMESTAMPTZ,
    last_test_ok       BOOLEAN,
    last_test_at       TIMESTAMPTZ,
    last_test_message  TEXT,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Two new background jobs, editable on the Settings screen: the server log
-- reader every minute, the backup status every 5 minutes (only targets
-- with a source are read).
INSERT INTO scheduler_jobs (job_name, job_kind, interval_seconds) VALUES
    ('log_read_cycle', 'interval', 60),
    ('backup_status_cycle', 'interval', 300)
    ON CONFLICT (job_name) DO NOTHING;
