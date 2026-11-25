"""Turns Query History's cumulative pg_stat_statements counters into
per-interval deltas (app/scheduler.py::_collect_query_history).

Kept free of any database access so the rules (first sighting, a reset, a
baseline recorded by an older version) are testable on their own.

Sprint 13 adds the deeper counters (sum of squares for the interval's
stddev, planning time, shared block hits/reads, temp blocks written). Each
is optional: None when the extension version doesn't have it, or when the
baseline was recorded before migration 012. A missing deeper counter only
leaves that one field empty for the interval; it never re-baselines the
whole query.
"""

from math import sqrt
from typing import NamedTuple


class QueryCounters(NamedTuple):
    """Cumulative counters for one queryid, summed over every
    pg_stat_statements row that shares it (one per user and top-level flag)."""

    calls: int
    total_exec_ms: float
    rows: int
    sumsq_exec_ms: float | None = None
    total_plan_ms: float | None = None
    shared_blks_hit: int | None = None
    shared_blks_read: int | None = None
    temp_blks_written: int | None = None


class Baseline(NamedTuple):
    """The counters recorded last cycle (tracked_queries). rows is None for a
    baseline recorded before the last_rows column existed; the deeper ones
    are None before migration 012."""

    calls: int
    total_exec_ms: float
    rows: int | None
    sumsq_exec_ms: float | None = None
    total_plan_ms: float | None = None
    shared_blks_hit: int | None = None
    shared_blks_read: int | None = None
    temp_blks_written: int | None = None


class IntervalStats(NamedTuple):
    calls: int
    mean_exec_ms: float
    rows: int
    stddev_exec_ms: float | None = None
    mean_plan_ms: float | None = None
    shared_blks_hit: int | None = None
    shared_blks_read: int | None = None
    temp_blks_written: int | None = None


def _delta(previous, current):
    """current - previous, or None when either is unknown or it went
    backwards (only possible if this one counter was reset on its own)."""
    if previous is None or current is None or current < previous:
        return None
    return current - previous


def compute_interval(baseline: Baseline | None, current: QueryCounters) -> IntervalStats | None:
    """This interval's stats, or None when there's nothing honest to record:

    - first sighting (no baseline): its lifetime total isn't "this interval";
    - a baseline without rows (written by an older version from a single
      pg_stat_statements row, not the per-queryid sum): re-baseline instead
      of recording one bogus jump;
    - any counter went backwards: pg_stat_statements_reset() ran, so this
      interval is a gap rather than a negative delta;
    - no new calls: no row, so the chart shows a gap, not a misleading zero.

    The caller always stores `current` as the next baseline."""
    if baseline is None or baseline.rows is None:
        return None
    if (
        current.calls < baseline.calls
        or current.total_exec_ms < baseline.total_exec_ms
        or current.rows < baseline.rows
    ):
        return None
    calls = current.calls - baseline.calls
    if calls <= 0:
        return None
    mean = (current.total_exec_ms - baseline.total_exec_ms) / calls

    stddev = None
    sumsq = _delta(baseline.sumsq_exec_ms, current.sumsq_exec_ms)
    if sumsq is not None:
        # Rounding in the cumulative sums can push a near-zero variance
        # slightly negative.
        stddev = sqrt(max(sumsq / calls - mean * mean, 0.0))

    plan = _delta(baseline.total_plan_ms, current.total_plan_ms)
    return IntervalStats(
        calls=calls,
        mean_exec_ms=mean,
        rows=current.rows - baseline.rows,
        stddev_exec_ms=stddev,
        mean_plan_ms=plan / calls if plan is not None else None,
        shared_blks_hit=_delta(baseline.shared_blks_hit, current.shared_blks_hit),
        shared_blks_read=_delta(baseline.shared_blks_read, current.shared_blks_read),
        temp_blks_written=_delta(baseline.temp_blks_written, current.temp_blks_written),
    )


class WorkloadSample(NamedTuple):
    """The whole database's cumulative pg_stat_statements totals at one
    moment (pg_stat_statements.py::DATABASE_TOTALS_QUERY)."""

    at_epoch: float
    calls: int
    total_exec_ms: float


class WorkloadRates(NamedTuple):
    # Execution time per wall-clock second, in seconds: 1.0 means one
    # session was busy running queries for the whole interval on average.
    db_time_per_second: float
    # Calls-weighted mean execution time. None when nothing ran.
    mean_latency_ms: float | None


def workload_rates(previous: WorkloadSample | None, current: WorkloadSample) -> WorkloadRates | None:
    """DB time and mean latency over the interval between two samples, or
    None when there's no honest answer: no previous sample (first cycle after
    a restart), no time passed, or a total went backwards (a reset, or
    pg_stat_statements evicting entries once it reaches
    pg_stat_statements.max)."""
    if previous is None:
        return None
    elapsed = current.at_epoch - previous.at_epoch
    if elapsed <= 0:
        return None
    calls = current.calls - previous.calls
    exec_ms = current.total_exec_ms - previous.total_exec_ms
    if calls < 0 or exec_ms < 0:
        return None
    return WorkloadRates(
        db_time_per_second=exec_ms / 1000.0 / elapsed,
        mean_latency_ms=exec_ms / calls if calls > 0 else None,
    )
