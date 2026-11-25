"""Dashboard checks built on the Sprint 14 host and I/O history, read from
DbButler's own store (metric_points), never from the target:

- Disk (a tile plus findings, only for a target with a host metrics source):
  free space on the data directory's filesystem and "disk full in N days".
  The forecast is a linear trend over the last week of real free space, so
  it counts everything that fills the disk — the database, WAL, logs,
  other files. With too little free-space history it falls back to the
  database's own growth (database_size_bytes) against the current free
  space.
- I/O-bound (a finding): queries spend a large share of their time waiting
  on data file reads, or client backends write out their own dirty buffers
  because the checkpointer and background writer don't keep up.
"""

import logging
from datetime import datetime, timedelta, timezone

import psycopg

from app.db.store import store_conn
from app.forecasting import fit_linear_trend
from app.schemas import CategoryStatus
from app.severity import worse
from app.units import format_bytes

logger = logging.getLogger(__name__)

# --- Disk -----------------------------------------------------------------------------

DISK_CATEGORY = "disk"
DISK_HISTORY_DAYS = 7
DISK_FORECAST_MIN_SPAN_HOURS = 24
DISK_FREE_ATTENTION_PCT = 20.0
DISK_FREE_CRITICAL_PCT = 10.0
DISK_FULL_ATTENTION_DAYS = 30
DISK_FULL_CRITICAL_DAYS = 7
# A reading older than this means the host source stopped answering.
HOST_READING_STALE_MINUTES = 15
# Beyond this the forecast says "more than a year" rather than a number.
DISK_FULL_MAX_DAYS = 365

LATEST_DISK_QUERY = """
    SELECT DISTINCT ON (metric_name) metric_name, value, collected_at, labels->>'mountpoint'
    FROM metric_points
    WHERE target_id = %s AND metric_name IN ('host_disk_total_bytes', 'host_disk_free_bytes')
      AND collected_at >= now() - interval '1 day'
    ORDER BY metric_name, collected_at DESC
"""

# Hourly averages keep the fit cheap however short the collection interval.
HISTORY_QUERY = """
    SELECT date_trunc('hour', collected_at) AS hour, avg(value)
    FROM metric_points
    WHERE target_id = %s AND metric_name = %s AND collected_at >= now() - (%s * interval '1 day')
    GROUP BY 1 ORDER BY 1
"""

HAS_HOST_SOURCE_QUERY = "SELECT 1 FROM host_metric_sources WHERE target_id = %s"


def disk_full_forecast(free_history, db_size_history, free_bytes: float):
    """(days until full, bytes used per day, basis) or None when nothing
    is filling the disk (or there's too little history to tell). basis is
    "free_space" or "database_size"."""
    trend = fit_linear_trend(free_history, min_span_hours=DISK_FORECAST_MIN_SPAN_HOURS)
    if trend is not None and trend[0] < 0:
        per_day = -trend[0]
        return free_bytes / per_day, per_day, "free_space"
    if trend is None:
        db_trend = fit_linear_trend(db_size_history, min_span_hours=DISK_FORECAST_MIN_SPAN_HOURS)
        if db_trend is not None and db_trend[0] > 0:
            return free_bytes / db_trend[0], db_trend[0], "database_size"
    return None


def _days_text(days: float) -> str:
    if days > DISK_FULL_MAX_DAYS:
        return "more than a year"
    return f"~{max(1, round(days))} day{'s' if round(days) != 1 else ''}"


