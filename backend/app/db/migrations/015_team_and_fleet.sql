-- Team and fleet (Sprint 16). Additive only: three new tables and new
-- nullable columns on applied_actions. The previous backend never reads
-- them, so it runs unchanged against an upgraded store (it keeps using the
-- shared AUTH_TOKEN, which this version still accepts for scripts).

-- Local users (no SSO). The first admin is created by the backend while
-- the table is empty (admin / admin, or APP_ADMIN_USERNAME /
-- APP_ADMIN_PASSWORD); admins create the rest (routers/users.py).
--   role           viewer  sees everything, no write actions, no AI runs
--                  dba     write actions and AI features
--                  admin   dba plus users, connections, settings and the AI provider
--   password_hash  scrypt$<n>$<r>$<p>$<salt b64>$<hash b64> (app/users.py)
--   disabled       a disabled user can't log in and their sessions end at once
-- username is matched case-insensitively (the unique index is on lower()).
CREATE TABLE IF NOT EXISTS users (
    id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    username         TEXT NOT NULL,
    display_name     TEXT,
    role             TEXT NOT NULL CHECK (role IN ('viewer', 'dba', 'admin')),
    password_hash    TEXT NOT NULL,
    disabled         BOOLEAN NOT NULL DEFAULT false,
    must_change_password BOOLEAN NOT NULL DEFAULT false,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_login_at    TIMESTAMPTZ
);

CREATE UNIQUE INDEX IF NOT EXISTS users_username_lower_idx ON users (lower(username));

-- Login sessions behind the HttpOnly session cookie. Only a SHA-256 of the
-- cookie value is stored, so a store dump doesn't hand out live sessions.
-- A session ends at logout, after SESSION_IDLE_MINUTES without a request
-- (last_seen_at), or at expires_at (SESSION_MAX_HOURS after login).
CREATE TABLE IF NOT EXISTS user_sessions (
    token_hash   TEXT PRIMARY KEY,
    user_id      UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at   TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS user_sessions_user_idx ON user_sessions (user_id);

-- Who did what (app/logging_setup.py::audit writes one row per audit line).
-- username is copied, not joined, so the history survives a renamed or
-- deleted user. target_id has no foreign key for the same reason: removing
-- a connection must not erase what was done to it; target_name keeps the
-- name it had.
--   actor_kind       user | api-token | system
--   result           ok | failed | refused
--   applied_action_id the reversible change this line created (Undo link)
CREATE TABLE IF NOT EXISTS audit_log (
    id                BIGSERIAL PRIMARY KEY,
    at                TIMESTAMPTZ NOT NULL DEFAULT now(),
    user_id           UUID,
    username          TEXT NOT NULL,
    actor_kind        TEXT NOT NULL,
    target_id         UUID,
    target_name       TEXT,
    action            TEXT NOT NULL,
    detail            TEXT,
    result            TEXT NOT NULL,
    error             TEXT,
    applied_action_id UUID
);

CREATE INDEX IF NOT EXISTS audit_log_at_idx ON audit_log (at DESC);
CREATE INDEX IF NOT EXISTS audit_log_target_at_idx ON audit_log (target_id, at DESC);

-- The safe-action pipeline (app/safe_actions.py) records every index and
-- table change it runs here, not only DROP INDEX: action is now one of
-- drop_index | create_index | alter_table. Who ran it, and what the
-- check after the change found.
--   verified       true = the change is in place, false = it isn't (see
--                  verify_message), NULL = not checked (older rows)
ALTER TABLE applied_actions ADD COLUMN IF NOT EXISTS applied_by TEXT;
ALTER TABLE applied_actions ADD COLUMN IF NOT EXISTS verified BOOLEAN;
ALTER TABLE applied_actions ADD COLUMN IF NOT EXISTS verify_message TEXT;
ALTER TABLE applied_actions ADD COLUMN IF NOT EXISTS undone_by TEXT;
