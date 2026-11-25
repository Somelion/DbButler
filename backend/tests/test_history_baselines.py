"""Sprint 13 (Memory: history and baselines): deeper pg_stat_statements
columns, per-query history, index usage history that survives a stats
reset, the seasonal baseline and the anomaly findings."""

from datetime import date, datetime, timedelta, timezone
from math import isclose

from app import scheduler
from app.anomalies import ANOMALY_METRICS, anomaly_finding, baseline_window
from app.forecasting import (
    SeasonalBand,
    anomaly_threshold,
    hour_of_week,
    percentile,
    seasonal_profile,
)
from app.index_analysis import find_unused_indexes
from app.index_usage_history import Observation, observations, observe, scan_delta
from app.pg_stat_statements import (
    TOP_QUERY_COLUMN_NAMES,
    build_query_detail_sql,
    build_top_queries_sql,
    combined_stddev,
    optional_column_sql,
)
from app.priority import score_finding
from app.query_history_delta import (
    Baseline,
    IntervalStats,
    QueryCounters,
    WorkloadSample,
    compute_interval,
    workload_rates,
)
from app.routers.metrics import TREND_METRICS, baseline_band
from app.routers.query_stats import live_detail_from_row, query_stat_from_row
from app.schema_lint import find_disk_spill_findings

ALL_COLUMNS = {
    "stddev_exec_time",
    "min_exec_time",
    "max_exec_time",
    "total_plan_time",
    "shared_blks_hit",
    "shared_blks_read",
    "local_blks_hit",
    "local_blks_read",
    "temp_blks_read",
    "temp_blks_written",
    "wal_bytes",
    "shared_blk_read_time",
    "blk_read_time",
}


def _flat(sql: str) -> str:
    return " ".join(sql.split())


# --- 13.1.1 Deeper pg_stat_statements columns --------------------------------


def test_missing_columns_become_null_instead_of_failing():
    sql = _flat(build_top_queries_sql({"stddev_exec_time"}))
    assert "pss.stddev_exec_time::float8 AS stddev_exec_ms" in sql
    assert "NULL::float8 AS wal_bytes" in sql
    assert "NULL::float8 AS total_plan_ms" in sql
    assert "pss.queryid" in sql


def test_block_read_time_prefers_the_postgres_17_name():
    assert optional_column_sql(ALL_COLUMNS)["blk_read_ms"] == "pss.shared_blk_read_time"
    assert optional_column_sql({"blk_read_time"})["blk_read_ms"] == "pss.blk_read_time"
    assert optional_column_sql(set())["blk_read_ms"] is None


def test_db_time_share_is_of_the_whole_database_not_the_top_n():
    sql = _flat(build_top_queries_sql(ALL_COLUMNS))
    # A window sum is computed before LIMIT.
    assert "sum(pss.total_exec_time) OVER ()" in sql
    assert sql.index("OVER ()") < sql.index("LIMIT")


def test_top_query_row_maps_onto_query_stat():
    row = [42, "SELECT 1", 10, 50.0, 5.0, 10] + [None] * 12 + [12.5]
    row[6] = 1.5  # stddev
    row[TOP_QUERY_COLUMN_NAMES.index("shared_blks_read")] = 300.0  # comes back as float8
    stat = query_stat_from_row(tuple(row))
    assert len(row) == len(TOP_QUERY_COLUMN_NAMES)
    assert stat.queryid == "42"  # text: a 64-bit id doesn't survive a JSON number
    assert stat.stddev_exec_ms == 1.5
    assert stat.shared_blks_read == 300 and isinstance(stat.shared_blks_read, int)
    assert stat.wal_bytes is None
    assert stat.db_time_pct == 12.5


def test_combined_stddev_matches_the_population_formula():
    times = [2.0, 4.0, 4.0, 4.0, 5.0, 5.0, 7.0, 9.0]
    sumsq = sum(t * t for t in times)
    assert isclose(combined_stddev(len(times), sum(times), sumsq), 2.0)
    assert combined_stddev(0, 0.0, 0.0) is None
    assert combined_stddev(5, 10.0, None) is None


def test_query_detail_sums_every_row_of_one_queryid():
    sql = _flat(build_query_detail_sql(ALL_COLUMNS))
    assert "pss.queryid = %(queryid)s" in sql
    assert "power(pss.stddev_exec_time, 2) + power(pss.mean_exec_time, 2)" in sql
    assert "max(pss.max_exec_time)" in sql
    assert "NULL::float8" not in sql
    assert "NULL::float8" in _flat(build_query_detail_sql(set()))


