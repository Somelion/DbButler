"""User-adjustable severity thresholds (Settings → Thresholds), plus the
"limits" group: admin-adjustable numbers that aren't severities but are
stored and edited the same way (explain_max_active, app/explain_slots.py).

Every threshold has a default here, the value DbButler shipped with before
they could be changed; an admin can override any of them from the Settings
screen (routers/thresholds.py). Only overrides are stored (the
threshold_settings table, migration 019): a value set back to its default
drops its row, so a later change of a default reaches everyone who never
touched it.

severity.py reads its thresholds through get(). The store is read once at
startup (main.py's lifespan calls load()) and again at most every
RELOAD_SECONDS, so a change made through the API is picked up by every
process without a restart. Until load() has run (unit tests, tools) get()
answers with the defaults and never touches the store.
"""

import logging
import threading
import time
from dataclasses import dataclass

from app.db.store import store_conn

logger = logging.getLogger(__name__)

RELOAD_SECONDS = 60


@dataclass(frozen=True)
class Threshold:
    key: str
    group: str
    default: float
    minimum: float
    maximum: float
    # "%", "rows", "MB", "seconds", "days", "million", "blocks" — the UI
    # translates it.
    unit: str
    integer: bool = True


# Ordered as the Settings screen shows them, group by group.
THRESHOLDS: tuple[Threshold, ...] = (
    # Dead rows: a share of the table, but only on a table big enough for it
    # to matter (Sprint 9: a 20-row table with 15 dead rows isn't a problem).
    Threshold("dead_pct_attention", "dead_rows", 10, 1, 100, "%"),
    Threshold("dead_pct_critical", "dead_rows", 50, 1, 100, "%"),
    Threshold("dead_rows_min_tuples", "dead_rows", 1_000, 0, 1_000_000_000, "rows"),
    Threshold("dead_rows_min_table_mb", "dead_rows", 10, 0, 10_000_000, "MB"),
    # Transaction ID wraparound, in millions of transactions (of ~2,147).
    Threshold("wraparound_attention_millions", "wraparound", 1_000, 1, 2_100, "million"),
    Threshold("wraparound_critical_millions", "wraparound", 1_500, 1, 2_100, "million"),
    # Cache hit ratio: healthy at or above the first, critical below the
    # second; per table only once it has read enough blocks to mean anything.
    Threshold("cache_hit_healthy_pct", "cache", 95, 1, 100, "%"),
    Threshold("cache_hit_critical_pct", "cache", 85, 1, 100, "%"),
    Threshold("table_cache_hit_min_block_reads", "cache", 10_000, 0, 1_000_000_000, "blocks"),
    # Sessions.
    Threshold("idle_in_tx_attention_seconds", "sessions", 60, 1, 86_400, "seconds"),
    Threshold("idle_in_tx_critical_seconds", "sessions", 300, 1, 86_400, "seconds"),
    Threshold("long_query_attention_seconds", "sessions", 300, 1, 86_400, "seconds"),
    Threshold("long_query_critical_seconds", "sessions", 1_800, 1, 86_400, "seconds"),
    Threshold("connections_attention_pct", "sessions", 80, 1, 100, "%"),
    Threshold("connections_critical_pct", "sessions", 95, 1, 100, "%"),
    # Maintenance and replication.
    Threshold("autovacuum_stale_attention_days", "maintenance", 7, 1, 3_650, "days"),
    Threshold("autovacuum_stale_critical_days", "maintenance", 30, 1, 3_650, "days"),
    Threshold("replication_lag_attention_seconds", "replication", 60, 1, 86_400, "seconds"),
    Threshold("replication_lag_critical_seconds", "replication", 300, 1, 86_400, "seconds"),
    # Not a severity: how many EXPLAIN ANALYZE runs (which really execute the
    # query) may be going against one database at a time (app/explain_slots.py).
    Threshold("explain_max_active", "limits", 2, 1, 20, "runs"),
)

BY_KEY = {threshold.key: threshold for threshold in THRESHOLDS}
DEFAULTS = {threshold.key: threshold.default for threshold in THRESHOLDS}

