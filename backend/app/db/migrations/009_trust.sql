-- Trust (Sprint 9): per-target read-only mode, the monitoring role's
-- privileges as seen at the last connection test, and a record of every
-- index DROP run from DbButler with the DDL that recreates it. Additive
-- only: new columns have defaults or are nullable, and the previous backend
-- never reads them or the new table.

-- When true, every write action against this target (Apply, VACUUM,
-- ANALYZE, cancel/terminate a session, stats resets, Undo) is refused by
-- the backend and hidden in the UI. Off by default, so an existing
-- connection keeps working exactly as before.
ALTER TABLE targets ADD COLUMN IF NOT EXISTS read_only BOOLEAN NOT NULL DEFAULT false;

-- What the role DbButler logs in as could do at the last successful
-- connection test (app/pg_probe.py). NULL = not tested since this column
-- was added (or the check itself failed).
ALTER TABLE targets ADD COLUMN IF NOT EXISTS role_is_superuser BOOLEAN;
ALTER TABLE targets ADD COLUMN IF NOT EXISTS role_has_pg_monitor BOOLEAN;

-- One row per change DbButler ran that can be reversed. Today that is
-- DROP INDEX CONCURRENTLY (Index Advisor Apply, Index Testing Drop): the
-- index definition is read with pg_get_indexdef() and saved here before the
-- DROP runs, so "Undo" can recreate it.
--   status  'pending'  saved, DROP not finished yet (or the backend died mid-way)
--           'applied'  DROP succeeded; rollback_ddl recreates the index
--           'failed'   DROP failed; nothing changed on the target
--           'undone'   rollback_ddl was run successfully
CREATE TABLE IF NOT EXISTS applied_actions (
    id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    target_id         UUID NOT NULL REFERENCES targets(id) ON DELETE CASCADE,
    action            TEXT NOT NULL,              -- 'drop_index'
    schema_name       TEXT NOT NULL,
    table_name        TEXT,
    object_name       TEXT NOT NULL,
    executed_ddl      TEXT NOT NULL,
    rollback_ddl      TEXT,
    object_bytes      BIGINT,
    source_finding_id TEXT,
    status            TEXT NOT NULL DEFAULT 'pending',
    error             TEXT,
    applied_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    undone_at         TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS applied_actions_target_applied_idx
    ON applied_actions (target_id, applied_at DESC);