def test_live_detail_from_row():
    # Two executions of 10 ms and 30 ms: mean 20, stddev 10.
    row = ("SELECT $1", 2, 40.0, 2, 1000.0, 10.0, 30.0, 4.0, 90, 10, 0, 0, 0, 8, 2048, 1.5, 400.0)
    stat = live_detail_from_row(7, row)
    assert stat.mean_exec_ms == 20.0
    assert isclose(stat.stddev_exec_ms, 10.0)
    assert stat.max_exec_ms == 30.0
    assert stat.temp_blks_written == 8
    assert stat.db_time_pct == 10.0


# --- 13.1.3 Per-interval history with the deeper counters --------------------


def test_interval_stddev_and_io_from_two_baselines():
    # 4 earlier calls of 5 ms; then 2 more calls of 10 and 20 ms.
    baseline = Baseline(4, 20.0, 40, 4 * 25.0, 8.0, 100, 10, 0)
    current = QueryCounters(6, 50.0, 60, 4 * 25.0 + 100.0 + 400.0, 12.0, 160, 16, 4)
    interval = compute_interval(baseline, current)
    assert interval.calls == 2
    assert interval.mean_exec_ms == 15.0
    assert isclose(interval.stddev_exec_ms, 5.0)
    assert interval.mean_plan_ms == 2.0
    assert (interval.shared_blks_hit, interval.shared_blks_read, interval.temp_blks_written) == (60, 6, 4)


def test_a_baseline_from_before_migration_012_still_records_the_basics():
    interval = compute_interval(Baseline(10, 50.0, 100), QueryCounters(14, 70.0, 140, 999.0, 3.0, 5, 5, 5))
    assert interval == IntervalStats(calls=4, mean_exec_ms=5.0, rows=40)


def test_query_history_sql_falls_back_to_null_per_column():
    sql = _flat(scheduler.build_query_history_sql({"temp_blks_written"}))
    assert "sum(pss.temp_blks_written)::bigint AS temp_blks_written" in sql
    assert "NULL::float8 AS sumsq_exec_ms" in sql
    assert "NULL::bigint AS shared_blks_hit" in sql


def test_workload_rates():
    previous = WorkloadSample(1000.0, 100, 5000.0)
    rates = workload_rates(previous, WorkloadSample(1300.0, 400, 65000.0))
    # 60 s of execution in 300 s of wall time = 0.2 busy sessions.
    assert isclose(rates.db_time_per_second, 0.2)
    assert rates.mean_latency_ms == 200.0
    assert workload_rates(None, previous) is None
    assert workload_rates(previous, WorkloadSample(1300.0, 50, 100.0)) is None  # reset
    idle = workload_rates(previous, WorkloadSample(1300.0, 100, 5000.0))
    assert idle.db_time_per_second == 0.0 and idle.mean_latency_ms is None


def test_workload_metrics_need_two_cycles():
    target = "t-workload"
    scheduler._workload_baselines.pop(target, None)
    assert scheduler._workload_metric_values(target, WorkloadSample(0.0, 0, 0.0)) == []
    values = dict(scheduler._workload_metric_values(target, WorkloadSample(10.0, 5, 1000.0)))
    assert values == {"db_time_per_second": 0.1, "query_latency_ms": 200.0}
    assert scheduler._workload_metric_values(target, None) == []


def test_new_series_are_on_trends():
    names = {name for name, _label, _unit in TREND_METRICS}
    assert {"db_time_per_second", "query_latency_ms"} <= names


# --- 13.1.2 % of DB time feeds the priority score ------------------------------


def test_disk_spill_finding_carries_its_share_of_db_time():
    [finding] = find_disk_spill_findings([("SELECT a", 10, 50_000, 30.0), ("SELECT b", 5, 20_000, 12.5)])
    assert "db_time_pct=42.5" in finding["detail"]
    assert score_finding(finding).db_time_pct == 42.5
    # The three-column shape still works.
    [plain] = find_disk_spill_findings([("SELECT a", 10, 50_000)])
    assert "db_time_pct" not in plain["detail"]


# --- 13.2 Index usage history ------------------------------------------------------