def build_disk_status(
    total_bytes: float | None,
    free_bytes: float | None,
    collected_at: datetime | None,
    mountpoint: str | None,
    forecast,
    now: datetime,
) -> tuple[CategoryStatus, list[dict]]:
    """The Disk tile and its findings. forecast: disk_full_forecast()'s
    result."""
    if total_bytes is None or free_bytes is None or collected_at is None or total_bytes <= 0:
        return (
            CategoryStatus(
                key=DISK_CATEGORY, label="Disk", severity="unknown", value="—", detail="No host metrics yet"
            ),
            [],
        )
    if now - collected_at > timedelta(minutes=HOST_READING_STALE_MINUTES):
        minutes = int((now - collected_at).total_seconds() // 60)
        return (
            CategoryStatus(
                key=DISK_CATEGORY,
                label="Disk",
                severity="unknown",
                value="—",
                detail=f"No host metrics for {minutes} min — check the host source on Connections",
            ),
            [],
        )

    free_pct = 100.0 * free_bytes / total_bytes
    where = mountpoint or "the data directory's filesystem"
    findings: list[dict] = []

    space_severity = (
        "critical"
        if free_pct < DISK_FREE_CRITICAL_PCT
        else "attention"
        if free_pct < DISK_FREE_ATTENTION_PCT
        else "healthy"
    )
    if space_severity != "healthy":
        findings.append(
            {
                "id": "disk-space-low",
                "category": DISK_CATEGORY,
                "severity": space_severity,
                "title": f"Only {free_pct:.0f}% disk space left on {where}",
                "summary": (
                    f"{format_bytes(free_bytes)} free of {format_bytes(total_bytes)}. When the filesystem "
                    "holding the data directory fills up, PostgreSQL can no longer write WAL and stops "
                    "accepting writes."
                ),
                "detail": f"mountpoint={mountpoint} free_bytes={free_bytes:.0f} total_bytes={total_bytes:.0f} free_pct={free_pct:.1f}",
                "suggested_action": (
                    "Free space or grow the volume. Check what is using it: database growth (Trends → Database "
                    "Size), WAL kept by an inactive replication slot or failing archiving (Advisor → Backup "
                    "& WAL), large server logs, or old base backups on the same disk."
                ),
            }
        )

    forecast_severity = "healthy"
    forecast_text = "not filling up"
    if forecast is not None:
        days, per_day, basis = forecast
        forecast_text = f"full in {_days_text(days)}"
        forecast_severity = (
            "critical"
            if days < DISK_FULL_CRITICAL_DAYS
            else "attention"
            if days < DISK_FULL_ATTENTION_DAYS
            else "healthy"
        )
        if forecast_severity != "healthy":
            source = (
                "the free space trend over the last week"
                if basis == "free_space"
                else "the database's own growth (not enough free-space history yet)"
            )
            findings.append(
                {
                    "id": "disk-full-forecast",
                    "category": DISK_CATEGORY,
                    "severity": forecast_severity,
                    "title": f"Disk full in {_days_text(days)} on {where}",
                    "summary": (
                        f"About {format_bytes(per_day)} a day is being used, with {format_bytes(free_bytes)} "
                        f"left — from {source}. At this rate the disk is full in {_days_text(days)}."
                    ),
                    "detail": (
                        f"mountpoint={mountpoint} free_bytes={free_bytes:.0f} bytes_per_day={per_day:.0f} "
                        f"days_to_full={days:.1f} basis={basis}"
                    ),
                    "suggested_action": (
                        "Plan the extra space now, or find what is growing: the largest tables (Table Health), "
                        "WAL retained by replication slots, and data that could be archived or partitioned away."
                    ),
                }
            )

    category = CategoryStatus(
        key=DISK_CATEGORY,
        label="Disk",
        severity=worse(space_severity, forecast_severity),
        value=f"{free_pct:.0f}% free",
        detail=f"{format_bytes(free_bytes)} free of {format_bytes(total_bytes)} on {where} · {forecast_text}",
    )
    return category, findings


def compute_disk_status(target_id, now: datetime | None = None) -> tuple[CategoryStatus | None, list[dict]]:
    """(None, []) for a target without a host source. A store error is
    logged and shows as an unknown tile rather than breaking the Dashboard."""
    now = now or datetime.now(timezone.utc)
    try:
        with store_conn() as conn, conn.cursor() as cur:
            cur.execute(HAS_HOST_SOURCE_QUERY, (target_id,))
            if cur.fetchone() is None:
                return None, []
            cur.execute(LATEST_DISK_QUERY, (target_id,))
            latest = {name: (value, at, mountpoint) for name, value, at, mountpoint in cur.fetchall()}
            total = latest.get("host_disk_total_bytes")
            free = latest.get("host_disk_free_bytes")
            forecast = None
            if free is not None:
                cur.execute(HISTORY_QUERY, (target_id, "host_disk_free_bytes", DISK_HISTORY_DAYS))
                free_history = cur.fetchall()
                cur.execute(HISTORY_QUERY, (target_id, "database_size_bytes", DISK_HISTORY_DAYS))
                db_history = cur.fetchall()
                forecast = disk_full_forecast(free_history, db_history, free[0])
    except psycopg.Error:
        logger.warning("disk status for target %s couldn't be read from the store", target_id, exc_info=True)
        return (
            CategoryStatus(key=DISK_CATEGORY, label="Disk", severity="unknown", value="—", detail="Couldn't read host metrics"),
            [],
        )
    return build_disk_status(
        total[0] if total else None,
        free[0] if free else None,
        free[1] if free else None,
        free[2] if free else None,
        forecast,
        now,
    )


# --- I/O-bound ------------------------------------------------------------------------

IO_CATEGORY = "io"
IO_WINDOW_MINUTES = 60
IO_MIN_POINTS = 4
# Below this much load (average busy sessions) there's nothing worth tuning.
IO_MIN_DB_TIME_SESSIONS = 0.05
READ_WAIT_SHARE_ATTENTION = 0.30
BACKEND_WRITE_SHARE_ATTENTION = 0.25
# Backends writing their own buffers only matters with real write volume.
BACKEND_WRITE_MIN_BYTES_PER_SECOND = 1024 * 1024
HOST_IOWAIT_NOTE_PCT = 20.0

IO_METRICS = (
    "io_read_wait_per_second",
    "db_time_per_second",
    "io_write_bytes_per_second",
    "checkpoint_write_bytes_per_second",
    "host_cpu_iowait_pct",
)

IO_AVERAGES_QUERY = """
    SELECT metric_name, labels->>'backend_type', avg(value), count(*)
    FROM metric_points
    WHERE target_id = %s AND metric_name = ANY(%s)
      AND collected_at >= now() - (%s * interval '1 minute')
    GROUP BY 1, 2
"""

# Writers of dirty shared buffers. Everything else in pg_stat_io writes
# its own data (WAL, temp files, bulk loads in a ring buffer).
BUFFER_WRITERS = ("client backend", "checkpointer", "background writer")


def io_bound_finding(averages: dict) -> dict | None:
    """averages: {(metric_name, backend_type or None): (avg, count)} over the
    last IO_WINDOW_MINUTES. Returns the finding or None."""

    def avg(metric: str, backend_type: str | None = None) -> float | None:
        value = averages.get((metric, backend_type))
        return value[0] if value and value[1] >= IO_MIN_POINTS else None

    db_time = avg("db_time_per_second")
    read_wait = avg("io_read_wait_per_second")
    reasons = []
    tokens = []

    read_share = None
    if db_time is not None and db_time >= IO_MIN_DB_TIME_SESSIONS and read_wait is not None:
        read_share = min(read_wait / db_time, 1.0)
        tokens.append(f"db_time_pct={100 * read_share:.1f} read_wait_sessions={read_wait:.3f} db_time_sessions={db_time:.3f}")
        if read_share >= READ_WAIT_SHARE_ATTENTION:
            reasons.append(f"queries spend about {100 * read_share:.0f}% of their time waiting on data file reads")
    elif read_wait is None:
        tokens.append("track_io_timing=off")

    writes = {writer: avg("io_write_bytes_per_second", writer) for writer in BUFFER_WRITERS}
    total_writes = sum(value for value in writes.values() if value is not None)
    backend_writes = writes.get("client backend")
    if backend_writes is not None and total_writes >= BACKEND_WRITE_MIN_BYTES_PER_SECOND:
        backend_share = backend_writes / total_writes
        checkpoint_writes = writes.get("checkpointer") or 0.0
        tokens.append(
            f"backend_write_pct={100 * backend_share:.1f} checkpoint_write_pct={100 * checkpoint_writes / total_writes:.1f} "
            f"buffer_write_bytes_per_second={total_writes:.0f}"
        )
        if backend_share >= BACKEND_WRITE_SHARE_ATTENTION:
            reasons.append(
                f"client backends write {100 * backend_share:.0f}% of dirty buffers themselves instead of the "
                "checkpointer and background writer"
            )

    if not reasons:
        return None

    iowait = avg("host_cpu_iowait_pct")
    host_note = ""
    if iowait is not None:
        tokens.append(f"host_iowait_pct={iowait:.1f}")
        if iowait >= HOST_IOWAIT_NOTE_PCT:
            host_note = f" The host's CPUs spend {iowait:.0f}% of their time waiting on the disk too."

    return {
        "id": "io-bound",
        "category": IO_CATEGORY,
        "severity": "attention",
        "title": "The database is I/O-bound",
        "summary": f"Over the last hour {' and '.join(reasons)}.{host_note}",
        "detail": " ".join(tokens),
        "suggested_action": (
            "For read waits: check the cache hit rate and the queries with the most disk reads (Query "
            "Intelligence → Disk read); more shared_buffers or RAM, or an index that avoids a large scan, "
            "usually helps more than faster disks. For backend writes: raise shared_buffers or make the "
            "background writer more aggressive (bgwriter_lru_maxpages, bgwriter_delay), and spread "
            "checkpoints (checkpoint_completion_target 0.9, a larger max_wal_size). See Trends → I/O."
        ),
    }


def compute_io_findings(target_id) -> list[dict]:
    try:
        with store_conn() as conn, conn.cursor() as cur:
            cur.execute(IO_AVERAGES_QUERY, (target_id, list(IO_METRICS), IO_WINDOW_MINUTES))
            averages = {(metric, backend_type): (value, count) for metric, backend_type, value, count in cur.fetchall()}
    except psycopg.Error:
        logger.warning("I/O findings for target %s couldn't be read from the store", target_id, exc_info=True)
        return []
    finding = io_bound_finding(averages)
    return [finding] if finding else []
