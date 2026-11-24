-- Prioritisation (Sprint 11). Additive only: one new nullable column and two
-- new tables, none of which the previous backend reads or writes, so it
-- keeps running unchanged against an upgraded store.

-- The finding's impact score (app/priority.py) as of its last reconcile —
-- the same value the finding JSON carries under "priority". NULL on rows
-- written before this migration until the next scan touches them; readers
-- that need an exact order recompute from the JSON.
ALTER TABLE deep_scan_findings ADD COLUMN IF NOT EXISTS priority_score REAL;

CREATE INDEX IF NOT EXISTS deep_scan_findings_target_priority_idx
    ON deep_scan_findings (target_id, status, priority_score DESC NULLS LAST);

-- What a person has decided about one finding: snoozed until a date,
-- acknowledged, who owns it, a free-text note. Keyed like archived_findings
-- by the finding's stable id, so it applies whether the finding comes from
-- a live Advisor request or the deep scan, and survives the finding being
-- resolved and reopened. finding is a snapshot taken when the state was
-- saved, so the Archive screen can list snoozed findings by title.
--   snoozed_until    hidden from the Advisor, Dashboard and Top 5 until then (NULL = not snoozed)
--   acknowledged_at  someone has seen it; it stays visible (NULL = not acknowledged)
CREATE TABLE IF NOT EXISTS finding_states (
    target_id       UUID NOT NULL REFERENCES targets(id) ON DELETE CASCADE,
    finding_id      TEXT NOT NULL,
    snoozed_until   TIMESTAMPTZ,
    acknowledged_at TIMESTAMPTZ,
    owner           TEXT,
    comment         TEXT,
    finding         JSONB,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (target_id, finding_id)
);

-- Planned work on a target. While a window is open, finding alerts
-- (app/alerting.py::maybe_send_alert) are not sent for that target;
-- collection, findings history and the Time Machine carry on as usual.
CREATE TABLE IF NOT EXISTS maintenance_windows (
    id         UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    target_id  UUID NOT NULL REFERENCES targets(id) ON DELETE CASCADE,
    starts_at  TIMESTAMPTZ NOT NULL,
    ends_at    TIMESTAMPTZ NOT NULL,
    reason     TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (ends_at > starts_at)
);

CREATE INDEX IF NOT EXISTS maintenance_windows_target_ends_idx
    ON maintenance_windows (target_id, ends_at);
