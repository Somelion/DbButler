import json
import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import psycopg
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from cryptography.fernet import InvalidToken
from psycopg.types.json import Jsonb

from app.alerting import maybe_send_alert, send_report_summary
from app.cache_hit import BLOCK_COUNTERS_QUERY, BlockCounters, interval_hit_ratio
from app.collectors import COLLECTORS
from app.config import settings
from app.crypto import decrypt
from app.db.store import store_conn
from app.health_report import report_summary_lines
from app.host_metrics import (
    HostSourceError,
    choose_filesystem,
    fetch_samples,
    host_metric_values,
    reading_from_samples,
)
from app.index_usage_history import INDEX_USAGE_RETENTION_DAYS, scan_delta
from app.io_stats import io_metric_values, read_io_sample
from app.live_tuples import DEAD_PCT_SQL, LIVE_TUPLES_SQL
from app.log_reader import (
    LogSourceError,
    insert_events,
    read_directory,
    read_via_sql,
    resolve_log_directory,
    target_log_timezone,
)
from app.logging_setup import ProblemLog
from app.logging_setup import first_line as _first_line
from app.pg_stat_statements import DATABASE_TOTALS_QUERY, available_columns, optional_column_sql
from app.pg_stat_statements import is_enabled as pg_stat_statements_enabled
from app.plan_fingerprint import build_explain_sql, build_fingerprint, hash_fingerprint, summarize_fingerprint
from app.priority import score_finding
from app.query_history_delta import (
    Baseline,
    QueryCounters,
    WorkloadSample,
    compute_interval,
    workload_rates,
)
from app.routers.backup_advisor import compute_backup_advisor_findings
from app.routers.backup_source import read_backup_status
from app.routers.config_advisor import compute_config_advisor_findings
from app.routers.dashboard import compute_health
from app.routers.extension_advisor import compute_extension_advisor_findings
from app.routers.index_advisor import compute_index_advisor_findings
from app.routers.pre_upgrade_advisor import compute_pre_upgrade_advisor_findings
from app.routers.replication_advisor import compute_replication_advisor_findings
from app.routers.reports import generate_report, report_link
from app.routers.schema_lint import compute_schema_lint_findings
from app.routers.security_advisor import compute_security_advisor_findings
from app.routers.table_health import compute_all_table_health_findings
from app.routers.wait_events import WAIT_EVENT_SNAPSHOT_QUERY
from app.schemas import IndexFinding
from app.server_logs import parse_log
from app.setting_secrets import snapshot_value
from app.target_backoff import TargetBackoff
from app.target_conn import open_target_connection
from app.time_machine import build_lock_snapshot, diff_settings, setting_value
from app.workload_catalog import fetch_parent_map
from app.workload_extract import EXTRACTOR_VERSION, extract_workload

logger = logging.getLogger(__name__)

# One row per user table per cycle into table_stat_snapshots. The counters
# beyond dead_pct/total_bytes aren't charted yet; they're the history later
# workload features need (scans, writes and I/O per table over time).
#
# Live rows (and so dead_pct) fall back to the catalog estimate after a
# statistics reset, as on Table Health (app/live_tuples.py) — otherwise a
# reset draws every untouched table at 100% dead in Trends.
TABLE_METRICS_QUERY = f"""
    SELECT
        s.schemaname,
        s.relname,
        {DEAD_PCT_SQL} AS dead_pct,
        pg_total_relation_size(c.oid) AS total_bytes,
        {LIVE_TUPLES_SQL} AS n_live_tup,
        s.n_dead_tup,
        s.n_mod_since_analyze,
        s.seq_scan,
        s.seq_tup_read,
        s.idx_scan,
        s.idx_tup_fetch,
        s.n_tup_ins,
        s.n_tup_upd,
        s.n_tup_del,
        s.n_tup_hot_upd,
        io.heap_blks_read,
        io.heap_blks_hit
    FROM pg_stat_user_tables s
    JOIN pg_class c ON c.oid = s.relid
    LEFT JOIN pg_statio_user_tables io ON io.relid = s.relid
"""

TABLE_SNAPSHOT_INSERT = """
    INSERT INTO table_stat_snapshots (
        target_id, schema_name, table_name, dead_pct, total_bytes, n_live_tup, n_dead_tup,
        n_mod_since_analyze, seq_scan, seq_tup_read, idx_scan, idx_tup_fetch, n_tup_ins,
        n_tup_upd, n_tup_del, n_tup_hot_upd, heap_blks_read, heap_blks_hit
    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
"""

INDEX_METRICS_QUERY = """
    SELECT schemaname, relname, indexrelname, idx_scan, idx_tup_read, idx_tup_fetch,
           pg_relation_size(indexrelid)
    FROM pg_stat_user_indexes
"""

INDEX_SNAPSHOT_INSERT = """
    INSERT INTO index_stat_snapshots (
        target_id, schema_name, table_name, index_name, idx_scan, idx_tup_read, idx_tup_fetch, size_bytes
    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
"""

# Top N by total_exec_time, same reasoning as pg_stat_statements.py's
# TOP_QUERIES_QUERY and Schema Lint/Index Advisor's own pg_stat_statements
# reads, just narrower (50 vs. 200) since these rows get persisted every
# cycle rather than read once — distinct queryids aren't naturally bounded
# the way table count is, so this caps Query History's storage growth by
# design.
#
# pg_stat_statements keys its rows by (userid, dbid, queryid, toplevel), so
# one queryid can have several rows (run by different roles, or both
# directly and from inside a function). They're summed into one row per
# queryid here: diffing one of them against a baseline taken from another
# produced false "reset" gaps and garbage deltas. The text shown is the one
# from the heaviest row.
#
# Sprint 13 adds the deeper counters, NULL where the target's extension
# version lacks them (pg_stat_statements.py::OPTIONAL_COLUMNS). The sum of
# squares is rebuilt per row from its population stddev and mean, so the
# interval's stddev comes out exact (query_history_delta.py).
def build_query_history_sql(columns: set[str]) -> str:
    optional = optional_column_sql(columns)

    def summed(name: str, cast: str) -> str:
        source = optional[name]
        return f"sum({source})::{cast}" if source else f"NULL::{cast}"

    stddev = optional["stddev_exec_ms"]
    sumsq = (
        f"sum((power({stddev}, 2) + power(pss.mean_exec_time, 2)) * pss.calls)::float8"
        if stddev
        else "NULL::float8"
    )
    return f"""
    SELECT
        pss.queryid,
        (array_agg(pss.query ORDER BY pss.total_exec_time DESC))[1] AS query,
        sum(pss.calls)::bigint AS calls,
        sum(pss.total_exec_time)::float8 AS total_exec_time,
        sum(pss.rows)::bigint AS rows,
        {sumsq} AS sumsq_exec_ms,
        {summed("total_plan_ms", "float8")} AS total_plan_ms,
        {summed("shared_blks_hit", "bigint")} AS shared_blks_hit,
        {summed("shared_blks_read", "bigint")} AS shared_blks_read,
        {summed("temp_blks_written", "bigint")} AS temp_blks_written
    FROM pg_stat_statements pss
    JOIN pg_database d ON d.oid = pss.dbid
    WHERE d.datname = current_database() AND pss.queryid IS NOT NULL
    GROUP BY pss.queryid
    ORDER BY sum(pss.total_exec_time) DESC
    LIMIT %s
"""


# The statement as it reads against a current (PostgreSQL 13+) extension.
QUERY_HISTORY_QUERY = build_query_history_sql(
    {"stddev_exec_time", "total_plan_time", "shared_blks_hit", "shared_blks_read", "temp_blks_written"}
)
TOP_N_TRACKED_QUERIES = 50

# The previous whole-database pg_stat_statements totals per target, for the
# DB time and query latency trend lines (query_history_delta.py::
# workload_rates). In memory only, like _cache_baselines: after a restart
# the first cycle just starts a new interval.
_workload_baselines: dict = {}
_workload_baselines_lock = threading.Lock()

# How long history stays in the store before run_retention_cycle prunes it.
# No hourly/daily rollups yet (see docs) — this is the simple safeguard until
# chart volume at longer ranges justifies one.
RETENTION_DAYS = 30
# collector_runs is an operational self-log (nothing in the UI reads it); a
# week is plenty to see why a collector has been failing.
COLLECTOR_RUNS_RETENTION_DAYS = 7
# hardware_profiles is append-only on every save from the Hardware Profile
# screen; the newest one per target is "current", a few older ones are kept
# as history.
HARDWARE_PROFILES_KEEP = 20
# Weekly health reports are small and are the long view the 30-day history
# can't give, so a year of them is kept.
REPORT_RETENTION_DAYS = 366
# The audit log (Sprint 16): who did what. A year, like the reports — long
# enough for a yearly review, short enough not to grow without end.
AUDIT_LOG_RETENTION_DAYS = 366
# Login sessions end by themselves (idle timeout, SESSION_MAX_HOURS); the
# row of an ended session is removed a day later.
SESSION_RETENTION_DAYS = 1