def test_scan_delta_rules():
    assert scan_delta(None, 500) == 0  # first sighting: observation starts now
    assert scan_delta(100, 130) == 30
    assert scan_delta(100, 7) == 7  # statistics reset: the 7 scans since are new


TODAY = date(2026, 11, 25)


def _days(n, scans_on=()):
    return [(TODAY - timedelta(days=i), 1 if i in scans_on else 0) for i in range(n)]


def test_observe_quiet_index():
    assert observe(_days(91), TODAY) == Observation(quiet_days=90, observed_days=90, never_scanned=True)


def test_observe_counts_from_the_last_scan():
    observation = observe(_days(91, scans_on={20}), TODAY)
    assert observation.quiet_days == 20 and observation.observed_days == 90 and not observation.never_scanned


def test_observe_starts_over_after_a_long_gap():
    days = [d for d in _days(91) if not 30 <= (TODAY - d[0]).days <= 40]
    assert observe(days, TODAY).observed_days == 29


def test_observe_needs_a_recent_reading():
    assert observe([(TODAY - timedelta(days=10), 0)], TODAY) is None
    assert observe([], TODAY) is None


def test_observations_groups_store_rows():
    rows = [("public", "a_idx", TODAY, 0), ("public", "a_idx", TODAY - timedelta(days=1), 0)]
    assert observations(rows, TODAY)[("public", "a_idx")].observed_days == 1


def test_unused_index_survives_a_stats_reset():
    """The sprint's test break: after pg_stat_reset() the counters are a
    day old, but DbButler watched the index for 90 days without a scan."""
    rows = [("public", "orders", "old_idx", 0, 8192)]
    observed = {("public", "old_idx"): Observation(quiet_days=90, observed_days=90, never_scanned=True)}
    [finding] = find_unused_indexes(rows, stats_age_days=1, observed=observed)
    assert finding["severity"] == "attention"
    assert finding["recommended_ddl"].startswith("DROP INDEX CONCURRENTLY")
    assert "0 scans in 90 days of observation" in finding["summary"]
    assert "observed_quiet_days=90" in finding["detail"]
    assert finding["drop_context"]["stats_age_days"] == 90
    assert finding["drop_context"]["observed_days"] == 90
    assert finding["drop_context"]["from_history"] is True
    # Without the history, the same index is too young to judge.
    [young] = find_unused_indexes(rows, stats_age_days=1)
    assert young["severity"] == "unknown"


def test_counters_older_than_the_observation_still_win():
    rows = [("public", "orders", "old_idx", 0, 8192)]
    observed = {("public", "old_idx"): Observation(quiet_days=5, observed_days=5, never_scanned=True)}
    [finding] = find_unused_indexes(rows, stats_age_days=60, observed=observed)
    assert "in the 60 days since usage stats were last reset" in finding["summary"]
    assert finding["drop_context"]["stats_age_days"] == 60


def test_index_usage_is_recorded_as_daily_deltas():
    class Cursor:
        def __init__(self):
            self.rows = []

        def execute(self, sql, params=None):
            assert "DISTINCT ON" in sql

        def fetchall(self):
            return [("public", "a_idx", 100), ("public", "b_idx", 900)]

        def executemany(self, sql, rows):
            assert "ON CONFLICT" in sql and "index_usage_snapshots.scans + EXCLUDED.scans" in sql
            self.rows = rows

    cur = Cursor()
    index_rows = [
        ("public", "t", "a_idx", 130, 0, 0, 8192),
        ("public", "t", "b_idx", 3, 0, 0, 8192),  # reset since the last reading
        ("public", "t", "c_idx", 50, 0, 0, 8192),  # new
    ]
    scheduler._record_index_usage(cur, "target", index_rows)
    assert [(row[3], row[4], row[5]) for row in cur.rows] == [("a_idx", 30, 130), ("b_idx", 3, 3), ("c_idx", 0, 50)]


def test_index_usage_history_has_a_retention_rule():
    rules = {table: days for table, _sql, days in scheduler.RETENTION_RULES}
    assert rules["index_usage_snapshots"] >= 90


def test_deep_scan_index_advisor_gets_the_target():
    checks = dict(scheduler._deep_scan_checks("target"))
    assert checks["index advisor"] is not scheduler.compute_index_advisor_findings


