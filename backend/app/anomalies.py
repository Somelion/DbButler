"""Anomaly findings: "far above what is normal for this database at this
time of week" (Sprint 13).

The normal range comes from the seasonal baseline
(app/forecasting.py::seasonal_profile) over metric_points: the same hour on
the same weekday in the last four weeks. Fixed thresholds stay where a hard
limit exists (connections against max_connections, a query running for an
hour); this adds the relative signal a fixed number can't give — 80
connections is a spike for a database that normally has 15 at this hour,
and routine for one that has 70.

Read by the Dashboard (routers/dashboard.py::compute_health). The store
reads are separate from the pure judgement (anomaly_finding) so the rules
are testable without a database.
"""

import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from statistics import median

import psycopg

from app.db.store import store_conn
from app.forecasting import (
    SEASONAL_BUCKET_MINUTES,
    SEASONAL_NEIGHBOUR_HOURS,
    SEASONAL_WEEKS,
    SeasonalBand,
    anomaly_threshold,
    hour_of_week,
    seasonal_profile,
)

logger = logging.getLogger(__name__)

# The "now" value is the median of the metric's points in this window, so
# one odd sample can't raise a finding on its own, but a spike that lasts a
# few minutes does.
RECENT_WINDOW_MINUTES = 15
MIN_RECENT_POINTS = 2
# Data this recent is left out of the baseline, so a spike in progress
# (including the neighbouring hour smoothed into the current one) can't
# raise its own normal range.
BASELINE_EXCLUDE_RECENT_HOURS = 3

WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


@dataclass(frozen=True)
class AnomalyMetric:
    metric_name: str
    label: str  # as used in a sentence: "Connections"
    unit: str  # "", "ms" or "sessions"
    category: str  # the Dashboard finding category it belongs to
    relative_floor: float
    absolute_floor: float
    what_to_check: str


ANOMALY_METRICS = [
    AnomalyMetric(
        metric_name="connection_count",
        label="Connections",
        unit="",
        category="connections",
        relative_floor=0.5,
        absolute_floor=10,
        what_to_check=(
            "Open Activity to see which application or user the extra sessions come from — a connection "
            "leak, a pool that grew after a deploy, or a batch job starting many workers."
        ),
    ),
    AnomalyMetric(
        metric_name="db_time_per_second",
        label="DB time",
        unit="sessions",
        category="query intelligence",
        relative_floor=0.5,
        absolute_floor=0.5,
        what_to_check=(
            "Open Query Intelligence sorted by % of DB time to see which statements are taking it, and "
            "Activity for anything long-running or waiting on locks."
        ),
    ),
    AnomalyMetric(
        metric_name="query_latency_ms",
        label="Average query latency",
        unit="ms",
        category="query intelligence",
        relative_floor=0.5,
        absolute_floor=5.0,
        what_to_check=(
            "Check Plan Regressions for a statement whose plan changed, Activity for lock waits, and "
            "the Dashboard's cache and checkpoint tiles for I/O pressure."
        ),
    ),
]

BASELINE_METRICS = {metric.metric_name for metric in ANOMALY_METRICS}

# metric_points averaged into SEASONAL_BUCKET_MINUTES buckets. date_bin needs
# PostgreSQL 14; flooring the epoch works on any store version.
SEASONAL_BUCKETS_QUERY = """
    SELECT to_timestamp(floor(extract(epoch FROM collected_at) / %(bucket_seconds)s) * %(bucket_seconds)s),
           avg(value)
    FROM metric_points
    WHERE target_id = %(target_id)s AND metric_name = %(metric_name)s
      AND collected_at >= %(since)s AND collected_at < %(until)s
    GROUP BY 1
    ORDER BY 1
"""

RECENT_VALUES_QUERY = """
    SELECT value FROM metric_points
    WHERE target_id = %s AND metric_name = %s AND collected_at >= %s
    ORDER BY collected_at
"""


def baseline_window(until: datetime) -> tuple[datetime, datetime]:
    """[since, until) covering SEASONAL_WEEKS weeks back from `until`, plus
    the neighbouring hour at the far end."""
    return until - timedelta(weeks=SEASONAL_WEEKS, hours=SEASONAL_NEIGHBOUR_HOURS + 1), until


def fetch_profile(cur, target_id, metric_name: str, until: datetime) -> dict[int, SeasonalBand]:
    since, until = baseline_window(until)
    cur.execute(
        SEASONAL_BUCKETS_QUERY,
        {
            "bucket_seconds": SEASONAL_BUCKET_MINUTES * 60,
            "target_id": target_id,
            "metric_name": metric_name,
            "since": since,
            "until": until,
        },
    )
    return seasonal_profile(cur.fetchall())


