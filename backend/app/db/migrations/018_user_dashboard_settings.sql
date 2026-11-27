-- UX4: the Dashboard's layout per user. Until now dashboard_settings held
-- one hidden-tile list for everyone, so one person's "Customize" changed
-- the dashboard of the whole team. A user's own row here wins; someone
-- without one still gets the shared dashboard_settings row (unchanged,
-- still written by the API token), so nothing moves on upgrade.
--
-- Additive only: one new table. The previous backend never reads it and
-- keeps using dashboard_settings.
--   hidden_categories  tile/widget keys this user hid (routers/dashboard_settings.py)
--   show_trends        the charts below the findings are expanded
CREATE TABLE IF NOT EXISTS user_dashboard_settings (
    user_id           UUID PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    hidden_categories TEXT[] NOT NULL DEFAULT '{}',
    show_trends       BOOLEAN NOT NULL DEFAULT false,
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