# Every store table run_retention_cycle prunes, in the order it runs them.
# %(days)s is the table's retention; a statement with %(target_id)s runs once
# per target so its delete uses the (target_id, collected_at) index instead
# of scanning the whole table. Tables deliberately never pruned are listed in
# RETENTION_EXEMPT_TABLES (tests check every store table is in one or the
# other).
RETENTION_RULES: list[tuple[str, str, int]] = [
    (
        "metric_points",
        "DELETE FROM metric_points WHERE collected_at < now() - (%(days)s * interval '1 day')",
        RETENTION_DAYS,
    ),
    (
        "table_stat_snapshots",
        "DELETE FROM table_stat_snapshots WHERE target_id = %(target_id)s "
        "AND collected_at < now() - (%(days)s * interval '1 day')",
        RETENTION_DAYS,
    ),
    (
        "index_stat_snapshots",
        "DELETE FROM index_stat_snapshots WHERE target_id = %(target_id)s "
        "AND collected_at < now() - (%(days)s * interval '1 day')",
        RETENTION_DAYS,
    ),
    # One small row per index per day, kept long enough for "0 scans in 90
    # days of observation" (Sprint 13, app/index_usage_history.py).
    (
        "index_usage_snapshots",
        "DELETE FROM index_usage_snapshots WHERE target_id = %(target_id)s "
        "AND day < current_date - %(days)s",
        INDEX_USAGE_RETENTION_DAYS,
    ),
    (
        "query_stat_snapshots",
        "DELETE FROM query_stat_snapshots WHERE collected_at < now() - (%(days)s * interval '1 day')",
        RETENTION_DAYS,
    ),
    (
        "query_plan_snapshots",
        "DELETE FROM query_plan_snapshots WHERE collected_at < now() - (%(days)s * interval '1 day')",
        RETENTION_DAYS,
    ),
    # A query that's aged out of the top TOP_N_TRACKED_QUERIES and hasn't
    # resurfaced in RETENTION_DAYS is as good as forgotten — cascades its
    # (already-pruned-or-not) snapshots too.
    (
        "tracked_queries",
        "DELETE FROM tracked_queries WHERE last_seen_at < now() - (%(days)s * interval '1 day')",
        RETENTION_DAYS,
    ),
    # The Workload Map's per-query extraction: checked_at moves on every plan
    # capture, so only a query nobody has planned for RETENTION_DAYS (plan
    # capture switched off, say) ages out. Its relation and join rows go
    # with it (RETENTION_CASCADE_TABLES).
    (
        "query_workload_extracts",
        "DELETE FROM query_workload_extracts WHERE checked_at < now() - (%(days)s * interval '1 day')",
        RETENTION_DAYS,
    ),
    # Incident Time Machine history: lock trees (only written while someone
    # is blocked) and server events.
    (
        "lock_snapshots",
        "DELETE FROM lock_snapshots WHERE target_id = %(target_id)s "
        "AND collected_at < now() - (%(days)s * interval '1 day')",
        RETENTION_DAYS,
    ),
    (
        "target_events",
        "DELETE FROM target_events WHERE occurred_at < now() - (%(days)s * interval '1 day')",
        RETENTION_DAYS,
    ),
    # Server log events (Sprint 15): masked, but statement shapes and plans
    # all the same — kept no longer than the rest of the history.
    (
        "log_events",
        "DELETE FROM log_events WHERE target_id = %(target_id)s "
        "AND occurred_at < now() - (%(days)s * interval '1 day')",
        RETENTION_DAYS,
    ),
    (
        "collector_runs",
        "DELETE FROM collector_runs WHERE finished_at < now() - (%(days)s * interval '1 day')",
        COLLECTOR_RUNS_RETENTION_DAYS,
    ),
    # Kept as long as the metric lines they explain (Time Machine gaps).
    (
        "collector_heartbeats",
        "DELETE FROM collector_heartbeats WHERE target_id = %(target_id)s "
        "AND beat_at < now() - (%(days)s * interval '1 day')",
        RETENTION_DAYS,
    ),
    # The newest run per (target, category) is always kept: Table Health
    # shows "last deep scan" from it even if the nightly job has been off
    # for longer than the retention window.
    (
        "deep_scan_runs",
        "DELETE FROM deep_scan_runs d WHERE d.finished_at < now() - (%(days)s * interval '1 day') "
        "AND EXISTS (SELECT 1 FROM deep_scan_runs n WHERE n.target_id = d.target_id "
        "AND n.category = d.category AND n.finished_at > d.finished_at)",
        RETENTION_DAYS,
    ),
    # Open findings are never pruned, however old. A resolved one that comes
    # back after being pruned is reported as new, the same as a reopened one.
    (
        "deep_scan_findings",
        "DELETE FROM deep_scan_findings WHERE status = 'resolved' "
        "AND resolved_at < now() - (%(days)s * interval '1 day')",
        RETENTION_DAYS,
    ),
    # These two hold real query text, plans and AI responses — not kept
    # longer than the rest of the history.
    (
        "query_analyses",
        "DELETE FROM query_analyses WHERE created_at < now() - (%(days)s * interval '1 day')",
        RETENTION_DAYS,
    ),
    (
        "explain_runs",
        "DELETE FROM explain_runs WHERE created_at < now() - (%(days)s * interval '1 day')",
        RETENTION_DAYS,
    ),
    (
        "index_coverage_analyses",
        "DELETE FROM index_coverage_analyses WHERE created_at < now() - (%(days)s * interval '1 day')",
        RETENTION_DAYS,
    ),
    (
        "health_reports",
        "DELETE FROM health_reports WHERE generated_at < now() - (%(days)s * interval '1 day')",
        REPORT_RETENTION_DAYS,
    ),
    # A maintenance window that ended long ago no longer mutes anything.
    (
        "maintenance_windows",
        "DELETE FROM maintenance_windows WHERE ends_at < now() - (%(days)s * interval '1 day')",
        RETENTION_DAYS,
    ),
    (
        "audit_log",
        "DELETE FROM audit_log WHERE at < now() - (%(days)s * interval '1 day')",
        AUDIT_LOG_RETENTION_DAYS,
    ),
    (
        "user_sessions",
        "DELETE FROM user_sessions WHERE expires_at < now() - (%(days)s * interval '1 day') "
        "OR last_seen_at < now() - (%(days)s * interval '1 day')",
        SESSION_RETENTION_DAYS,
    ),
    # "Remind me later" on a warning (UX3): useless once it has run out.
    (
        "notice_snoozes",
        "DELETE FROM notice_snoozes WHERE until < now() - (%(days)s * interval '1 day')",
        RETENTION_DAYS,
    ),
    (
        "hardware_profiles",
        "DELETE FROM hardware_profiles WHERE id IN ("
        "SELECT id FROM (SELECT id, row_number() OVER (PARTITION BY target_id ORDER BY created_at DESC) AS rn "
        "FROM hardware_profiles) ranked WHERE rn > %(days)s)",
        HARDWARE_PROFILES_KEEP,
    ),
]

# Configuration and things a user created on purpose — never pruned by age.
RETENTION_EXEMPT_TABLES = frozenset(
    {
        "targets",
        "pgbouncer_connections",
        # Local users (Sprint 16): disabled, never deleted, so the audit log
        # keeps a name for everything.
        "users",
        # One row per target: where its host metrics come from (Sprint 14).
        "host_metric_sources",
        # One row per target each: where its server log and its backup
        # tool status come from (Sprint 15).
        "log_sources",
        "backup_sources",
        "archived_findings",
        # Snooze, acknowledgement, owner and note per finding: a person's
        # decision, kept like an archive entry until the target is removed.
        "finding_states",
        "tracked_indexes",
        # Each row is the only copy of a dropped index's definition (Undo):
        # kept for as long as the target exists. A few rows per drop, ever.
        "applied_actions",
        "scheduler_jobs",
        "ai_settings",
        "alert_settings",
        "dashboard_settings",
        # One row per user: their own Dashboard layout (UX4).
        "user_dashboard_settings",
        # One row per changed severity threshold (Settings → Thresholds).
        "threshold_settings",
        "schema_migrations",
        # One row per target, overwritten on every read: the baseline the
        # next configuration diff compares against.
        "settings_snapshots",
    }
)

# Child tables with no age of their own: replaced in place and deleted by
# ON DELETE CASCADE with the parent table named here, which has a rule above.
RETENTION_CASCADE_TABLES = {
    "query_relation_access": "query_workload_extracts",
    "query_join_edges": "query_workload_extracts",
}

# Every job's cadence now lives in the scheduler_jobs table (editable from the
# Settings screen, hot-swapped in below via reconcile()) rather than as a
# module constant — see docs/DATA_MODEL.md. These two module-level bits of
# state exist only to make that hotswap efficient/safe:
#   _scheduler                — set once in start_scheduler(), so a router
#                                (routers/scheduler_settings.py) can trigger a
#                                reconcile() without the instance being
#                                threaded through FastAPI dependency injection.
#   _last_applied_signatures   — the (job_kind, interval_seconds, cron_expr,
#                                enabled) tuple most recently applied to the
#                                live scheduler for each job_name. reconcile()
#                                only touches a job whose signature actually
#                                changed (or that's missing live) — see its
#                                docstring for why an unconditional
#                                add_job(replace_existing=True) on every tick
#                                would be a bug, not just extra work.
_scheduler: BackgroundScheduler | None = None
_last_applied_signatures: dict[str, tuple] = {}

# Targets whose connect failed recently are skipped by the frequent jobs for
# a while (app/target_backoff.py). The nightly deep scan ignores it.
_backoff = TargetBackoff()

# The previous pg_stat_database block-counter sample per target, for the
# interval cache hit rate (app/cache_hit.py). In memory only: after a
# restart the first sample just starts a new interval.
_cache_baselines: dict = {}
_cache_baselines_lock = threading.Lock()

RECONCILE_SELF_HEAL_MINUTES = 5

# Jobs whose very first scheduling (process startup, nothing live yet) should
# fire immediately rather than waiting a full interval — matches this app's
# original startup behavior before cadence moved into the database. Deep scan
# and retention are cheap to leave on their normal cadence from a cold start.
IMMEDIATE_ON_FIRST_SCHEDULE = {
    "collection_cycle",
    "table_metrics_cycle",
    "query_history_cycle",
    "plan_regression_cycle",
    "live_findings_cycle",
    "io_stats_cycle",
    "host_metrics_cycle",
    "log_read_cycle",
    "backup_status_cycle",
}

# Cron jobs that run at startup when an occurrence was missed while the
# backend was down. The nightly deep scan is at 02:00; on a backend that
# isn't running then (a laptop install) it never ran, and its findings sat
# open for weeks after the problem — or the check — had changed. Each SQL
# returns the last run's start. "index advisor" stands for a full scan: the
# Table Health "Run Deep Scan Now" button records only "table health".
CATCH_UP_LAST_RUN_SQL = {
    "deep_scan": "SELECT max(started_at) FROM deep_scan_runs WHERE category = 'index advisor'",
}