def format_value(value: float, unit: str) -> str:
    if unit == "ms":
        return f"{value:.1f} ms" if value < 1000 else f"{value / 1000:.2f} s"
    if unit == "sessions":
        return f"{value:.2f} busy sessions" if value < 10 else f"{value:.1f} busy sessions"
    return f"{value:.0f}"


def anomaly_finding(metric: AnomalyMetric, recent: list[float], band: SeasonalBand | None, now: datetime) -> dict | None:
    """The finding when the metric's recent median is far above its normal
    range for this hour of the week; None when it isn't, or when there's no
    baseline yet (fewer than three weeks of history at this hour) or too few
    recent points to judge."""
    if band is None or len(recent) < MIN_RECENT_POINTS:
        return None
    current = median(recent)
    threshold = anomaly_threshold(band, metric.relative_floor, metric.absolute_floor)
    if current <= threshold:
        return None

    utc = now.astimezone(timezone.utc)
    when = f"{WEEKDAYS[utc.weekday()]}s around {utc.hour:02d}:00 UTC"
    normal = f"{format_value(band.low, metric.unit)}–{format_value(band.high, metric.unit)}"
    ratio = current / band.median if band.median > 0 else None
    return {
        "id": f"anomaly-{metric.metric_name.replace('_', '-')}",
        "category": metric.category,
        "severity": "attention",
        "title": f"{metric.label} far above normal for this time of week",
        "summary": (
            f"{metric.label} is {format_value(current, metric.unit)} over the last {RECENT_WINDOW_MINUTES} minutes. "
            f"On {when} it is normally {normal} (last {band.weeks} weeks)"
            + (f", so this is {ratio:.1f}× the usual level." if ratio and ratio >= 1.5 else ".")
        ),
        "detail": (
            f"metric={metric.metric_name} current={current:.3f} baseline_median={band.median:.3f} "
            f"baseline_p10={band.low:.3f} baseline_p90={band.high:.3f} threshold={threshold:.3f} "
            f"weeks={band.weeks} hour_of_week={hour_of_week(now)}"
        ),
        "suggested_action": metric.what_to_check,
    }


# The four-week profile moves slowly, while the Dashboard polls every few
# seconds: each (target, metric) profile is reused for this long.
PROFILE_CACHE_SECONDS = 15 * 60
_profile_cache: dict[tuple, tuple[datetime, dict[int, SeasonalBand]]] = {}
_profile_cache_lock = threading.Lock()


def _cached_profile(cur, target_id, metric_name: str, now: datetime) -> dict[int, SeasonalBand]:
    key = (str(target_id), metric_name)
    with _profile_cache_lock:
        cached = _profile_cache.get(key)
    if cached and (now - cached[0]).total_seconds() < PROFILE_CACHE_SECONDS:
        return cached[1]
    profile = fetch_profile(cur, target_id, metric_name, now - timedelta(hours=BASELINE_EXCLUDE_RECENT_HOURS))
    # An empty profile (not three weeks of history yet) is cheap to rebuild
    # and isn't cached, so the check starts the moment the history is there.
    if profile:
        with _profile_cache_lock:
            _profile_cache[key] = (now, profile)
    return profile


def compute_anomaly_findings(target_id, now: datetime | None = None) -> list[dict]:
    """Anomaly findings for every ANOMALY_METRICS entry with a baseline.
    A store problem means no anomaly findings, never a failed Dashboard."""
    now = now or datetime.now(timezone.utc)
    findings = []
    try:
        with store_conn() as conn, conn.cursor() as cur:
            for metric in ANOMALY_METRICS:
                cur.execute(
                    RECENT_VALUES_QUERY,
                    (target_id, metric.metric_name, now - timedelta(minutes=RECENT_WINDOW_MINUTES)),
                )
                recent = [row[0] for row in cur.fetchall()]
                if len(recent) < MIN_RECENT_POINTS:
                    continue
                profile = _cached_profile(cur, target_id, metric.metric_name, now)
                finding = anomaly_finding(metric, recent, profile.get(hour_of_week(now)), now)
                if finding:
                    findings.append(finding)
    except psycopg.Error as exc:
        logger.warning("Anomaly check skipped for target %s: %s", target_id, exc)
        return []
    return findings