# (warning, critical, direction) pairs that must stay in order: for "higher"
# the critical value is above the warning one (more is worse), for "lower"
# below it (less is worse).
ORDERED_PAIRS = (
    ("dead_pct_attention", "dead_pct_critical", "higher"),
    ("wraparound_attention_millions", "wraparound_critical_millions", "higher"),
    ("cache_hit_healthy_pct", "cache_hit_critical_pct", "lower"),
    ("idle_in_tx_attention_seconds", "idle_in_tx_critical_seconds", "higher"),
    ("long_query_attention_seconds", "long_query_critical_seconds", "higher"),
    ("connections_attention_pct", "connections_critical_pct", "higher"),
    ("autovacuum_stale_attention_days", "autovacuum_stale_critical_days", "higher"),
    ("replication_lag_attention_seconds", "replication_lag_critical_seconds", "higher"),
)

_lock = threading.Lock()
_overrides: dict[str, float] = {}
# None until load() has read the store once: defaults only, no store access.
_loaded_at: float | None = None


def _normalise(threshold: Threshold, value: float) -> float:
    return int(round(value)) if threshold.integer else float(value)


def get(key: str) -> float:
    """The threshold in force: the stored override, else the default."""
    _maybe_reload()
    threshold = BY_KEY[key]
    return _normalise(threshold, _overrides.get(key, threshold.default))


def current() -> dict[str, float]:
    """Every threshold in force, by key."""
    _maybe_reload()
    return {t.key: _normalise(t, _overrides.get(t.key, t.default)) for t in THRESHOLDS}


def _maybe_reload() -> None:
    global _loaded_at
    if _loaded_at is None or time.monotonic() - _loaded_at < RELOAD_SECONDS:
        return
    try:
        load()
    except Exception as exc:  # noqa: BLE001 — the last known values keep working
        logger.warning("Could not reload severity thresholds, keeping the last ones: %s", exc)
        with _lock:
            _loaded_at = time.monotonic()


def load() -> None:
    """Reads the stored overrides (unknown keys — from a newer version — are
    ignored)."""
    global _loaded_at, _overrides
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT key, value FROM threshold_settings")
        rows = cur.fetchall()
    overrides = {key: float(value) for key, value in rows if key in BY_KEY}
    with _lock:
        _overrides = overrides
        _loaded_at = time.monotonic()


def validate(values: dict[str, float]) -> list[str]:
    """Problems with a full set of values (current values with the changes
    applied), as readable sentences. Empty when they can be saved."""
    problems = []
    for key, value in values.items():
        threshold = BY_KEY.get(key)
        if threshold is None:
            problems.append(f"Unknown threshold {key!r}.")
            continue
        if not threshold.minimum <= value <= threshold.maximum:
            problems.append(
                f"{key} must be between {threshold.minimum:g} and {threshold.maximum:g} (got {value:g})."
            )
    for warning_key, critical_key, direction in ORDERED_PAIRS:
        warning, critical = values.get(warning_key), values.get(critical_key)
        if warning is None or critical is None:
            continue
        if direction == "higher" and critical <= warning:
            problems.append(f"{critical_key} must be above {warning_key}.")
        if direction == "lower" and critical >= warning:
            problems.append(f"{critical_key} must be below {warning_key}.")
    return problems


def save(cur, changes: dict[str, float]) -> None:
    """Writes changes inside the caller's transaction: a value equal to its
    default removes the override. Call apply_saved() after the commit."""
    for key, value in changes.items():
        threshold = BY_KEY[key]
        value = _normalise(threshold, value)
        if value == threshold.default:
            cur.execute("DELETE FROM threshold_settings WHERE key = %s", (key,))
        else:
            cur.execute(
                """
                INSERT INTO threshold_settings (key, value) VALUES (%s, %s)
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()
                """,
                (key, value),
            )


def apply_saved(changes: dict[str, float]) -> None:
    """Puts just-saved values in force in this process straight away."""
    with _lock:
        for key, value in changes.items():
            threshold = BY_KEY[key]
            if _normalise(threshold, value) == threshold.default:
                _overrides.pop(key, None)
            else:
                _overrides[key] = float(value)