# Every category routers/dashboard.py::compute_health can emit a Finding
# under — reconciled explicitly by name (not inferred from whichever
# categories happen to appear in a given cycle's findings) so a category
# that's gone healthy again still gets its stale open finding resolved; see
# _collect_live_findings below. "pooler" only ever appears for a target with
# a PgBouncer connection configured, "query intelligence" only for the
# always-possible pg_stat_statements-not-installed finding — both are still
# safe to reconcile unconditionally even when absent every cycle.
#
# "replication advisor" and "backup advisor" also appear in DEEP_SCAN_CHECKS
# below (compute_health calls the exact same finding functions those two
# Advisor tabs use — see app/replication_advisor.py::build_replication_status,
# app/backup_advisor.py::build_backup_status). Reconciling them from both the
# fast live cycle (this one, default 60s) and the nightly deep scan is
# intentional, not a duplicate-write bug: both sources always compute the
# same finding set for the same target, so this just means a broken replica
# or failed WAL archiving alerts within a minute instead of waiting for the
# next nightly run.
DASHBOARD_FINDING_CATEGORIES = [
    "connections",
    "locks",
    # Before 0.4.0 "bloat" held the dead-row finding (bloat-<schema>-<table>);
    # it now holds real bloat (table-bloat-…), and dead rows have their own
    # category. Old open bloat-… rows resolve on the first cycle, since
    # nothing produces those ids any more.
    "dead rows",
    "bloat",
    "cache",
    "checkpoints",
    "wraparound",
    "autovacuum",
    "xmin horizon",
    "replication advisor",
    "backup advisor",
    "pooler",
    "query intelligence",
    # Sprint 14, from DbButler's own host and I/O history
    # (app/host_io_findings.py): "disk" only for a target with a host source.
    "disk",
    "io",
]

# "table health" is deliberately absent here — compute_all_table_health_findings
# needs target_id (its growth-forecast check reads pgdba-store's own
# table_stat_snapshots, not just the target via cur), unlike the other
# categories' compute_fn(cur)-only signature, so it's added separately in
# _deep_scan_target/run_table_health_deep_scan_now below via
# _table_health_compute_fn rather than forcing an unused target_id parameter
# onto every other category.
DEEP_SCAN_CHECKS = [
    ("index advisor", compute_index_advisor_findings),
    ("schema lint", compute_schema_lint_findings),
    ("configuration advisor", compute_config_advisor_findings),
    ("replication advisor", compute_replication_advisor_findings),
    ("backup advisor", compute_backup_advisor_findings),
    ("pre-upgrade advisor", compute_pre_upgrade_advisor_findings),
    ("security advisor", compute_security_advisor_findings),
    ("extension advisor", compute_extension_advisor_findings),
]


def _active_targets(conn):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id, host, port, dbname, username, encrypted_password, sslmode "
            "FROM targets WHERE is_active"
        )
        return cur.fetchall()


def _connect_target(target_row, autocommit: bool = True) -> psycopg.Connection:
    """Same session limits (statement/lock/idle timeouts) and
    application_name as every request-path connection — see
    app/target_conn.py::open_target_connection. Autocommit by default: the
    scheduler only reads, so there's no transaction worth holding open, and
    one failed statement doesn't abort the rest of the cycle's queries."""
    _target_id, host, port, dbname, username, enc_password, sslmode = target_row
    return open_target_connection(
        host, port, dbname, username, decrypt(enc_password), sslmode, autocommit=autocommit
    )


class TargetUnreachable(psycopg.OperationalError):
    """The connect itself failed. Already logged (once, by _target_session),
    so the jobs that catch it don't log it again."""


# Recurring problems (a target down, a query it refuses, a store write that
# keeps failing) are logged when they start, change or clear — not on every
# 15/30/60-second cycle. See app/logging_setup.py.
_problems = ProblemLog(logger)


@contextmanager
def _target_session(target_row):
    """One autocommit connection for one target's whole cycle, feeding the
    connect backoff: a failed connect pushes the target's next attempt out,
    a successful one clears it."""
    target_id = target_row[0]
    try:
        conn = _connect_target(target_row)
    except psycopg.OperationalError as exc:
        _backoff.record_failure(target_id)
        _problems.problem(
            (target_id, "connect"), "target %s unreachable, jobs back off: %s", target_id, _first_line(exc)
        )
        _record_reachability(target_id, False, _first_line(exc))
        raise TargetUnreachable(str(exc)) from exc
    _backoff.record_success(target_id)
    _problems.resolved((target_id, "connect"), "target %s reachable again", target_id)
    _record_reachability(target_id, True)
    with conn:
        yield conn


# Whether each target's last background connect worked, as last written to
# targets.last_test_ok. The connection test on the Connections screen sets
# that column too; this keeps it current between tests, so the database
# switcher's status dot turns red when a database goes down and green when
# it's back. Written only when it changes, not every cycle.
_reachability: dict = {}


def _record_reachability(target_id, ok: bool, message: str | None = None) -> None:
    if _reachability.get(target_id) == ok:
        return
    try:
        with store_conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                UPDATE targets SET last_test_ok = %s, last_test_at = now(), last_test_message = %s
                WHERE id = %s AND last_test_ok IS DISTINCT FROM %s
                """,
                (ok, message, target_id, ok),
            )
            conn.commit()
    except psycopg.Error as exc:
        _problems.problem(
            ("reachability", target_id), "saving target %s status failed: %s", target_id, _first_line(exc)
        )
        return
    _problems.resolved(("reachability", target_id), "saving target %s status works again", target_id)
    _reachability[target_id] = ok


def _job_failed(job: str, target_id, exc: BaseException) -> None:
    """Call from inside an except block. A database error is an external
    problem, logged once (ProblemLog); anything else is unexpected and
    logged with its traceback. An unreachable target was already logged."""
    if isinstance(exc, TargetUnreachable):
        return
    if isinstance(exc, psycopg.Error):
        _problems.problem((target_id, job), "%s failed for target %s: %s", job, target_id, _first_line(exc))
    else:
        logger.exception("%s failed for target %s", job, target_id)


def _job_ok(job: str, target_id) -> None:
    _problems.resolved((target_id, job), "%s works again for target %s", job, target_id)


def _target_label(target_row) -> str:
    """A human-readable identifier for alert messages (app/alerting.py) —
    the target's own friendly `name` isn't in _active_targets'/_run_deep_
    scan_category's target_row tuple, so host/dbname stands in instead."""
    _target_id, host, _port, dbname, *_rest = target_row
    return f"{host}/{dbname}"


def _record_collector_run(cur, target_id, job_name: str, started_at, errors: list[str]) -> None:
    cur.execute(
        """
        INSERT INTO collector_runs (target_id, job_name, started_at, status, error)
        VALUES (%s, %s, %s, %s, %s)
        """,
        (target_id, job_name, started_at, "error" if errors else "ok", "; ".join(errors) or None),
    )


def _run_query(target_conn, cur, label: str, errors: list[str], query: str, params=None) -> list | None:
    """Runs one read on an autocommit connection, recording a failure in
    `errors` and carrying on with the next query. A dropped connection isn't
    worth carrying on with, so that's re-raised."""
    key = (target_conn.info.host, target_conn.info.port, target_conn.info.dbname, label)
    try:
        cur.execute(query, params)
        rows = cur.fetchall()
    except psycopg.Error as exc:
        if target_conn.broken:
            raise
        errors.append(f"{label}: {exc}")
        _problems.problem(
            key, "%s failed on %s/%s: %s", label, target_conn.info.host, target_conn.info.dbname, _first_line(exc)
        )
        return None
    _problems.resolved(key, "%s works again on %s/%s", label, target_conn.info.host, target_conn.info.dbname)
    return rows


HEARTBEAT_INSERT = "INSERT INTO collector_heartbeats (target_id, status, interval_seconds) VALUES (%s, %s, %s)"


def _collection_interval_seconds() -> int | None:
    """The collection_cycle interval currently live in the scheduler (from
    scheduler_jobs via reconcile), stored with each heartbeat so the Time
    Machine judges gaps by the cadence of the time."""
    signature = _last_applied_signatures.get("collection_cycle")
    if not signature or signature[0] != "interval":
        return None
    return signature[1]


def _record_skipped_heartbeat(target_row) -> None:
    """A target in connect backoff is skipped by the collection cycle, but
    still gets a heartbeat: the collector was running, the database wasn't
    reachable. Without it the skip would look like the collector was down."""
    try:
        with store_conn() as conn, conn.cursor() as cur:
            cur.execute(HEARTBEAT_INSERT, (target_row[0], "unreachable", _collection_interval_seconds()))
            conn.commit()
    except psycopg.Error as exc:
        _problems.problem(("heartbeat", target_row[0]), "saving heartbeat failed: %s", _first_line(exc))


def _sample_cache_hit_ratio(target_id, counters_row) -> float | None:
    if counters_row is None:
        return None
    current = BlockCounters(*counters_row)
    with _cache_baselines_lock:
        ratio, baseline = interval_hit_ratio(_cache_baselines.get(target_id), current)
        _cache_baselines[target_id] = baseline
    return ratio


def _collect_point_metrics(target_row):
    """The single-value COLLECTORS plus the interval cache hit rate, all on
    one connection, into metric_points."""
    target_id = target_row[0]
    started_at = datetime.now(timezone.utc)
    errors: list[str] = []
    values: list[tuple[str, float]] = []
    heartbeat_status = "ok"

    try:
        with _target_session(target_row) as target_conn, target_conn.cursor() as cur:
            for collector in COLLECTORS:
                rows = _run_query(target_conn, cur, collector.name, errors, collector.query)
                if rows and rows[0][0] is not None:
                    values.append((collector.metric_name, rows[0][0]))
            rows = _run_query(target_conn, cur, "cache_hit_ratio", errors, BLOCK_COUNTERS_QUERY)
            ratio = _sample_cache_hit_ratio(target_id, rows[0] if rows else None)
            if ratio is not None:
                values.append(("cache_hit_ratio", ratio))
    except Exception as exc:
        errors.append(str(exc))
        if isinstance(exc, TargetUnreachable):
            heartbeat_status = "unreachable"
        _job_failed("metrics collection", target_id, exc)
    else:
        _job_ok("metrics collection", target_id)

    with store_conn() as conn, conn.cursor() as cur:
        if values:
            cur.executemany(
                "INSERT INTO metric_points (target_id, metric_name, value) VALUES (%s, %s, %s)",
                [(target_id, metric_name, value) for metric_name, value in values],
            )
        _record_collector_run(cur, target_id, "collection", started_at, errors)
        cur.execute(HEARTBEAT_INSERT, (target_id, heartbeat_status, _collection_interval_seconds()))
        conn.commit()