# --- 13.3 Seasonal baseline and anomalies ----------------------------------------

# A Wednesday, 10:00 UTC.
NOW = datetime(2026, 11, 25, 10, 5, tzinfo=timezone.utc)


def _weekly_history(value_at, weeks=4):
    """10-minute buckets for `weeks` weeks before NOW, value_at(ts)."""
    start = NOW - timedelta(weeks=weeks)
    buckets = []
    ts = start.replace(minute=0)
    while ts < NOW - timedelta(hours=3):
        buckets.append((ts, value_at(ts)))
        ts += timedelta(minutes=10)
    return buckets


def _office_hours(ts):
    """20 connections at night, a daily peak of ~80 from 09:00 to 11:00
    on weekdays, a little noise."""
    peak = ts.weekday() < 5 and 9 <= ts.hour <= 11
    return (80 if peak else 20) + (ts.minute % 30) / 10


def test_hour_of_week():
    assert hour_of_week(datetime(2026, 11, 23, 0, 30, tzinfo=timezone.utc)) == 0  # Monday
    assert hour_of_week(NOW) == 2 * 24 + 10


def test_percentile():
    assert percentile([1.0, 2.0, 3.0, 4.0, 5.0], 0.5) == 3.0
    assert isclose(percentile([0.0, 10.0], 0.9), 9.0)


def test_profile_learns_the_daily_peak():
    profile = seasonal_profile(_weekly_history(_office_hours))
    peak = profile[hour_of_week(NOW)]
    night = profile[hour_of_week(NOW.replace(hour=3))]
    assert peak.weeks == 4
    assert peak.median > 70
    assert night.high < 30


def test_profile_needs_three_weeks():
    assert seasonal_profile(_weekly_history(_office_hours, weeks=2)) == {}


def test_normal_daily_peak_is_not_an_anomaly():
    metric = ANOMALY_METRICS[0]  # connections
    band = seasonal_profile(_weekly_history(_office_hours))[hour_of_week(NOW)]
    assert anomaly_finding(metric, [81.0, 82.0, 80.0], band, NOW) is None


def test_spike_is_an_anomaly():
    metric = ANOMALY_METRICS[0]
    band = seasonal_profile(_weekly_history(_office_hours))[hour_of_week(NOW.replace(hour=3))]
    finding = anomaly_finding(metric, [75.0, 78.0, 76.0], band, NOW.replace(hour=3))
    assert finding["id"] == "anomaly-connection-count"
    assert finding["category"] == "connections"
    assert "Wednesdays around 03:00 UTC" in finding["summary"]
    assert "baseline_median=" in finding["detail"]


def test_one_odd_sample_is_not_enough():
    metric = ANOMALY_METRICS[0]
    band = SeasonalBand(low=18, median=20, high=22, weeks=4, samples=72)
    assert anomaly_finding(metric, [200.0, 20.0, 21.0], band, NOW) is None
    assert anomaly_finding(metric, [200.0], band, NOW) is None
    assert anomaly_finding(metric, [200.0, 200.0], None, NOW) is None


def test_absolute_floor_keeps_quiet_databases_quiet():
    metric = ANOMALY_METRICS[0]
    band = SeasonalBand(low=2, median=2, high=3, weeks=4, samples=72)
    # 3 + max(1, 1, 10) = 13
    assert anomaly_threshold(band, metric.relative_floor, metric.absolute_floor) == 13
    assert anomaly_finding(metric, [9.0, 10.0], band, NOW) is None


def test_baseline_window_covers_four_weeks():
    since, until = baseline_window(NOW)
    assert until - since >= timedelta(weeks=4, hours=1)


def test_baseline_band_is_hourly_and_skips_unknown_hours():
    band = SeasonalBand(low=1, median=2, high=3, weeks=4, samples=50)
    profile = {hour_of_week(NOW.replace(minute=0)): band}
    points = baseline_band(profile, NOW - timedelta(hours=2), NOW)
    assert len(points) == 1
    assert points[0].ts == NOW.replace(minute=0) and points[0].high == 3


def test_interval_stddev_is_never_negative():
    # Rounding can leave a tiny negative variance for identical timings.
    baseline = Baseline(1, 3.0, 1, 9.0)
    current = QueryCounters(2, 6.0, 2, 17.999999)
    assert compute_interval(baseline, current).stddev_exec_ms == 0.0
