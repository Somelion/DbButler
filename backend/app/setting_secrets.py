"""Server settings whose values can carry a password or a command with
credentials (security audit 2026-11-25, M2).

`primary_conninfo` on a replica usually holds the replication password,
and `archive_command` / `restore_command` often hold storage keys. pg_monitor
(through pg_read_all_settings) can read them, so DbButler sees them.
DbButler still notices when they change, but it never stores, shows or
sends their values:
- the Fleet config diff shows "(set)" (app/fleet.py);
- the Time Machine stores only a keyed fingerprint in settings_snapshots
  and "(set)" in a config_change event (scheduler.py, routers/timeline.py).
"""

import hashlib
import hmac

from app.config import settings

HIDDEN_SETTINGS = frozenset(
    {
        "archive_command",
        "archive_cleanup_command",
        "primary_conninfo",
        "recovery_end_command",
        "restore_command",
        "ssl_passphrase_command",
    }
)

# What a hidden value looks like wherever it's shown.
SHOWN_AS = "(set)"

# A stored fingerprint starts with this. Migration 016 replaced the values
# stored before this change with FINGERPRINT_MIGRATED, which compares equal
# to any fingerprint — so the upgrade itself isn't reported as a change.
FINGERPRINT_PREFIX = "hidden:"
FINGERPRINT_MIGRATED = "hidden:migrated"


def fingerprint(value: str) -> str:
    """Tells a changed value from an unchanged one without keeping it. Keyed
    with SECRET_KEY, so a store backup can't be used to guess the value."""
    digest = hmac.new(settings.secret_key.encode(), value.encode(), hashlib.sha256).hexdigest()
    return f"{FINGERPRINT_PREFIX}{digest[:16]}"


def snapshot_value(name: str, value: str) -> str:
    """The value as kept in a settings snapshot."""
    return fingerprint(value) if name in HIDDEN_SETTINGS else value


def same_snapshot_value(name: str, old: str | None, new: str | None) -> bool:
    if name in HIDDEN_SETTINGS and FINGERPRINT_MIGRATED in (old, new) and old is not None and new is not None:
        return True
    return old == new


def shown_value(name: str, value: str | None) -> str | None:
    """A setting's value as it may be shown or sent anywhere."""
    if name in HIDDEN_SETTINGS and value is not None:
        return SHOWN_AS
    return value