def _collect_table_metrics(target_row):
    """Per-table and per-index snapshots plus the wait-event breakdown, on
    one connection. The wait events (WAIT_EVENT_SNAPSHOT_QUERY, shared with
    the live endpoint in routers/wait_events.py) feed the Trends screen's
    Wait Events history; they ride along on this job's cadence (5 min by
    default) since, like the table snapshots, they're "moderate cardinality,
    moderate cadence" detail rather than the 30s single-value COLLECTORS."""
    target_id = target_row[0]
    started_at = datetime.now(timezone.utc)
    errors: list[str] = []
    table_rows = index_rows = wait_rows = None

    try:
        with _target_session(target_row) as target_conn, target_conn.cursor() as cur:
            table_rows = _run_query(target_conn, cur, "table_metrics", errors, TABLE_METRICS_QUERY)
            index_rows = _run_query(target_conn, cur, "index_metrics", errors, INDEX_METRICS_QUERY)
            wait_rows = _run_query(target_conn, cur, "wait_events", errors, WAIT_EVENT_SNAPSHOT_QUERY)
    except Exception as exc:
        errors.append(str(exc))
        _job_failed("table metrics collection", target_id, exc)
    else:
        _job_ok("table metrics collection", target_id)

    with store_conn() as conn, conn.cursor() as cur:
        if table_rows:
            cur.executemany(TABLE_SNAPSHOT_INSERT, [(target_id, *row) for row in table_rows])
        if index_rows:
            cur.executemany(INDEX_SNAPSHOT_INSERT, [(target_id, *row) for row in index_rows])
            _record_index_usage(cur, target_id, index_rows)
        if wait_rows:
            cur.executemany(
                "INSERT INTO metric_points (target_id, metric_name, value, labels) VALUES (%s, %s, %s, %s)",
                [(target_id, "wait_event_count", count, Jsonb({"category": category})) for category, count in wait_rows],
            )
        _record_collector_run(cur, target_id, "table_metrics", started_at, errors)
        conn.commit()


INDEX_USAGE_LATEST_QUERY = """
    SELECT DISTINCT ON (schema_name, index_name) schema_name, index_name, idx_scan
    FROM index_usage_snapshots
    WHERE target_id = %s
    ORDER BY schema_name, index_name, day DESC
"""

INDEX_USAGE_UPSERT = """
    INSERT INTO index_usage_snapshots (target_id, schema_name, table_name, index_name, day, scans, idx_scan)
    VALUES (%s, %s, %s, %s, current_date, %s, %s)
    ON CONFLICT (target_id, schema_name, index_name, day) DO UPDATE
    SET scans = index_usage_snapshots.scans + EXCLUDED.scans,
        idx_scan = EXCLUDED.idx_scan,
        table_name = EXCLUDED.table_name
"""


def _record_index_usage(cur, target_id, index_rows) -> None:
    """Adds this reading's idx_scan delta per index to today's
    index_usage_snapshots row (Sprint 13). Riding on the table metrics
    cadence (5 min by default) rather than a daily job means a statistics
    reset loses at most one interval's scans. The rules for a first
    sighting and a reset are in app/index_usage_history.py::scan_delta."""
    cur.execute(INDEX_USAGE_LATEST_QUERY, (target_id,))
    previous = {(schema, index_name): idx_scan for schema, index_name, idx_scan in cur.fetchall()}
    cur.executemany(
        INDEX_USAGE_UPSERT,
        [
            (
                target_id,
                schema,
                table_name,
                index_name,
                scan_delta(previous.get((schema, index_name)), idx_scan or 0),
                idx_scan or 0,
            )
            for schema, table_name, index_name, idx_scan, *_rest in index_rows
        ],
    )


