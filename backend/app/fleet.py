"""Fleet page and config diff (Sprint 16): pure helpers, no database
access. routers/fleet.py reads the store and the targets."""

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from app.config_advisor import PG_MAJOR_VERSION_EOL, VERSION_EOL_WARNING_WINDOW_DAYS

# A target whose newest collector heartbeat is older than this is shown as
# "no recent data" rather than with a health it may no longer have.
STALE_AFTER = timedelta(minutes=15)


def pg_major(version: str | None) -> int | None:
    """'16.4' -> 16, '17beta1' -> 17, '9.6.24' -> 9."""
    if not version:
        return None
    match = re.match(r"(\d+)", version.strip())
    return int(match.group(1)) if match else None


def eol_status(major: int | None, today: date) -> tuple[str | None, str]:
    """(eol date, supported | ending | eol | unknown), from the same table
    as the Config Advisor's version finding."""
    if major is None:
        return None, "unknown"
    eol = PG_MAJOR_VERSION_EOL.get(major)
    if eol is None:
        return None, "eol" if major < min(PG_MAJOR_VERSION_EOL) else "unknown"
    days = (eol - today).days
    if days < 0:
        return eol.isoformat(), "eol"
    if days <= VERSION_EOL_WARNING_WINDOW_DAYS:
        return eol.isoformat(), "ending"
    return eol.isoformat(), "supported"


def fleet_health(
    *,
    active: bool,
    last_beat_at: datetime | None,
    last_beat_status: str | None,
    last_test_ok: bool | None,
    critical: int,
    attention: int,
    now: datetime,
) -> tuple[str, bool | None]:
    """(health, reachable). A database that can't be reached is critical:
    nothing else about it can be trusted. No recent data is unknown, unless
    stored critical findings say otherwise."""
    if not active:
        return "unknown", None
    if last_beat_at is not None and now - last_beat_at <= STALE_AFTER:
        reachable = last_beat_status != "unreachable"
    elif last_beat_at is None and last_test_ok is not None:
        reachable = bool(last_test_ok)
    else:
        reachable = None
    if reachable is False or critical:
        return "critical", reachable
    if reachable is None:
        return "unknown", reachable
    if attention:
        return "attention", reachable
    return "healthy", reachable


# --- Config diff ---------------------------------------------------------------

# Paths and names that differ between any two servers by design: comparing
# them is noise.
IGNORED_SETTINGS = frozenset(
    {
        "config_file",
        "data_directory",
        "external_pid_file",
        "hba_file",
        "ident_file",
        "krb_server_keyfile",
        "ssl_ca_file",
        "ssl_cert_file",
        "ssl_crl_dir",
        "ssl_crl_file",
        "ssl_dh_params_file",
        "ssl_key_file",
        "application_name",
        "cluster_name",
        "transaction_isolation",
        "transaction_read_only",
        "transaction_deferrable",
    }
)

# Settings that can carry a password or a command with credentials: their
# values are compared but never sent to the browser.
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

# pg_settings.source values that mean "not set by anyone".
DEFAULT_SOURCES = frozenset({"default", "override"})
# Set by DbButler's own session (search_path, timeouts, application_name),
# not by the server's configuration.
SESSION_SOURCES = frozenset({"client", "session"})

_UNIT_BYTES = {"B": 1, "kB": 1024, "8kB": 8192, "16kB": 16384, "32kB": 32768, "64kB": 65536, "MB": 1024**2}


def format_setting(setting: str | None, unit: str | None) -> str | None:
    """pg_settings' raw value with its unit, sizes made readable:
    ('16384', '8kB') -> '128MB'."""
    if setting is None:
        return None
    if unit in _UNIT_BYTES and re.fullmatch(r"-?\d+", setting):
        value = int(setting)
        if value < 0:
            return setting
        total = value * _UNIT_BYTES[unit]
        for suffix, size in (("TB", 1024**4), ("GB", 1024**3), ("MB", 1024**2), ("kB", 1024)):
            if total >= size and total % size == 0:
                return f"{total // size}{suffix}"
        return f"{total}B"
    return f"{setting}{unit}" if unit else setting


@dataclass(frozen=True)
class SettingRow:
    name: str
    setting: str | None
    unit: str | None
    source: str | None
    category: str | None

    @property
    def configured(self) -> bool:
        return self.source not in DEFAULT_SOURCES and self.source not in SESSION_SOURCES


def diff_settings(left: list[SettingRow], right: list[SettingRow]) -> tuple[list[dict], int]:
    """Settings set on at least one side (not left at the default) whose
    values differ, sorted by category then name; and how many configured
    settings are the same on both."""
    by_left = {row.name: row for row in left if row.name not in IGNORED_SETTINGS}
    by_right = {row.name: row for row in right if row.name not in IGNORED_SETTINGS}
    rows, same = [], 0
    for name in sorted(set(by_left) | set(by_right)):
        a, b = by_left.get(name), by_right.get(name)
        if not ((a and a.configured) or (b and b.configured)):
            continue
        a_value = format_setting(a.setting, a.unit) if a else None
        b_value = format_setting(b.setting, b.unit) if b else None
        if a_value == b_value:
            same += 1
            continue
        hidden = name in HIDDEN_SETTINGS
        rows.append(
            {
                "name": name,
                "category": (a or b).category,
                "left": ("(set)" if a_value else None) if hidden else a_value,
                "right": ("(set)" if b_value else None) if hidden else b_value,
                "left_source": a.source if a else None,
                "right_source": b.source if b else None,
                "hidden": hidden,
            }
        )
    rows.sort(key=lambda r: (r["category"] or "", r["name"]))
    return rows, same


def diff_extensions(left: dict[str, str], right: dict[str, str]) -> list[dict]:
    """Extensions installed on one side only, or at different versions."""
    rows = []
    for name in sorted(set(left) | set(right)):
        if left.get(name) != right.get(name):
            rows.append({"name": name, "left": left.get(name), "right": right.get(name)})
    return rows
