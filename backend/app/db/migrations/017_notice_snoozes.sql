-- UX3: a person can put off a standing warning about a connection for a
-- few days ("Remind me in 7 days"), e.g. the superuser warning in the
-- header. Per user and per connection; the choice itself is also written
-- to the audit log (routers/notices.py).
--
-- Additive only: one new table. The previous backend never reads it, so it
-- runs unchanged against an upgraded store.
--   notice   which warning: superuser (the only one so far)
--   until    the warning shows again after this time
-- Expired rows are pruned by the scheduler's retention job.
CREATE TABLE IF NOT EXISTS notice_snoozes (
    user_id    UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    target_id  UUID NOT NULL REFERENCES targets(id) ON DELETE CASCADE,
    notice     TEXT NOT NULL,
    until      TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, target_id, notice)
);