def _collect_query_history(target_row):
    """Reads the top TOP_N_TRACKED_QUERIES queryids and turns each one's
    cumulative counters into this interval's delta against the baseline
    recorded in tracked_queries — the rules for a first sighting, a reset, a
    baseline from an older version and an idle interval are in
    app/query_history_delta.py::compute_interval."""
    target_id = target_row[0]
    started_at = datetime.now(timezone.utc)
    errors: list[str] = []
    rows = []
    totals = None

    try:
        with _target_session(target_row) as target_conn, target_conn.cursor() as cur:
            if pg_stat_statements_enabled(cur):
                history_sql = build_query_history_sql(available_columns(cur))
                rows = _run_query(
                    target_conn, cur, "query_history", errors, history_sql, (TOP_N_TRACKED_QUERIES,)
                ) or []
                totals_rows = _run_query(target_conn, cur, "database_totals", errors, DATABASE_TOTALS_QUERY)
                if totals_rows and totals_rows[0][0] is not None:
                    totals = WorkloadSample(started_at.timestamp(), totals_rows[0][0], totals_rows[0][1] or 0.0)
    except Exception as exc:
        errors.append(str(exc))
        _job_failed("query history collection", target_id, exc)
    else:
        _job_ok("query history collection", target_id)

    workload_metrics = _workload_metric_values(target_id, totals)

    with store_conn() as conn, conn.cursor() as cur:
        baselines = {}
        if rows:
            cur.execute(
                """
                SELECT queryid, id, last_calls, last_total_exec_ms, last_rows, last_sumsq_exec_ms,
                       last_total_plan_ms, last_shared_blks_hit, last_shared_blks_read, last_temp_blks_written
                FROM tracked_queries WHERE target_id = %s AND queryid = ANY(%s)
                """,
                (target_id, [row[0] for row in rows]),
            )
            baselines = {row[0]: (row[1], Baseline(*row[2:])) for row in cur.fetchall()}

        for queryid, query_text, calls, total_exec_time, row_count, *deeper in rows:
            current = QueryCounters(calls or 0, total_exec_time or 0.0, row_count or 0, *deeper)
            existing = baselines.get(queryid)
            if existing is None:
                cur.execute(
                    """
                    INSERT INTO tracked_queries (
                        target_id, queryid, query_text, last_calls, last_total_exec_ms, last_rows,
                        last_sumsq_exec_ms, last_total_plan_ms, last_shared_blks_hit, last_shared_blks_read,
                        last_temp_blks_written
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (target_id, queryid, query_text, *current),
                )
                continue

            tracked_id, baseline = existing
            interval = compute_interval(baseline, current)
            cur.execute(
                """
                UPDATE tracked_queries
                SET query_text = %s, last_calls = %s, last_total_exec_ms = %s, last_rows = %s,
                    last_sumsq_exec_ms = %s, last_total_plan_ms = %s, last_shared_blks_hit = %s,
                    last_shared_blks_read = %s, last_temp_blks_written = %s, last_seen_at = now()
                WHERE id = %s
                """,
                (query_text, *current, tracked_id),
            )
            if interval is not None:
                cur.execute(
                    """
                    INSERT INTO query_stat_snapshots (
                        tracked_query_id, calls, mean_exec_ms, rows, stddev_exec_ms, mean_plan_ms,
                        shared_blks_hit, shared_blks_read, temp_blks_written
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (tracked_id, *interval),
                )

        if workload_metrics:
            cur.executemany(
                "INSERT INTO metric_points (target_id, metric_name, value) VALUES (%s, %s, %s)",
                [(target_id, name, value) for name, value in workload_metrics],
            )
        _record_collector_run(cur, target_id, "query_history", started_at, errors)
        conn.commit()


def _workload_metric_values(target_id, totals: WorkloadSample | None) -> list[tuple[str, float]]:
    """The whole database's DB time per second and mean query latency since
    the previous cycle (Sprint 13), as metric_points values. Feeds Trends and
    the anomaly check (app/baselines.py)."""
    if totals is None:
        return []
    with _workload_baselines_lock:
        previous = _workload_baselines.get(target_id)
        _workload_baselines[target_id] = totals
    rates = workload_rates(previous, totals)
    if rates is None:
        return []
    values = [("db_time_per_second", rates.db_time_per_second)]
    if rates.mean_latency_ms is not None:
        values.append(("query_latency_ms", rates.mean_latency_ms))
    return values


def _capture_query_plans(target_row):
    """For each of this target's already-tracked queries (Query History's
    top TOP_N_TRACKED_QUERIES), runs a non-executing EXPLAIN
    (app/plan_fingerprint.py::build_explain_sql) and stores a new
    query_plan_snapshots row only when the plan's structural fingerprint
    actually changed since the last capture — the raw material
    routers/plan_regressions.py compares against query_stat_snapshots'
    latency history to flag a regression. Reads tracked_queries and writes
    query_plan_snapshots as two separate store_conn passes around the target
    EXPLAIN work, same shape as _collect_query_history's target-then-store
    ordering. Each EXPLAIN is its own autocommit statement, so the locks it
    takes for planning are released straight away rather than held until all
    of them are done.

    The same plans feed the Workload Map: app/workload_extract.py reads the
    tables and joins out of each one (partitions and chunks folded onto
    their parent via one catalog read per cycle), and
    _store_workload_extracts records them, plus why a query couldn't be
    planned, for routers/workload_graph.py's coverage figure."""
    target_id = target_row[0]
    started_at = datetime.now(timezone.utc)
    errors: list[str] = []

    with store_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT id, query_text FROM tracked_queries WHERE target_id = %s", (target_id,))
        tracked = cur.fetchall()

    captures = []
    # (tracked_id, status, error, plan root or None)
    outcomes: list[tuple] = []
    parent_map: dict = {}
    parent_map_ok = False

    try:
        with _target_session(target_row) as target_conn, target_conn.cursor() as cur:
            cur.execute("SHOW server_version_num")
            version_num = int(cur.fetchone()[0])

            for tracked_id, query_text in tracked:
                explain_sql = build_explain_sql(query_text, version_num)
                if explain_sql is None:
                    outcomes.append((tracked_id, "needs_generic_plan", None, None))
                    continue

                try:
                    cur.execute(explain_sql)
                    plan_payload = cur.fetchone()[0]
                except psycopg.Error as exc:
                    # Not every pg_stat_statements entry is EXPLAIN-able (a
                    # utility statement, or query text that no longer parses
                    # standalone) — skip it. Autocommit means the failure
                    # doesn't affect the next EXPLAIN, unless the connection
                    # itself is gone.
                    if target_conn.broken:
                        raise
                    outcomes.append((tracked_id, "explain_failed", _first_line(exc), None))
                    continue

                plan_list = plan_payload if isinstance(plan_payload, list) else json.loads(plan_payload)
                plan_root = plan_list[0]["Plan"]
                fingerprint = build_fingerprint(plan_root)
                captures.append(
                    (tracked_id, hash_fingerprint(fingerprint), summarize_fingerprint(fingerprint), fingerprint)
                )
                outcomes.append((tracked_id, "ok", None, plan_root))

            if any(plan is not None for *_rest, plan in outcomes):
                # The Workload Map's own catalog read: a failure here is
                # logged, not recorded against the plan regression run, whose
                # plans were all captured fine.
                try:
                    parent_map = fetch_parent_map(cur)
                    parent_map_ok = True
                except psycopg.Error as exc:
                    if target_conn.broken:
                        raise
                    _job_failed("workload parent map", target_id, exc)
                else:
                    _job_ok("workload parent map", target_id)
    except Exception as exc:
        errors.append(str(exc))
        _job_failed("plan capture", target_id, exc)
    else:
        _job_ok("plan capture", target_id)

    # Without the parent map, partitions and chunks can't be folded onto
    # their tables, and storing that would replace good extractions with a
    # map of chunk names. Only the queries that couldn't be planned are
    # recorded then; everything else keeps its last extraction.
    extracts = []
    try:
        for tracked_id, status, error, plan in outcomes:
            if plan is None:
                extracts.append((tracked_id, status, error, None))
            elif parent_map_ok:
                extracts.append((tracked_id, status, error, extract_workload(plan, parent_map)))
    except Exception:
        logger.exception("workload extraction failed for target %s", target_id)
        extracts = []

    with store_conn() as conn, conn.cursor() as cur:
        for tracked_id, fingerprint_hash, plan_summary, fingerprint in captures:
            cur.execute(
                """
                SELECT fingerprint_hash FROM query_plan_snapshots
                WHERE tracked_query_id = %s ORDER BY collected_at DESC LIMIT 1
                """,
                (tracked_id,),
            )
            last = cur.fetchone()
            if last is not None and last[0] == fingerprint_hash:
                continue
            cur.execute(
                """
                INSERT INTO query_plan_snapshots (tracked_query_id, fingerprint_hash, plan_summary, plan_json)
                VALUES (%s, %s, %s, %s)
                """,
                (tracked_id, fingerprint_hash, plan_summary, Jsonb(fingerprint)),
            )
        # In its own savepoint: whatever goes wrong storing the Workload Map
        # (a tracked query deleted by retention mid-cycle, say) must not roll
        # back the plan snapshots above.
        try:
            with conn.transaction():
                _store_workload_extracts(cur, extracts)
        except Exception:
            logger.exception("storing workload extracts failed for target %s", target_id)
        _record_collector_run(cur, target_id, "plan_regression", started_at, errors)
        conn.commit()



def _store_workload_extracts(cur, extracts) -> None:
    """Upserts one query_workload_extracts row per planned (or unplannable)
    query. Child rows are only rewritten when the extraction's hash changed,
    so a steady workload costs one UPDATE per query per cycle. An EXPLAIN
    that fails after an earlier success (a lock timeout, say) keeps the last
    good extraction — the map shouldn't lose an edge to one bad cycle — and
    just records the error."""
    for tracked_id, status, error, extract in extracts:
        digest = extract.digest() if extract is not None else None
        cur.execute(
            "SELECT status, extract_hash FROM query_workload_extracts WHERE tracked_query_id = %s",
            (tracked_id,),
        )
        existing = cur.fetchone()
        keep_previous = existing is not None and existing[0] == "ok" and status == "explain_failed"
        if existing is not None and (keep_previous or (existing[0] == status and existing[1] == digest)):
            cur.execute(
                "UPDATE query_workload_extracts SET checked_at = now(), error = %s WHERE tracked_query_id = %s",
                (error, tracked_id),
            )
            continue

        cur.execute(
            """
            INSERT INTO query_workload_extracts (tracked_query_id, status, error, extract_hash, extractor_version)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (tracked_query_id) DO UPDATE SET
                status = EXCLUDED.status,
                error = EXCLUDED.error,
                extract_hash = EXCLUDED.extract_hash,
                extractor_version = EXCLUDED.extractor_version,
                checked_at = now(),
                changed_at = now()
            """,
            (tracked_id, status, error, digest, EXTRACTOR_VERSION),
        )
        cur.execute("DELETE FROM query_relation_access WHERE tracked_query_id = %s", (tracked_id,))
        cur.execute("DELETE FROM query_join_edges WHERE tracked_query_id = %s", (tracked_id,))
        if extract is None:
            continue
        cur.executemany(
            """
            INSERT INTO query_relation_access (
                tracked_query_id, schema_name, table_name, access_kinds, filter_columns, referenced_columns
            ) VALUES (%s, %s, %s, %s, %s, %s)
            """,
            [
                (
                    tracked_id,
                    r.table.schema,
                    r.table.name,
                    sorted(r.access_kinds),
                    sorted(r.filter_columns),
                    sorted(r.referenced_columns),
                )
                for r in extract.relations
            ],
        )
        cur.executemany(
            """
            INSERT INTO query_join_edges (
                tracked_query_id, left_schema, left_table, right_schema, right_table,
                left_columns, right_columns, join_type, join_strategy
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            [
                (
                    tracked_id,
                    j.left.schema,
                    j.left.name,
                    j.right.schema,
                    j.right.name,
                    j.left_columns,
                    j.right_columns,
                    j.join_type,
                    j.join_strategy,
                )
                for j in extract.joins
            ],
        )


def _run_guarded(fn: Callable, target_row) -> None:
    # One target's failure must not stop the others. Jobs without their own
    # error handling (the lock snapshot, events) land here: a database error
    # is logged once, anything else with its traceback.
    job = fn.__name__.strip("_").replace("_", " ")
    try:
        fn(target_row)
    except Exception as exc:
        _job_failed(job, target_row[0], exc)
    else:
        _job_ok(job, target_row[0])


def _for_each_target(
    fn: Callable, *, respect_backoff: bool = True, on_skipped: Callable | None = None
) -> None:
    """Runs fn(target_row) for every active target, up to
    settings.scheduler_max_parallel_targets at a time, so one slow or
    unreachable target no longer delays every other target's collection.
    Targets in connect backoff are skipped unless respect_backoff is False;
    on_skipped(target_row), if given, is called for each skipped one."""
    with store_conn() as conn:
        targets = _active_targets(conn)
    if respect_backoff:
        skipped = [target_row for target_row in targets if not _backoff.should_attempt(target_row[0])]
        targets = [target_row for target_row in targets if target_row not in skipped]
        if on_skipped is not None:
            for target_row in skipped:
                on_skipped(target_row)
    if not targets:
        return
    if len(targets) == 1:
        _run_guarded(fn, targets[0])
        return
    workers = max(1, min(settings.scheduler_max_parallel_targets, len(targets)))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix=fn.__name__) as pool:
        for target_row in targets:
            pool.submit(_run_guarded, fn, target_row)


# --- Sprint 14: Postgres I/O counters and host metrics -----------------------

# The previous I/O sample and host reading per target, for per-second rates
# (app/io_stats.py, app/host_metrics.py). In memory only: after a restart the
# first sample just starts a new interval.
_io_baselines: dict = {}
_host_readings: dict = {}
_host_baselines_lock = threading.Lock()

# SHOW data_directory per target, for picking the filesystem whose free
# space matters when no mountpoint is configured: (read at, path or None).
_data_directories: dict = {}
DATA_DIRECTORY_CACHE_SECONDS = 3600
DATA_DIRECTORY_RETRY_SECONDS = 300

METRIC_INSERT_WITH_LABELS = "INSERT INTO metric_points (target_id, metric_name, value, labels) VALUES (%s, %s, %s, %s)"


def _metric_rows(target_id, values: list[tuple[str, float, dict | None]]) -> list[tuple]:
    return [(target_id, name, value, Jsonb(labels) if labels else None) for name, value, labels in values]


def _collect_io_stats(target_row):
    """pg_stat_io, WAL position and checkpointer counters as per-second
    rates since the previous sample (app/io_stats.py), into metric_points."""
    target_id = target_row[0]
    started_at = datetime.now(timezone.utc)
    errors: list[str] = []
    sample = None
    try:
        with _target_session(target_row) as target_conn, target_conn.cursor() as cur:
            sample = read_io_sample(cur, time.time())
    except Exception as exc:
        errors.append(str(exc))
        _job_failed("I/O stats collection", target_id, exc)
    else:
        _job_ok("I/O stats collection", target_id)

    values = []
    if sample is not None:
        with _host_baselines_lock:
            previous = _io_baselines.get(target_id)
            _io_baselines[target_id] = sample
        values = io_metric_values(previous, sample)

    with store_conn() as conn, conn.cursor() as cur:
        if values:
            cur.executemany(METRIC_INSERT_WITH_LABELS, _metric_rows(target_id, values))
        _record_collector_run(cur, target_id, "io_stats", started_at, errors)
        conn.commit()


def _data_directory(target_row) -> str | None:
    """The server's data directory, cached; None when the monitoring role
    may not read it (it needs pg_read_all_settings, part of pg_monitor) or
    the target is down — the host collector then falls back to "/"."""
    target_id = target_row[0]
    now = time.time()
    cached = _data_directories.get(target_id)
    if cached is not None:
        read_at, path = cached
        if now - read_at < (DATA_DIRECTORY_CACHE_SECONDS if path else DATA_DIRECTORY_RETRY_SECONDS):
            return path
    path = None
    try:
        with _target_session(target_row) as target_conn, target_conn.cursor() as cur:
            cur.execute("SHOW data_directory")
            path = cur.fetchone()[0]
    except Exception as exc:  # noqa: BLE001 — a fallback, never a reason to skip the reading
        logger.debug("data_directory for target %s not readable: %s", target_id, _first_line(exc))
    _data_directories[target_id] = (now, path)
    return path


HOST_SOURCE_QUERY = (
    "SELECT kind, url, instance, mountpoint, encrypted_token FROM host_metric_sources WHERE target_id = %s"
)


def _collect_host_metrics(target_row):
    """One reading from the target's host metrics source, if it has one
    (app/host_metrics.py), into metric_points; the source's last status is
    kept on its row for the Connections screen."""
    target_id = target_row[0]
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(HOST_SOURCE_QUERY, (target_id,))
        source = cur.fetchone()
    if source is None:
        return

    kind, url, instance, mountpoint, encrypted_token = source
    started_at = datetime.now(timezone.utc)
    errors: list[str] = []
    values = []
    try:
        token = decrypt(encrypted_token) if encrypted_token else None
        reading = reading_from_samples(fetch_samples(kind, url, instance, token), time.time())
        data_directory = None if mountpoint else _data_directory(target_row)
        filesystem = choose_filesystem(reading.filesystems, mountpoint, data_directory)
        with _host_baselines_lock:
            previous = _host_readings.get(target_id)
            _host_readings[target_id] = reading
        values = host_metric_values(previous, reading, filesystem)
    except InvalidToken:
        errors.append("The stored token can no longer be decrypted (SECRET_KEY changed?) — enter it again.")
    except HostSourceError as exc:
        errors.append(str(exc))

    if errors:
        _problems.problem((target_id, "host metrics"), "host metrics for target %s: %s", target_id, errors[0])
    else:
        _problems.resolved((target_id, "host metrics"), "host metrics work again for target %s", target_id)

    with store_conn() as conn, conn.cursor() as cur:
        if values:
            cur.executemany(METRIC_INSERT_WITH_LABELS, _metric_rows(target_id, values))
        cur.execute(
            """
            UPDATE host_metric_sources SET last_test_ok = %s, last_test_at = now(), last_test_message = %s
            WHERE target_id = %s
            """,
            (not errors, errors[0] if errors else None, target_id),
        )
        _record_collector_run(cur, target_id, "host_metrics", started_at, errors)
        conn.commit()


LOG_SOURCE_QUERY = "SELECT kind, format, path, cursor_file, cursor_offset FROM log_sources WHERE target_id = %s"


def _read_server_log(target_row):
    """New server log records since the cursor (app/log_reader.py), parsed
    and masked (app/server_logs.py) into log_events; the cursor only moves
    once the events are stored, so a failure re-reads rather than skips."""
    target_id = target_row[0]
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(LOG_SOURCE_QUERY, (target_id,))
        source = cur.fetchone()
    if source is None:
        return

    kind, fmt, path, cursor_file, cursor_offset = source
    started_at = datetime.now(timezone.utc)
    errors: list[str] = []
    chunk, events, inserted = None, [], 0
    try:
        with _target_session(target_row) as target_conn, target_conn.cursor() as cur:
            zone, _name = target_log_timezone(cur)
            if kind == "pg_read_file":
                chunk = read_via_sql(cur, fmt, cursor_file, cursor_offset)
        if kind == "directory":
            directory = resolve_log_directory(path or "", settings.server_log_root)
            chunk = read_directory(directory, fmt, cursor_file, cursor_offset)
        events = parse_log(chunk.data, fmt, zone).events
    except LogSourceError as exc:
        errors.append(str(exc))
    except Exception as exc:
        errors.append(_first_line(exc))

    if errors:
        _problems.problem((target_id, "server log"), "server log for target %s: %s", target_id, errors[0])
    else:
        _problems.resolved((target_id, "server log"), "server log reading works again for target %s", target_id)

    with store_conn() as conn, conn.cursor() as cur:
        if chunk is not None:
            inserted = insert_events(cur, target_id, events, kind)
            cur.execute(
                "UPDATE log_sources SET cursor_file = %s, cursor_offset = %s WHERE target_id = %s",
                (chunk.next_file, chunk.next_offset, target_id),
            )
        cur.execute(
            """
            UPDATE log_sources SET last_read_ok = %s, last_read_at = now(), last_read_message = %s
            WHERE target_id = %s
            """,
            (not errors, errors[0] if errors else (f"{inserted} new events" if inserted else None), target_id),
        )
        _record_collector_run(cur, target_id, "server_log", started_at, errors)
        conn.commit()


BACKUP_SOURCE_QUERY = (
    "SELECT tool, kind, url, instance, stanza, encrypted_token FROM backup_sources WHERE target_id = %s"
)


def _read_backup_status(target_row):
    """The newest status from the target's backup tool exporter, if it has
    one (app/backup_status.py), onto its backup_sources row."""
    target_id = target_row[0]
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(BACKUP_SOURCE_QUERY, (target_id,))
        source = cur.fetchone()
    if source is None:
        return

    tool, kind, url, instance, stanza, encrypted_token = source
    started_at = datetime.now(timezone.utc)
    status, error = None, None
    try:
        token = decrypt(encrypted_token) if encrypted_token else None
        status, error = read_backup_status(tool, kind, url, instance, stanza, token)
    except InvalidToken:
        error = "The stored token can no longer be decrypted (SECRET_KEY changed?) — enter it again."
    errors = [error] if error else []

    if errors:
        _problems.problem((target_id, "backup status"), "backup status for target %s: %s", target_id, error)
    else:
        _problems.resolved((target_id, "backup status"), "backup status works again for target %s", target_id)

    with store_conn() as conn, conn.cursor() as cur:
        if status is not None:
            cur.execute(
                "UPDATE backup_sources SET last_status = %s, last_status_at = %s WHERE target_id = %s",
                (Jsonb(status.to_json()), status.collected_at, target_id),
            )
        cur.execute(
            """
            UPDATE backup_sources SET last_test_ok = %s, last_test_at = now(), last_test_message = %s
            WHERE target_id = %s
            """,
            (not errors, error, target_id),
        )
        _record_collector_run(cur, target_id, "backup_status", started_at, errors)
        conn.commit()


def run_log_read_cycle():
    _for_each_target(_read_server_log)


def run_backup_status_cycle():
    # The exporter is asked, not the database: a target in connect backoff
    # still gets its backup status.
    _for_each_target(_read_backup_status, respect_backoff=False)


def run_io_stats_cycle():
    _for_each_target(_collect_io_stats)


def run_host_metrics_cycle():
    # The host is asked, not the database, so a target in connect backoff
    # still gets its host readings — that's when they matter most.
    _for_each_target(_collect_host_metrics, respect_backoff=False)


def run_collection_cycle():
    _for_each_target(_collect_point_metrics, on_skipped=_record_skipped_heartbeat)


def run_table_metrics_cycle():
    _for_each_target(_collect_table_metrics)


def run_query_history_cycle():
    _for_each_target(_collect_query_history)


def run_plan_regression_cycle():
    _for_each_target(_capture_query_plans)


def run_retention_cycle():
    """Applies RETENTION_RULES, each in its own short transaction so one
    failing delete doesn't undo or block the others."""
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT id FROM targets")
        target_ids = [row[0] for row in cur.fetchall()]

    for table, statement, days in RETENTION_RULES:
        param_sets = (
            [{"days": days, "target_id": target_id} for target_id in target_ids]
            if "%(target_id)s" in statement
            else [{"days": days}]
        )
        try:
            with store_conn() as conn, conn.cursor() as cur:
                for params in param_sets:
                    cur.execute(statement, params)
                conn.commit()
        except psycopg.Error as exc:
            _problems.problem(("retention", table), "retention for %s failed: %s", table, _first_line(exc))
        else:
            _problems.resolved(("retention", table), "retention for %s works again", table)


def _priority_score(finding: dict) -> float:
    """The validated finding already carries its priority (schemas.py's
    _Prioritised); recomputed only if it somehow doesn't."""
    priority = finding.get("priority")
    if priority and priority.get("score") is not None:
        return priority["score"]
    return score_finding(finding).score


def _reconcile_category_findings(cur, target_id, category: str, findings: list[dict], run_status: str) -> list[dict]:
    """Upserts already-validated finding dicts into deep_scan_findings for
    one (target_id, category) pair and resolves whatever's no longer
    reported, but ONLY when run_status == "ok" — a query failure must never
    silently read as "problem's gone," so that category's existing findings
    are left untouched until a future run actually confirms them clear.

    Returns whichever findings are newly open this run — never seen before,
    or reopened after having previously been resolved — the raw material
    for Actionable Alerting (app/alerting.py::maybe_send_alert), which only
    wants to hear about a problem once when it first appears, not every
    cycle it stays open. Shared by _run_deep_scan_category (one category per
    call, nightly-cadence Advisor checks) and _collect_live_findings
    (several categories per call, since compute_health's checks span many
    at once, on a much faster cadence)."""
    newly_open = []
    for finding in findings:
        cur.execute(
            "SELECT status FROM deep_scan_findings WHERE target_id = %s AND finding_id = %s",
            (target_id, finding["id"]),
        )
        prior = cur.fetchone()
        if prior is None or prior[0] == "resolved":
            newly_open.append(finding)

        cur.execute(
            """
            INSERT INTO deep_scan_findings (target_id, finding_id, category, finding, priority_score)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (target_id, finding_id) DO UPDATE
                SET finding = EXCLUDED.finding, status = 'open', priority_score = EXCLUDED.priority_score,
                    last_seen_at = now(), resolved_at = NULL
            """,
            (target_id, finding["id"], category, Jsonb(finding), _priority_score(finding)),
        )

    if run_status == "ok":
        seen_ids = [finding["id"] for finding in findings]
        if seen_ids:
            cur.execute(
                """
                UPDATE deep_scan_findings
                SET status = 'resolved', resolved_at = now()
                WHERE target_id = %s AND category = %s AND status = 'open'
                  AND NOT (finding_id = ANY(%s))
                """,
                (target_id, category, seen_ids),
            )
        else:
            cur.execute(
                """
                UPDATE deep_scan_findings
                SET status = 'resolved', resolved_at = now()
                WHERE target_id = %s AND category = %s AND status = 'open'
                """,
                (target_id, category),
            )

    return newly_open


def _record_deep_scan_result(target_row, category: str, started_at, status: str, error, findings: list[dict]) -> None:
    target_id = target_row[0]
    with store_conn() as conn, conn.cursor() as cur:
        newly_open = _reconcile_category_findings(cur, target_id, category, findings, status)
        cur.execute(
            """
            INSERT INTO deep_scan_runs (target_id, category, started_at, status, error)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (target_id, category, started_at, status, error),
        )
        conn.commit()

    maybe_send_alert(target_id, _target_label(target_row), newly_open)


def _run_deep_scan_category(target_row, category: str, compute_fn, target_conn: psycopg.Connection) -> None:
    """Runs one Advisor category's checks on an already-open target
    connection and reconciles the result into deep_scan_findings (see
    _reconcile_category_findings)."""
    started_at = datetime.now(timezone.utc)
    status, error, findings = "ok", None, []

    try:
        with target_conn.cursor() as cur:
            findings = compute_fn(cur)
    except Exception as exc:
        status, error = "error", str(exc)
        _job_failed(f"deep scan ({category})", target_row[0], exc)
    else:
        _job_ok(f"deep scan ({category})", target_row[0])

    validated = [IndexFinding(**finding).model_dump(mode="json") for finding in findings]
    _record_deep_scan_result(target_row, category, started_at, status, error, validated)


def _table_health_compute_fn(target_id):
    """Binds target_id into a plain compute_fn(cur) closure so
    _run_deep_scan_category's generic single-argument call still works
    unchanged for this one category — see DEEP_SCAN_CHECKS' comment above."""
    return lambda cur: compute_all_table_health_findings(cur, target_id)


def _config_advisor_compute_fn(target_id):
    """Like _table_health_compute_fn: the Configuration Advisor's session
    timeout suggestions (Sprint 12) read this target's lock history from
    the store, so the deep scan passes target_id too."""
    return lambda cur: compute_config_advisor_findings(cur, None, target_id)


def _index_advisor_compute_fn(target_id):
    """The unused-index check reads DbButler's own index usage history
    (Sprint 13, index_usage_snapshots) from the store, so it needs
    target_id too."""
    return lambda cur: compute_index_advisor_findings(cur, None, target_id)


def _deep_scan_checks(target_id) -> list:
    store_aware = {
        "configuration advisor": _config_advisor_compute_fn,
        "index advisor": _index_advisor_compute_fn,
        # The backup tool's findings (Sprint 15) come from the store; the
        # live cycle adds them too, so both must, or they'd flap nightly.
        "backup advisor": lambda target_id: lambda cur: compute_backup_advisor_findings(cur, target_id),
    }
    checks = [
        (category, store_aware[category](target_id) if category in store_aware else compute_fn)
        for category, compute_fn in DEEP_SCAN_CHECKS
    ]
    return [*checks, ("table health", _table_health_compute_fn(target_id))]


def _run_deep_scan_checks(target_row, checks) -> None:
    """Every category in `checks` for one target on one autocommit
    connection (a failing category doesn't abort the next one). If the
    target can't be reached, each category is recorded as failed, so its
    open findings stay open rather than reading as resolved."""
    started_at = datetime.now(timezone.utc)
    try:
        target_conn = _connect_target(target_row)
    except Exception as exc:
        _problems.problem(
            (target_row[0], "connect"), "target %s unreachable for the deep scan: %s", target_row[0], _first_line(exc)
        )
        for category, _compute_fn in checks:
            _record_deep_scan_result(target_row, category, started_at, "error", str(exc), [])
        return
    with target_conn:
        for category, compute_fn in checks:
            _run_deep_scan_category(target_row, category, compute_fn, target_conn)


def _deep_scan_target(target_row) -> None:
    _run_deep_scan_checks(target_row, _deep_scan_checks(target_row[0]))


def run_deep_scan_cycle():
    # Nightly: tried for every target even if it's in connect backoff — a
    # brief outage at the wrong moment shouldn't cost a whole night's scan.
    _for_each_target(_deep_scan_target, respect_backoff=False)


def run_table_health_deep_scan_now(target_id) -> None:
    """Manual trigger for Table Health's "Run Deep Scan Now" button — runs
    only the table-health category, immediately, for one target, via the
    exact same per-category runner the nightly job uses, so results land in
    the same deep_scan_findings/deep_scan_runs history the cron job writes
    to (the router reads that history back afterward to build its response)."""
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT id, host, port, dbname, username, encrypted_password, sslmode FROM targets WHERE id = %s",
            (target_id,),
        )
        target_row = cur.fetchone()
    if target_row is None:
        raise ValueError("Target not found")
    _run_deep_scan_checks(target_row, [("table health", _table_health_compute_fn(target_id))])


def _recheck_target_findings(target_row) -> None:
    _collect_live_findings(target_row)
    _run_deep_scan_checks(target_row, [("table health", _table_health_compute_fn(target_row[0]))])


def recheck_findings_now() -> None:
    """Re-judges every active target's live and Table Health findings right
    away — run after the severity thresholds change (routers/thresholds.py),
    so a finding the new thresholds no longer support is resolved now
    rather than at the next nightly deep scan."""
    _for_each_target(_recheck_target_findings)


def _collect_live_findings(target_row):
    """Runs compute_health (the same live checks the Dashboard and Diagnose
    Now screens show) and reconciles the result into deep_scan_findings —
    the persisted findings history Actionable Alerting needs to tell "a
    problem just started" from "still the same problem as last cycle" —
    on a much faster cadence than the nightly deep scan (default 60s vs.
    once a night). Loops DASHBOARD_FINDING_CATEGORIES explicitly rather
    than only categories present in this cycle's findings, so a category
    that's gone healthy again still gets its stale open finding resolved;
    see _reconcile_category_findings."""
    target_id = target_row[0]
    started_at = datetime.now(timezone.utc)
    status, error, findings = "ok", None, []

    try:
        with _target_session(target_row) as target_conn, target_conn.cursor() as cur:
            findings = [f.model_dump(mode="json") for f in compute_health(cur, target_id).findings]
    except Exception as exc:
        status, error = "error", str(exc)
        _job_failed("live findings", target_id, exc)
    else:
        _job_ok("live findings", target_id)

    by_category: dict[str, list[dict]] = {}
    for finding in findings:
        by_category.setdefault(finding["category"], []).append(finding)

    newly_open = []
    with store_conn() as conn, conn.cursor() as cur:
        for category in DASHBOARD_FINDING_CATEGORIES:
            newly_open += _reconcile_category_findings(cur, target_id, category, by_category.get(category, []), status)

        cur.execute(
            """
            INSERT INTO deep_scan_runs (target_id, category, started_at, status, error)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (target_id, "dashboard", started_at, status, error),
        )
        conn.commit()

    maybe_send_alert(target_id, _target_label(target_row), newly_open)


def run_live_findings_cycle():
    _for_each_target(_collect_live_findings)


# --- Incident Time Machine: lock snapshots and target events ----------------

# The cheap check first: pg_stat_activity only, no lock-manager locks.
# pg_locks and pg_blocking_pids() take the lock manager's partition locks,
# so they only run while some session is waiting on a lock at all.
LOCK_WAITERS_QUERY = """
    SELECT count(*) FILTER (WHERE wait_event_type = 'Lock'), current_setting('server_version_num')::int
    FROM pg_stat_activity
    WHERE datname = current_database() AND pid <> pg_backend_pid()
"""

# What each waiting backend waits for, and for how long (pg_locks.waitstart,
# PostgreSQL 14+). Sub-second waits are an OLTP server's normal row-lock
# churn — only a wait of LOCK_SNAPSHOT_MIN_WAIT_SECONDS or more is recorded,
# or a busy database would show one endless "incident".
_WAITING_ON = """
    CASE
        WHEN l.locktype = 'relation' THEN COALESCE(n.nspname || '.' || c.relname, 'a relation')
        WHEN l.locktype = 'tuple' THEN COALESCE(n.nspname || '.' || c.relname, 'a table') || ' row'
        WHEN l.locktype = 'transactionid' THEN 'transaction ' || l.transactionid::text
        ELSE l.locktype
    END
"""
LOCK_WAITS_QUERY = f"""
    SELECT DISTINCT ON (l.pid) l.pid, l.mode, {_WAITING_ON},
           EXTRACT(EPOCH FROM now() - l.waitstart)::bigint
    FROM pg_locks l
    LEFT JOIN pg_class c ON c.oid = l.relation
    LEFT JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE NOT l.granted
    ORDER BY l.pid
"""
LOCK_WAITS_QUERY_PRE14 = f"""
    SELECT DISTINCT ON (l.pid) l.pid, l.mode, {_WAITING_ON}, NULL::bigint
    FROM pg_locks l
    LEFT JOIN pg_class c ON c.oid = l.relation
    LEFT JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE NOT l.granted
    ORDER BY l.pid
"""
LOCK_SNAPSHOT_MIN_WAIT_SECONDS = 1

# The waiting sessions, and whoever blocks them (columns in the order of
# app/time_machine.py::LOCK_TREE_COLUMNS). A blocker in another database or
# a prepared transaction (pid 0) has no pg_stat_activity row here; it shows
# up only in blocked_by.
LOCK_TREE_QUERY = """
    WITH waiting AS (
        SELECT pid, pg_blocking_pids(pid) AS blocked_by
        FROM pg_stat_activity
        WHERE datname = current_database() AND wait_event_type = 'Lock' AND pid <> pg_backend_pid()
    ),
    involved AS (
        SELECT pid FROM waiting
        UNION
        SELECT unnest(blocked_by) FROM waiting
    )
    SELECT a.pid, coalesce(w.blocked_by, '{}'::int[]), a.usename, a.application_name, a.backend_type,
           a.state, a.wait_event_type, a.wait_event, a.query,
           EXTRACT(EPOCH FROM now() - a.query_start)::bigint,
           EXTRACT(EPOCH FROM now() - a.xact_start)::bigint,
           EXTRACT(EPOCH FROM now() - a.state_change)::bigint
    FROM involved i
    JOIN pg_stat_activity a ON a.pid = i.pid
    LEFT JOIN waiting w ON w.pid = a.pid
"""


def _capture_lock_snapshot(target_row):
    """While anyone is waiting on a lock, stores who blocks whom
    (lock_snapshots) — the history the live Activity view can't keep. No
    collector_runs row per cycle: at a 15s cadence that log would dwarf
    everything else; failures are logged instead."""
    target_id = target_row[0]
    with _target_session(target_row) as target_conn, target_conn.cursor() as cur:
        cur.execute(LOCK_WAITERS_QUERY)
        waiting, version_num = cur.fetchone()
        if waiting == 0:
            return
        cur.execute(LOCK_WAITS_QUERY if version_num >= 140000 else LOCK_WAITS_QUERY_PRE14)
        waits = {pid: (f"{mode} on {resource}", seconds) for pid, mode, resource, seconds in cur.fetchall()}
        if version_num >= 140000 and not any(
            seconds is not None and seconds >= LOCK_SNAPSHOT_MIN_WAIT_SECONDS for _desc, seconds in waits.values()
        ):
            return
        cur.execute(LOCK_TREE_QUERY)
        rows = cur.fetchall()

    snapshot = build_lock_snapshot(rows, waits)
    if snapshot is None:
        return
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO lock_snapshots (target_id, blocked_count, max_wait_seconds, sessions)
            VALUES (%s, %s, %s, %s)
            """,
            (target_id, snapshot["blocked_count"], snapshot["max_wait_seconds"], Jsonb(snapshot["sessions"])),
        )
        conn.commit()


def run_lock_snapshot_cycle():
    _for_each_target(_capture_lock_snapshot)


TARGET_EVENTS_QUERY = """
    SELECT pg_postmaster_start_time(),
           (SELECT stats_reset FROM pg_stat_database WHERE datname = current_database())
"""

# Settings set by configuration — not defaults, and not this monitoring
# session's own (client/session/override) values.
CONFIGURED_SETTINGS_QUERY = """
    SELECT name, setting, unit FROM pg_settings
    WHERE source NOT IN ('default', 'client', 'session', 'override')
"""


def _capture_target_events(target_row):
    """Restarts, statistics resets and configuration changes, as timeline
    markers (target_events). Restart and reset times come from the server
    itself, so re-reading them is a no-op (ON CONFLICT); a configuration
    change is noticed by diffing against the last read (settings_snapshots)."""
    target_id = target_row[0]
    started_at = datetime.now(timezone.utc)
    errors: list[str] = []
    with _target_session(target_row) as target_conn, target_conn.cursor() as cur:
        cur.execute(TARGET_EVENTS_QUERY)
        postmaster_start, stats_reset = cur.fetchone()
        settings_rows = _run_query(target_conn, cur, "configured settings", errors, CONFIGURED_SETTINGS_QUERY)

    # Older than the retention window: the retention job would delete it
    # again within the hour, and this would re-insert it every minute.
    oldest_kept = datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS)
    with store_conn() as conn, conn.cursor() as cur:
        for kind, at in (("restart", postmaster_start), ("stats_reset", stats_reset)):
            if at is not None and at > oldest_kept:
                cur.execute(
                    """
                    INSERT INTO target_events (target_id, kind, occurred_at) VALUES (%s, %s, %s)
                    ON CONFLICT (target_id, kind, occurred_at) DO NOTHING
                    """,
                    (target_id, kind, at),
                )
        if settings_rows is not None:
            # A value that can carry a credential is kept only as a keyed
            # fingerprint (app/setting_secrets.py, audit M2).
            current = {
                name: snapshot_value(name, setting_value(setting, unit)) for name, setting, unit in settings_rows
            }
            cur.execute("SELECT settings FROM settings_snapshots WHERE target_id = %s", (target_id,))
            row = cur.fetchone()
            changes = diff_settings(row[0] if row else None, current)
            if changes:
                cur.execute(
                    """
                    INSERT INTO target_events (target_id, kind, occurred_at, detail) VALUES (%s, 'config_change', now(), %s)
                    ON CONFLICT (target_id, kind, occurred_at) DO NOTHING
                    """,
                    (target_id, Jsonb({"changes": changes})),
                )
            cur.execute(
                """
                INSERT INTO settings_snapshots (target_id, settings, captured_at) VALUES (%s, %s, now())
                ON CONFLICT (target_id) DO UPDATE SET settings = EXCLUDED.settings, captured_at = now()
                """,
                (target_id, Jsonb(current)),
            )
        _record_collector_run(cur, target_id, "events", started_at, errors)
        conn.commit()


def run_events_cycle():
    _for_each_target(_capture_target_events)


def _weekly_report(target_row) -> None:
    """Store-only: builds and saves the week's report, then posts the
    summary to the webhook when Settings has that switched on."""
    target_id = target_row[0]
    summary, data = generate_report(target_id, "scheduled")
    send_report_summary(
        f"DbButler weekly report — {data['target']['name']}",
        report_summary_lines(data),
        report_link(target_id, summary["id"]),
        data["overall_severity"],
        {"report_id": str(summary["id"]), "target_id": str(target_id), "target": data["target"]["name"]},
    )


def run_weekly_report_cycle():
    # The store is all it reads, so a target that's unreachable right now
    # still gets its report (which will show the collection failures).
    _for_each_target(_weekly_report, respect_backoff=False)


_JOB_FUNCS = {
    "collection_cycle": run_collection_cycle,
    "table_metrics_cycle": run_table_metrics_cycle,
    "query_history_cycle": run_query_history_cycle,
    "plan_regression_cycle": run_plan_regression_cycle,
    "live_findings_cycle": run_live_findings_cycle,
    "lock_snapshot_cycle": run_lock_snapshot_cycle,
    "events_cycle": run_events_cycle,
    "io_stats_cycle": run_io_stats_cycle,
    "host_metrics_cycle": run_host_metrics_cycle,
    "log_read_cycle": run_log_read_cycle,
    "backup_status_cycle": run_backup_status_cycle,
    "retention_cycle": run_retention_cycle,
    "deep_scan": run_deep_scan_cycle,
    "weekly_report": run_weekly_report_cycle,
}

# Public so routers/scheduler_settings.py can validate a job_name without
# reaching into the private job->callable map above.
KNOWN_JOB_NAMES = frozenset(_JOB_FUNCS)


def _build_trigger(job_kind: str, interval_seconds: int | None, cron_expr: str | None):
    if job_kind == "interval":
        return IntervalTrigger(seconds=interval_seconds)
    return CronTrigger.from_crontab(cron_expr)


def reconcile() -> None:
    """Re-reads scheduler_jobs and applies any changed row to the live
    APScheduler instance via add_job(id=job_name, replace_existing=True) —
    the hotswap: routers/scheduler_settings.py calls this synchronously right
    after writing a new interval/cron, so the change takes effect without a
    backend restart. Also run once at startup and on a background self-heal
    interval (RECONCILE_SELF_HEAL_MINUTES) in case a direct call is ever
    missed.

    Only a job whose (job_kind, interval_seconds, cron_expr, enabled)
    signature actually changed — or that's missing from the live scheduler —
    gets re-added. An unconditional add_job(replace_existing=True) on every
    row, every self-heal tick, would be a real bug: for an *interval*
    trigger, replace_existing recomputes next_run_time as now + interval at
    the moment add_job runs, so an unchanged job (e.g. hourly retention)
    would have its next run pushed further into the future on every self-heal
    pass and would never actually fire once self-heal is running. Cron
    triggers aren't affected (they always resolve to the same wall-clock
    occurrence regardless of when add_job is called), but interval jobs are.
    """
    if _scheduler is None:
        return

    with store_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT job_name, job_kind, interval_seconds, cron_expr, enabled FROM scheduler_jobs")
        rows = cur.fetchall()

    live_job_ids = {job.id for job in _scheduler.get_jobs()}

    for job_name, job_kind, interval_seconds, cron_expr, enabled in rows:
        func = _JOB_FUNCS.get(job_name)
        if func is None:
            continue

        signature = (job_kind, interval_seconds, cron_expr, enabled)
        is_live = job_name in live_job_ids
        previous = _last_applied_signatures.get(job_name)
        if is_live and previous == signature:
            continue
        # A change made in Settings (not the first scheduling at startup).
        if previous is not None and previous != signature:
            logger.info("job %s is now %s", job_name, _describe_schedule(*signature))

        if not enabled:
            if is_live:
                _scheduler.remove_job(job_name)
            _last_applied_signatures[job_name] = signature
            continue

        trigger = _build_trigger(job_kind, interval_seconds, cron_expr)
        add_job_kwargs = {}
        if not is_live and (
            job_name in IMMEDIATE_ON_FIRST_SCHEDULE
            or (job_name in CATCH_UP_LAST_RUN_SQL and _missed_cron_run(job_name, trigger))
        ):
            add_job_kwargs["next_run_time"] = datetime.now(timezone.utc)
        _scheduler.add_job(func, trigger, id=job_name, replace_existing=True, **add_job_kwargs)
        _last_applied_signatures[job_name] = signature


def cron_run_missed(trigger, last_run: datetime | None, now: datetime) -> bool:
    """Whether a scheduled occurrence fell between the last run and now —
    i.e. the backend was down when it was due. Never run counts as missed."""
    if last_run is None:
        return True
    next_due = trigger.get_next_fire_time(None, last_run)
    return next_due is not None and next_due <= now


def _missed_cron_run(job_name: str, trigger) -> bool:
    try:
        with store_conn() as conn, conn.cursor() as cur:
            cur.execute(CATCH_UP_LAST_RUN_SQL[job_name])
            row = cur.fetchone()
    except psycopg.Error:
        logger.exception("couldn't read the last %s run; not catching up", job_name)
        return False
    missed = cron_run_missed(trigger, row[0] if row else None, datetime.now(timezone.utc))
    if missed:
        logger.info("%s missed its last scheduled run while the backend was down; running it now", job_name)
    return missed


def _describe_schedule(job_kind: str, interval_seconds, cron_expr, enabled: bool) -> str:
    if not enabled:
        return "disabled"
    return f"every {interval_seconds}s" if job_kind == "interval" else f"on cron '{cron_expr}'"


def start_scheduler() -> BackgroundScheduler:
    global _scheduler
    # A run that's still going when the next one is due is skipped
    # (max_instances=1), and several missed runs collapse into one
    # (coalesce) instead of firing back to back.
    _scheduler = BackgroundScheduler(job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 60})
    _scheduler.start()

    reconcile()
    _scheduler.add_job(
        reconcile,
        "interval",
        minutes=RECONCILE_SELF_HEAL_MINUTES,
        id="reconcile_self_heal",
    )
    enabled = [name for name, signature in _last_applied_signatures.items() if signature[3]]
    disabled = sorted(set(_last_applied_signatures) - set(enabled))
    logger.info(
        "scheduler started: %d jobs enabled%s",
        len(enabled),
        f", disabled: {', '.join(disabled)}" if disabled else "",
    )

    return _scheduler
