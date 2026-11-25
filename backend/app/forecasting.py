"""Shared linear-trend forecasting over metric-history-shaped samples —
(collected_at, value) pairs, oldest first. Used by Table Health's dead-tuple
growth forecast (app/table_health_advisor.py) and Trends' capacity
forecasting — database size and XID wraparound age
(routers/metrics.py). Deliberately simple: one ordinary-least-squares fit
through elapsed-days-since-first-sample vs value, no seasonality or outlier
rejection — the goal is "is this obviously trending toward a threshold
soon," not a precise ETA.

Since Sprint 13 it also holds the seasonal baseline (seasonal_profile below):
the normal range of a metric per hour of the week, used for the anomaly
findings (app/anomalies.py) and the band behind the Trends lines.
"""

from datetime import timedelta, timezone
from typing import NamedTuple

DEFAULT_MIN_POINTS = 12
DEFAULT_MIN_SPAN_HOURS = 6


def fit_linear_trend(history, min_points=DEFAULT_MIN_POINTS, min_span_hours=DEFAULT_MIN_SPAN_HOURS):
    """history: list of (collected_at: datetime, value: float), oldest
    first. Returns (slope_per_day, span_days), or None if there isn't
    enough history to trust a trend — too few points, or too short a span,
    since a handful of samples a few minutes apart can't tell a real trend
    from noise."""
    if len(history) < min_points:
        return None

    t0 = history[0][0]
    span_days = (history[-1][0] - t0).total_seconds() / 86400.0
    if span_days < min_span_hours / 24:
        return None

    xs = [(ts - t0).total_seconds() / 86400.0 for ts, _ in history]
    ys = [value for _, value in history]
    n = len(xs)
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    denom = sum((x - mean_x) ** 2 for x in xs)
    if denom == 0:
        return None

    slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys, strict=True)) / denom
    return slope, span_days


def days_to_reach(current_value: float, target_value: float, slope_per_day: float) -> float | None:
    """Days until current_value + slope*days == target_value, assuming the
    trend holds. None if the trend isn't heading toward the target at all
    (flat, or moving the other way) or the target's already behind us —
    "already crossed" is what the caller's own current-value check should
    report, not a negative or infinite day count from here."""
    if slope_per_day == 0:
        return None
    days = (target_value - current_value) / slope_per_day
    if days <= 0:
        return None
    return days


# --- Seasonal baseline (Sprint 13) -----------------------------------------
#
# "What is normal for this database at this time of week": for every hour of
# the week, the spread of the metric at the same hour (± one neighbouring
# hour, to smooth a peak that drifts by a few minutes) on the same weekday
# over the last SEASONAL_WEEKS weeks. Input is the metric averaged into
# SEASONAL_BUCKET_MINUTES buckets (the store does that aggregation), so a
# week contributes up to 18 values per hour of the week.
#
# Hours of the week are counted in UTC. Around a daylight-saving switch a
# business-hours peak moves by an hour against UTC for the weeks on the other
# side of it; the neighbouring-hour smoothing absorbs most of that.

SEASONAL_WEEKS = 4
SEASONAL_BUCKET_MINUTES = 10
SEASONAL_NEIGHBOUR_HOURS = 1
# A band built from fewer weeks than this is a guess, not a baseline.
SEASONAL_MIN_WEEKS = 3
SEASONAL_MIN_VALUES = 12
HOURS_PER_WEEK = 7 * 24


class SeasonalBand(NamedTuple):
    low: float  # 10th percentile
    median: float
    high: float  # 90th percentile
    weeks: int  # distinct weeks the values came from
    samples: int


def hour_of_week(ts) -> int:
    """0 = Monday 00:00-00:59 UTC ... 167 = Sunday 23:00-23:59 UTC."""
    utc = ts.astimezone(timezone.utc)
    return utc.weekday() * 24 + utc.hour


def _week_key(ts):
    utc = ts.astimezone(timezone.utc)
    return (utc - timedelta(days=utc.weekday())).date()


def percentile(sorted_values: list[float], fraction: float) -> float:
    """Linear-interpolated percentile of an already sorted, non-empty list."""
    if len(sorted_values) == 1:
        return sorted_values[0]
    position = fraction * (len(sorted_values) - 1)
    lower = int(position)
    upper = min(lower + 1, len(sorted_values) - 1)
    return sorted_values[lower] + (sorted_values[upper] - sorted_values[lower]) * (position - lower)


def seasonal_profile(
    buckets,
    neighbour_hours: int = SEASONAL_NEIGHBOUR_HOURS,
    min_weeks: int = SEASONAL_MIN_WEEKS,
    min_values: int = SEASONAL_MIN_VALUES,
) -> dict[int, SeasonalBand]:
    """buckets: (bucket_start: datetime, mean value) pairs. Returns
    {hour_of_week: SeasonalBand} for every hour with enough history. The
    caller decides the window (normally the SEASONAL_WEEKS weeks before the
    period being judged, so a spike never raises its own baseline)."""
    by_hour: dict[int, list[tuple[object, float]]] = {}
    for ts, value in buckets:
        if value is None:
            continue
        by_hour.setdefault(hour_of_week(ts), []).append((ts, float(value)))

    profile: dict[int, SeasonalBand] = {}
    for how in range(HOURS_PER_WEEK):
        values: list[float] = []
        weeks = set()
        for offset in range(-neighbour_hours, neighbour_hours + 1):
            for ts, value in by_hour.get((how + offset) % HOURS_PER_WEEK, ()):
                values.append(value)
                # Counted as the week of the hour being judged, so Sunday
                # 23:00 smoothed into Monday 00:00 isn't an extra week.
                weeks.add(_week_key(ts - timedelta(hours=offset)))
        if len(weeks) < min_weeks or len(values) < min_values:
            continue
        values.sort()
        profile[how] = SeasonalBand(
            low=percentile(values, 0.10),
            median=percentile(values, 0.50),
            high=percentile(values, 0.90),
            weeks=len(weeks),
            samples=len(values),
        )
    return profile


def anomaly_threshold(band: SeasonalBand, relative_floor: float, absolute_floor: float) -> float:
    """How far above normal counts as "far above": the band's top plus the
    larger of its width, a share of the median and a fixed amount. The two
    floors keep a flat, quiet metric (a band of 2-3 connections) from
    raising an anomaly over a handful of extra sessions."""
    return band.high + max(band.high - band.low, relative_floor * abs(band.median), absolute_floor)
