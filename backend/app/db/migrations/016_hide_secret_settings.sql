-- Security audit 2026-11-25, M2: the Time Machine kept the values of
-- settings that can carry a password or a command with credentials
-- (primary_conninfo, archive_command, ...) in settings_snapshots and in
-- config_change events, and showed them to every viewer. From now on the
-- backend keeps only a keyed fingerprint (app/setting_secrets.py); this
-- removes the values already stored.
--
-- Data only, no schema change: the previous backend runs unchanged against
-- an upgraded store. (If it is run again, it reports these settings as
-- changed once — the fingerprint differs from the real value — and stores
-- their values again until this version is back.)
--
-- Keep the list in step with HIDDEN_SETTINGS in app/setting_secrets.py.

-- Snapshots: the value becomes a marker that compares equal to any
-- fingerprint, so the upgrade isn't reported as a configuration change.
UPDATE settings_snapshots s
SET settings = s.settings || (
    SELECT jsonb_object_agg(key, 'hidden:migrated')
    FROM jsonb_object_keys(s.settings) AS key
    WHERE key IN ('archive_command', 'archive_cleanup_command', 'primary_conninfo',
                  'recovery_end_command', 'restore_command', 'ssl_passphrase_command')
)
WHERE s.settings ?| ARRAY['archive_command', 'archive_cleanup_command', 'primary_conninfo',
                          'recovery_end_command', 'restore_command', 'ssl_passphrase_command'];

-- Events: keep the name and whether it was set, as "(set)" / null.
UPDATE target_events e
SET detail = jsonb_set(
    e.detail,
    '{changes}',
    (
        SELECT jsonb_agg(
            CASE
                WHEN c->>'name' IN ('archive_command', 'archive_cleanup_command', 'primary_conninfo',
                                    'recovery_end_command', 'restore_command', 'ssl_passphrase_command')
                THEN jsonb_build_object(
                    'name', c->'name',
                    'old', CASE WHEN jsonb_typeof(c->'old') = 'string' THEN '"(set)"'::jsonb ELSE 'null'::jsonb END,
                    'new', CASE WHEN jsonb_typeof(c->'new') = 'string' THEN '"(set)"'::jsonb ELSE 'null'::jsonb END
                )
                ELSE c
            END
            ORDER BY ord
        )
        FROM jsonb_array_elements(e.detail->'changes') WITH ORDINALITY AS t(c, ord)
    )
)
WHERE e.kind = 'config_change'
  AND jsonb_typeof(e.detail->'changes') = 'array'
  AND EXISTS (
      SELECT 1
      FROM jsonb_array_elements(e.detail->'changes') AS c
      WHERE c->>'name' IN ('archive_command', 'archive_cleanup_command', 'primary_conninfo',
                           'recovery_end_command', 'restore_command', 'ssl_passphrase_command')
  );
