-- Severity thresholds an admin can change on the Settings screen
-- (app/thresholds.py). Only overrides are stored: a threshold without a row
-- uses its default, and setting one back to its default deletes the row.
--
-- Additive only: one new table. The previous backend never reads it and
-- keeps its built-in thresholds.
--   key    a threshold key from app/thresholds.py::THRESHOLDS
--   value  the value in force (in the threshold's own unit)
CREATE TABLE IF NOT EXISTS threshold_settings (
    key        TEXT PRIMARY KEY,
    value      DOUBLE PRECISION NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
