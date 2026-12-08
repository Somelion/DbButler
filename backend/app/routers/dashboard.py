import uuid
from datetime import datetime, timezone

import psycopg
from fastapi import APIRouter, HTTPException

from app.anomalies import compute_anomaly_findings
from app.autovacuum_pressure import (
    BUSY_METRIC,
    DELAYED_METRIC,
    AutovacuumSettings,
    effective_cost_delay,
    effective_cost_limit,
    find_autovacuum_pressure,
)
from app.autovacuum_pressure import WINDOW_MINUTES as AUTOVACUUM_WINDOW_MINUTES
from app.autovacuum_pressure import Sample as AutovacuumSample
from app.backup_advisor import build_backup_status
from app.bloat_estimate import BLOAT_MIN_WASTED_BYTES, find_table_bloat, get_table_bloat, table_bloat_severity
from app.cache_hit import LIFETIME_CACHE_HIT_QUERY
from app.db.store import store_conn
from app.host_io_findings import compute_disk_status, compute_io_findings
from app.pg_stat_statements import installed_but_too_old, installed_without_access, unavailable_message
from app.pg_stat_statements import is_enabled as pg_stat_statements_enabled
from app.pgbouncer_conn import connect_to_pgbouncer, get_pgbouncer_credentials
from app.pgbouncer_status import build_pooler_status
from app.replication_advisor import build_replication_status
from app.routers.advisor_archive import get_archived_finding_ids, get_snoozed_finding_ids
from app.routers.backup_advisor import (
    ARCHIVER_STATUS_QUERY,
    MAX_WAL_SIZE_QUERY,
    fetch_backup_source_state,
    fetch_wal_dir_bytes,
)
from app.routers.replication_advisor import REPLICATION_STATUS_QUERY, fetch_replication_slots
from app.routers.table_health import fetch_table_health_rows, fetch_table_size_cache
from app.schema_filter import get_allowed_schemas
from app.schemas import CategoryStatus, DashboardResponse, ExtensionStatusResponse, Finding
from app.severity import (
    SEVERITY_RANK,
    autovacuum_staleness_severity,
    cache_hit_severity,
    checkpoint_severity,
    connection_pool_severity,
    dead_rows_counts,
    dead_rows_min_table_bytes,
    dead_rows_min_tuples,
    dead_rows_severity,
    idle_in_tx_severity,
    long_running_query_severity,
    worse,
)
from app.target_conn import APPLICATION_NAME, connect_to_target
from app.time_machine import main_root_blocker, mask_query
from app.units import format_bytes, format_seconds
from app.workload_class import classify_table, tolerates_dead_rows
from app.wraparound import build_wraparound_status, fetch_wraparound_inputs
from app.xmin_horizon import XMIN_HOLDERS_QUERY, build_xmin_horizon_status, vacuum_blocker_note, vacuum_blockers

router = APIRouter(prefix="/api/targets", tags=["dashboard"])

# A row per currently-running autovacuum worker — backend_type is stable
# across every PostgreSQL version this app supports (9.6+), unlike the
# columns pg_stat_progress_vacuum exposes.
AUTOVACUUM_RUNNING_QUERY = "SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'autovacuum worker'"

# Autovacuum vacuums a table once its dead rows pass
# threshold + scale_factor × reltuples. Server-wide values only: a per-table
# override (reloptions) is Table Health's detail view's job.
AUTOVACUUM_TRIGGER_QUERY = (
    "SELECT current_setting('autovacuum_vacuum_threshold')::float8, "
    "current_setting('autovacuum_vacuum_scale_factor')::float8"
)


def find_stalest_waiting_table(table_rows, now: datetime, threshold: float, scale_factor: float):
    """Among tables whose dead rows are past autovacuum's trigger, the one
    vacuumed longest ago (never = stalest). Returns (worst, waiting_count,
    tables_with_data); worst is (schema, table, days_since_or_None, dead,
    trigger) or None when no table is waiting. Rows are
    TABLE_HEALTH_QUERY's shape: [2] live, [3] dead, [4] last_vacuum,
    [5] last_autovacuum."""
    worst = None
    worst_rank = None
    waiting = 0
    with_data = 0
    for row in table_rows:
        live = row[2] or 0
        dead = row[3] or 0
        if live <= 0 and dead <= 0:
            continue
        with_data += 1
        trigger = int(threshold + scale_factor * live)
        if dead <= trigger:
            continue
        waiting += 1
        # Whichever vacuum ran most recently, manual (row[4]) or auto
        # (row[5]) — preferring autovacuum would keep reporting a months-old
        # date right after a manual VACUUM (PROBLEMS.md #7).
        vacuum_times = [ts for ts in (row[4], row[5]) if ts is not None]
        last_vacuum_ts = max(vacuum_times) if vacuum_times else None
        days_since = (now - last_vacuum_ts).total_seconds() / 86400 if last_vacuum_ts else None
        rank = float("inf") if days_since is None else days_since
        if worst_rank is None or rank > worst_rank:
            worst, worst_rank = (row[0], row[1], days_since, dead, trigger), rank
    return worst, waiting, with_data


ROOT_QUERY_PREVIEW_CHARS = 200


def blocked_sessions_finding(activity_rows, severity: str) -> dict:
    """The live "a query is being blocked" finding. Since Sprint 12 it names
    the root blocker (blocking others, blocked by no one; the one with the
    longest chain behind it): its pid, application, user, state, how long
    it's been in that state and its query (literals masked, since findings
    are stored). Rows are ACTIVITY_SUMMARY_QUERY's: pid, state,
    state_duration_seconds, blocked_by_pids, application_name, usename,
    query."""
    sessions = [
        {
            "pid": row[0],
            "state": row[1],
            "state_seconds": row[2],
            "blocked_by": sorted(set(row[3] or [])),
            "application_name": row[4],
            "usename": row[5] if len(row) > 5 else None,
            "query": row[6] if len(row) > 6 else None,
        }
        for row in activity_rows
    ]
    blocked = [s for s in sessions if s["blocked_by"]]
    pids = [s["pid"] for s in blocked]
    main_root = main_root_blocker(sessions)
    summary = f"{len(blocked)} session(s) are waiting on a lock held by another session."
    detail = f"blocked pids={pids}"
    action = "Open Activity to see which session is blocking and consider cancelling or terminating it."
    if main_root:
        root_pid = main_root["pid"]
        root = next((s for s in sessions if s["pid"] == root_pid), None)
        behind = main_root["blocked"]
        detail += f" root_blocker={root_pid}"
        if root is None:
            who = (
                "a prepared transaction"
                if root_pid == 0
                else f"session {root_pid}, which isn't connected to this database"
            )
            summary += f" At the head of the chain is {who}, with {behind} session(s) waiting behind it."
        else:
            parts = [
                f"application {root['application_name']}" if root["application_name"] else None,
                f"user {root['usename']}" if root["usename"] else None,
                f"{root['state']} for {format_seconds(root['state_seconds'])}"
                if root["state"] and root["state_seconds"] is not None
                else root["state"],
            ]
            query = " ".join((mask_query(root["query"]) or "").split())
            if len(query) > ROOT_QUERY_PREVIEW_CHARS:
                query = query[: ROOT_QUERY_PREVIEW_CHARS - 1] + "…"
            summary += (
                f" At the head of the chain is session {root_pid} ({', '.join(p for p in parts if p)}), with "
                f"{behind} session(s) waiting behind it."
            )
            if query:
                summary += f" Its {'last' if root['state'] != 'active' else 'current'} query: {query}"
            if root["state"] in ("idle in transaction", "idle in transaction (aborted)"):
                action = (
                    f"Session {root_pid} isn't running anything: it holds its locks in an open transaction. "
                    f"Ask its owner, or end it with SELECT pg_terminate_backend({root_pid}); "
                    "idle_in_transaction_session_timeout stops this recurring."
                )
            else:
                action = (
                    f"Check whether session {root_pid}'s work is expected to take this long. Cancel its query with "
                    f"SELECT pg_cancel_backend({root_pid}); or end the session with "
                    f"SELECT pg_terminate_backend({root_pid}); (Activity has both buttons)."
                )
    return {
        "id": "locks-blocked",
        "category": "locks",
        "severity": severity,
        "title": "A query is being blocked",
        "summary": summary,
        "detail": detail,
        "suggested_action": action,
    }


def dead_rows_finding(
    schema_name, table_name, live, dead, pct, severity, xmin_holder_rows, last_vacuum, last_autovacuum, now=None
) -> dict:
    """The Dashboard's dead-rows finding. Since Sprint 12 it names what
    holds back the vacuum horizon (app/xmin_horizon.py::vacuum_blockers) —
    the session, its application and how long it has been open — and says
    whether the table's last vacuum already ran into it."""
    now = now or datetime.now(timezone.utc)
    vacuum_times = [ts for ts in (last_vacuum, last_autovacuum) if ts is not None]
    seconds_since_vacuum = (now - max(vacuum_times)).total_seconds() if vacuum_times else None
    note = vacuum_blocker_note(vacuum_blockers(xmin_holder_rows, seconds_since_vacuum))
    summary = (
        f"{dead:,} rows ({pct:.0f}% of the table) were deleted or updated and haven't been cleaned "
        "up by VACUUM yet. Until then they take space and slow scans of this table."
    )
    detail = f"dead_tup={dead} live_tup={live} dead_pct={pct:.1f}"
    action = (
        "Run VACUUM on this table. If it keeps coming back, lower its autovacuum_vacuum_scale_factor "
        "(Table Health suggests values)."
    )
    if note:
        summary += note[0]
        action = note[1]
        detail += " " + note[2]
    return {
        "id": f"dead-rows-{schema_name}-{table_name}",
        "category": "dead rows",
        "severity": severity,
        "title": f"Table {schema_name}.{table_name} is accumulating dead rows",
        "summary": summary,
        "detail": detail,
        "suggested_action": action,
        "schema_name": schema_name,
        "table_name": table_name,
    }

ACTIVITY_SUMMARY_QUERY = """
    SELECT
        pid,
        state,
        EXTRACT(EPOCH FROM (now() - state_change))::bigint AS state_duration_seconds,
        pg_blocking_pids(pid) AS blocked_by_pids,
        application_name,
        usename,
        query
    FROM pg_stat_activity
    WHERE datname = current_database() AND pid <> pg_backend_pid()
"""

# Autovacuum's worker count and cost budget, for app/autovacuum_pressure.py.
# pg_settings.setting has no unit suffix (the delays are in ms), unlike
# current_setting(), which returns e.g. '2ms'.
AUTOVACUUM_BUDGET_QUERY = """
    SELECT
        max(CASE WHEN name = 'autovacuum_max_workers' THEN setting END)::int,
        max(CASE WHEN name = 'autovacuum_vacuum_cost_limit' THEN setting END)::int,
        max(CASE WHEN name = 'vacuum_cost_limit' THEN setting END)::int,
        max(CASE WHEN name = 'autovacuum_vacuum_cost_delay' THEN setting END)::float8,
        max(CASE WHEN name = 'vacuum_cost_delay' THEN setting END)::float8
    FROM pg_settings
    WHERE name IN ('autovacuum_max_workers', 'autovacuum_vacuum_cost_limit', 'vacuum_cost_limit',
                   'autovacuum_vacuum_cost_delay', 'vacuum_cost_delay')
"""

# The last half hour of the two autovacuum worker metrics (collectors).
AUTOVACUUM_SAMPLES_QUERY = """
    SELECT EXTRACT(EPOCH FROM now() - collected_at) / 60, metric_name, value
    FROM metric_points
    WHERE target_id = %s AND metric_name = ANY(%s)
      AND collected_at >= now() - (%s * interval '1 minute')
    ORDER BY collected_at
"""

# PostgreSQL 17 moved checkpoint stats out of pg_stat_bgwriter into their own
# pg_stat_checkpointer view, renaming the columns in the process
# (checkpoints_timed/checkpoints_req -> num_timed/num_requested). Branch on
# server_version_num rather than probing-and-catching, since a failed query
# aborts the rest of the transaction on the same cursor.
CHECKPOINT_QUERY_LEGACY = "SELECT checkpoints_timed, checkpoints_req FROM pg_stat_bgwriter"
CHECKPOINT_QUERY_PG17 = "SELECT num_timed, num_requested FROM pg_stat_checkpointer"


# The newest interval cache hit rate the scheduler stored (app/cache_hit.py).
# Generous enough to cover a quiet database, where an interval only closes
# once enough blocks have been read.
RECENT_CACHE_HIT_LOOKBACK_MINUTES = 15
RECENT_CACHE_HIT_QUERY = """
    SELECT value FROM metric_points
    WHERE target_id = %s AND metric_name = 'cache_hit_ratio'
      AND collected_at >= now() - (%s * interval '1 minute')
    ORDER BY collected_at DESC
    LIMIT 1
"""


def _fetch_cache_hit_pct(cur, target_id: uuid.UUID) -> tuple[float | None, bool]:
    """(cache hit %, whether it reflects recent activity). Prefers the
    scheduler's interval sample; falls back to the lifetime ratio from the
    target (since the last stats reset) when there isn't one yet."""
    try:
        with store_conn() as conn, conn.cursor() as store_cur:
            store_cur.execute(RECENT_CACHE_HIT_QUERY, (target_id, RECENT_CACHE_HIT_LOOKBACK_MINUTES))
            row = store_cur.fetchone()
    except psycopg.Error:
        row = None
    if row is not None:
        return row[0], True
    cur.execute(LIFETIME_CACHE_HIT_QUERY)
    row = cur.fetchone()
    return (float(row[0]) if row and row[0] is not None else None), False


def _fetch_autovacuum_budget(cur) -> AutovacuumSettings:
    cur.execute(AUTOVACUUM_BUDGET_QUERY)
    max_workers, av_cost_limit, cost_limit, av_cost_delay, cost_delay = cur.fetchone()
    return AutovacuumSettings(
        max_workers=max_workers or 0,
        cost_limit=effective_cost_limit(av_cost_limit, cost_limit),
        cost_delay_ms=effective_cost_delay(av_cost_delay, cost_delay),
    )


def _fetch_autovacuum_samples(target_id: uuid.UUID) -> list[AutovacuumSample]:
    """The collector's last half hour of busy/delayed worker counts, paired
    by collection time. A store hiccup just means no judgement this time."""
    try:
        with store_conn() as conn, conn.cursor() as store_cur:
            store_cur.execute(
                AUTOVACUUM_SAMPLES_QUERY, (target_id, [BUSY_METRIC, DELAYED_METRIC], AUTOVACUUM_WINDOW_MINUTES)
            )
            rows = store_cur.fetchall()
    except psycopg.Error:
        return []
    by_time: dict[float, dict[str, float]] = {}
    for minutes_ago, metric, value in rows:
        by_time.setdefault(round(float(minutes_ago), 2), {})[metric] = value
    return [
        AutovacuumSample(minutes_ago=minutes, busy=int(values[BUSY_METRIC]), delayed=int(values.get(DELAYED_METRIC, 0)))
        for minutes, values in by_time.items()
        if BUSY_METRIC in values
    ]


def _fetch_checkpoint_stats(cur):
    cur.execute("SHOW server_version_num")
    version_num = int(cur.fetchone()[0])
    cur.execute(CHECKPOINT_QUERY_PG17 if version_num >= 170000 else CHECKPOINT_QUERY_LEGACY)
    return cur.fetchone()


def _fetch_pooler_status(target_id: uuid.UUID, dbname: str) -> tuple[CategoryStatus | None, Finding | None]:
    """None, None when this target has no PgBouncer connection configured
    (the common case). A configured-but-currently-unreachable PgBouncer
    surfaces as its own tile/finding rather than either crashing the whole
    Dashboard or silently vanishing — this is a separate connection
    (app/pgbouncer_conn.py) from the target's own, so its own failures must
    never be mistaken for the target itself being unreachable (the
    get_dashboard endpoint's except psycopg.Error is scoped to the target
    connection only, above)."""
    if get_pgbouncer_credentials(target_id) is None:
        return None, None

    try:
        with connect_to_pgbouncer(target_id) as conn, conn.cursor() as cur:
            cur.execute("SHOW POOLS")
            columns = [desc[0] for desc in cur.description]
            pool_rows = [dict(zip(columns, row, strict=True)) for row in cur.fetchall()]
    except psycopg.Error as exc:
        return (
            CategoryStatus(key="pooler", label="Pooler", severity="unknown", value="—", detail="PgBouncer unreachable"),
            Finding(
                id="pooler-unreachable",
                category="pooler",
                severity="unknown",
                title="Could not reach PgBouncer's admin console",
                summary=(
                    "A PgBouncer connection is configured for this target but the last attempt to read "
                    "pool status failed."
                ),
                detail=str(exc),
                suggested_action=(
                    "Check the PgBouncer connection settings on the Connections screen (host/port/"
                    "credentials, and that this user is a member of PgBouncer's stats_users or "
                    "admin_users)."
                ),
            ),
        )

    return build_pooler_status(pool_rows, dbname)


@router.get("/{target_id}/dashboard", response_model=DashboardResponse)
def get_dashboard(target_id: uuid.UUID):
    try:
        with connect_to_target(target_id) as conn, conn.cursor() as cur:
            response = compute_health(cur, target_id)
    except psycopg.Error as exc:
        raise HTTPException(status_code=502, detail=f"Could not reach target: {exc}") from exc
    # Snoozed findings leave the list but still count toward their tile's
    # colour: the tile reports the database, the list is a to-do list. Done
    # here, not in compute_health, which the scheduler also runs and which
    # must keep reconciling a snoozed finding as open.
    snoozed = get_snoozed_finding_ids(target_id)
    if snoozed:
        response.findings = [f for f in response.findings if f.id not in snoozed]
    return response


@router.get("/{target_id}/extension-status", response_model=ExtensionStatusResponse)
def get_extension_status(target_id: uuid.UUID):
    """A cheap, standalone check the frontend polls on every screen (App.jsx)
    to show a global "pg_stat_statements isn't installed" banner — the same
    signal compute_health's own query-stats-disabled Finding already carries,
    just reachable without loading the full Dashboard response."""
    try:
        with connect_to_target(target_id) as conn, conn.cursor() as cur:
            enabled = pg_stat_statements_enabled(cur)
            message = None if enabled else unavailable_message(cur)
    except psycopg.Error as exc:
        raise HTTPException(status_code=502, detail=f"Could not reach target: {exc}") from exc

    return ExtensionStatusResponse(pg_stat_statements_enabled=enabled, message=message)


# The two findings below take one ACTIVITY_SUMMARY_QUERY row and read it by
# position (pid, state, duration, ...) rather than unpacking the whole row,
# so adding a column to the query can't break them.
def _idle_in_transaction_finding(row) -> Finding:
    pid, duration = row[0], row[2]
    return Finding(
        id=f"idle-tx-{pid}",
        category="connections",
        severity=idle_in_tx_severity(duration),
        title="A session has been idle inside a transaction",
        summary=(
            f"Session {pid} has held an open transaction for {duration}s. "
            "This can block cleanup (VACUUM) on tables it has touched."
        ),
        detail=f"pid={pid} state=idle in transaction state_duration_seconds={duration}",
        suggested_action="Open Activity and consider terminating this session if it's not expected to resume.",
    )


def _long_running_query_finding(row) -> Finding:
    pid, duration = row[0], row[2]
    return Finding(
        id=f"long-running-query-{pid}",
        category="connections",
        severity=long_running_query_severity(duration),
        title="A query has been running for a long time",
        summary=(
            f"Session {pid} has been actively running the same query for {duration}s — either "
            "an expected long batch job, or one stuck behind lock contention or a bad plan."
        ),
        detail=f"pid={pid} state=active state_duration_seconds={duration}",
        suggested_action="Open Activity to see the query text and check whether it's expected to still be running.",
    )


def compute_health(cur, target_id: uuid.UUID) -> DashboardResponse:
    """Runs the full set of live health checks against an already-open target
    cursor. Shared by the dashboard endpoint and the Diagnose Now runbook so
    the two never drift apart. target_id is needed for the optional Pooler
    category (reads a separate PgBouncer connection, app/pgbouncer_conn.py,
    rather than anything reachable via cur) and to look up this target's
    schema allowlist (app/schema_filter.py) for the Bloat/Wraparound tiles."""
    cur.execute(ACTIVITY_SUMMARY_QUERY)
    activity_rows = cur.fetchall()

    cur.execute("SHOW max_connections")
    max_connections = int(cur.fetchone()[0])

    allowed_schemas = get_allowed_schemas(target_id)
    table_rows = fetch_table_health_rows(cur, allowed_schemas)
    # Read once: the Vacuum Horizon tile and, since Sprint 12, the dead-rows
    # finding (which names what keeps the rows from being removed).
    cur.execute(XMIN_HOLDERS_QUERY)
    xmin_holder_rows = cur.fetchall()

    cache_pct, cache_is_recent = _fetch_cache_hit_pct(cur, target_id)

    checkpoint_row = _fetch_checkpoint_stats(cur)

    query_stats_enabled = pg_stat_statements_enabled(cur)

    categories: list[CategoryStatus] = []
    findings: list[Finding] = []

    if not query_stats_enabled:
        if installed_but_too_old(cur):
            findings.append(
                Finding(
                    id="query-stats-disabled",
                    category="query intelligence",
                    severity="unknown",
                    title="Detailed query stats aren't available on this PostgreSQL version",
                    summary="This server is older than PostgreSQL 13, which PostgreDba's query stats require.",
                    detail="pg_stat_statements is installed, but the server predates the 13+ column names this app relies on.",
                    suggested_action="Upgrade the target to PostgreSQL 13 or newer to use this feature.",
                )
            )
        elif not_usable_schema := installed_without_access(cur):
            findings.append(
                Finding(
                    id="query-stats-disabled",
                    category="query intelligence",
                    severity="unknown",
                    title="Detailed query stats can't be read",
                    summary="pg_stat_statements is installed, but DbButler's role may not use the schema it's in.",
                    detail=f"pg_stat_statements lives in schema {not_usable_schema}.",
                    suggested_action=unavailable_message(cur),
                )
            )
        else:
            findings.append(
                Finding(
                    id="query-stats-disabled",
                    category="query intelligence",
                    severity="unknown",
                    title="Detailed query stats are turned off",
                    summary="Turning on one setting lets PostgreDba show you your slowest queries.",
                    detail="pg_stat_statements is not created on this database.",
                    suggested_action=(
                        "Add pg_stat_statements to shared_preload_libraries, restart PostgreSQL, "
                        "then run: CREATE EXTENSION pg_stat_statements;"
                    ),
                )
            )

    # Connections / idle-in-transaction / pool exhaustion. DbButler's own
    # sessions (application_name, see app/target_conn.py) still count against
    # max_connections, but a long VACUUM or EXPLAIN ANALYZE the user started
    # from this app isn't the "long-running query" this check is warning about.
    user_rows = [row for row in activity_rows if row[4] != APPLICATION_NAME]
    idle_tx = [row for row in user_rows if row[1] == "idle in transaction"]
    worst_idle = max(idle_tx, key=lambda row: row[2] or 0, default=None)
    conn_severity = idle_in_tx_severity(worst_idle[2] if worst_idle else None)

    active = [row for row in user_rows if row[1] == "active"]
    worst_active = max(active, key=lambda row: row[2] or 0, default=None)
    conn_severity = worse(conn_severity, long_running_query_severity(worst_active[2] if worst_active else None))

    # +1 for this dashboard's own connection, which ACTIVITY_SUMMARY_QUERY
    # excludes (WHERE pid <> pg_backend_pid()) but which still counts against
    # max_connections.
    live_session_count = len(activity_rows) + 1
    pool_pct = 100.0 * live_session_count / max_connections if max_connections else 0.0
    pool_severity = connection_pool_severity(pool_pct)
    conn_severity = worse(conn_severity, pool_severity)

    categories.append(
        CategoryStatus(
            key="connections",
            label="Connections",
            severity=conn_severity,
            value=str(live_session_count),
            detail=f"active sessions (of {max_connections} max)",
        )
    )
    if worst_idle and idle_in_tx_severity(worst_idle[2]) != "healthy":
        findings.append(_idle_in_transaction_finding(worst_idle))
    if worst_active and long_running_query_severity(worst_active[2]) != "healthy":
        findings.append(_long_running_query_finding(worst_active))
    if pool_severity != "healthy":
        findings.append(
            Finding(
                id="connection-pool-high",
                category="connections",
                severity=pool_severity,
                title="Connections are approaching the max_connections limit",
                summary=(
                    f"{live_session_count} of {max_connections} connection slots are in use "
                    f"({pool_pct:.0f}%). Once the limit is reached, new connections are refused "
                    "outright."
                ),
                detail=f"active_sessions={live_session_count} max_connections={max_connections}",
                suggested_action=(
                    "Consider a connection pooler like PgBouncer in front of the database, "
                    "which lets far more clients share a much smaller number of real backend "
                    "connections."
                ),
            )
        )

    # Locks
    blocked = [row for row in activity_rows if row[3]]
    lock_severity = "critical" if blocked else "healthy"
    categories.append(
        CategoryStatus(
            key="locks", label="Locks", severity=lock_severity, value=str(len(blocked)), detail="blocked sessions"
        )
    )
    if blocked:
        findings.append(Finding(**blocked_sessions_finding(activity_rows, lock_severity)))

    # Dead rows — the worst table among those big enough to matter
    # (severity.py::dead_rows_severity): rows deleted or updated that VACUUM
    # hasn't cleaned up yet. Ranked by severity, then percentage, so a tiny
    # table at 99% no longer outranks a large one at 15%.
    size_cache = fetch_table_size_cache(target_id)
    worst_dead = None
    worst_dead_rank = (-1, -1.0)
    for row in table_rows:
        schema_name, table_name, live, dead = row[0], row[1], row[2] or 0, row[3] or 0
        total = live + dead
        pct = (100.0 * dead / total) if total > 0 else 0.0
        cached = size_cache.get((schema_name, table_name))
        table_bytes = cached[0] if cached else None
        # Only tables past both floors take part, so a small table never
        # shows up here, not even as a green "99%".
        if not dead_rows_counts(dead, table_bytes):
            continue
        # Nor a queue or lock table, which lives with dead rows; the Bloat
        # tile watches its size (Sprint 12). Row [13] is n_tup_upd, [17]
        # n_tup_ins and [18] n_tup_del (table_health._TABLE_HEALTH_COLUMNS).
        if tolerates_dead_rows(classify_table(live, row[17], row[13], row[18])):
            continue
        severity = dead_rows_severity(pct, dead, table_bytes)
        rank = (SEVERITY_RANK[severity], pct)
        if rank > worst_dead_rank:
            worst_dead_rank, worst_dead = rank, (schema_name, table_name, live, dead, pct, severity, row[4], row[5])
    if worst_dead:
        dead_severity = worst_dead[5]
        dead_value, dead_detail = f"{worst_dead[4]:.0f}%", f"{worst_dead[1]} table"
    elif table_rows:
        dead_severity, dead_value, dead_detail = (
            "healthy",
            "OK",
            f"no table of {dead_rows_min_table_bytes() / (1024 * 1024):g} MB+ with {dead_rows_min_tuples():,}+ "
            "dead rows (queue tables aside)",
        )
    else:
        dead_severity, dead_value, dead_detail = "unknown", "—", "no tables yet"
    categories.append(
        CategoryStatus(
            key="dead_rows", label="Dead rows", severity=dead_severity, value=dead_value, detail=dead_detail
        )
    )
    if worst_dead and dead_severity not in ("healthy", "unknown"):
        schema_name, table_name, live, dead, pct, _severity, last_vacuum, last_autovacuum = worst_dead
        finding = dead_rows_finding(
            schema_name, table_name, live, dead, pct, dead_severity, xmin_holder_rows, last_vacuum, last_autovacuum
        )
        findings.append(Finding(**finding))

    # Bloat — empty space inside table files (app/bloat_estimate.py): the
    # most severe table, then the one wasting the most bytes. Statistics-
    # based, cached for 5 minutes.
    bloat_map = get_table_bloat(cur, target_id, allowed_schemas)
    worst_bloat = max(
        bloat_map.items(),
        key=lambda item: (SEVERITY_RANK[table_bloat_severity(item[1])], item[1].bloat_bytes),
        default=None,
    )
    if worst_bloat is None:
        bloat_severity = "unknown"
        bloat_value = "—"
        bloat_detail = "needs table statistics (ANALYZE) readable by DbButler's role"
    else:
        (bloat_schema, bloat_table), bloat = worst_bloat
        bloat_severity = table_bloat_severity(bloat)
        if bloat.bloat_bytes < BLOAT_MIN_WASTED_BYTES:
            bloat_value, bloat_detail = "OK", "no table with significant empty space"
        else:
            bloat_value = format_bytes(bloat.bloat_bytes)
            bloat_detail = f"{bloat_table} table · {bloat.bloat_pct:.0f}% empty (estimate)"
        findings.extend(Finding(**f) for f in find_table_bloat(bloat_schema, bloat_table, bloat, "bloat"))
    categories.append(
        CategoryStatus(key="bloat", label="Bloat", severity=bloat_severity, value=bloat_value, detail=bloat_detail)
    )

    # Cache hit rate — over recent activity when the scheduler has a sample,
    # otherwise since the last stats reset (which barely moves, so it's
    # labelled as such).
    cache_severity = cache_hit_severity(cache_pct)
    cache_window = "recent activity" if cache_is_recent else "since stats reset"
    categories.append(
        CategoryStatus(
            key="cache",
            label="Cache Hit Rate",
            severity=cache_severity,
            value=f"{cache_pct:.1f}%" if cache_pct is not None else "—",
            detail=f"{cache_window} · target: above 95%",
        )
    )
    if cache_pct is not None and cache_severity != "healthy":
        findings.append(
            Finding(
                id="cache-low",
                category="cache",
                severity=cache_severity,
                title="Cache hit rate has dropped",
                summary=(
                    f"Only {cache_pct:.1f}% of reads ({cache_window}) are being served from memory "
                    "(target: above 95%). Queries may be hitting disk more than usual."
                ),
                detail=f"cache_hit_ratio={cache_pct:.2f} window={cache_window.replace(' ', '_')}",
                suggested_action="This can be temporary after a restart or bulk load — watch the Dashboard tile's trend.",
            )
        )

    # Checkpoints
    timed, requested = checkpoint_row if checkpoint_row else (0, 0)
    timed, requested = timed or 0, requested or 0
    checkpoint_sev = checkpoint_severity(timed, requested)
    total_checkpoints = timed + requested
    ratio_display = f"{100.0 * timed / total_checkpoints:.0f}%" if total_checkpoints else "—"
    categories.append(
        CategoryStatus(
            key="checkpoints",
            label="Checkpoints",
            severity=checkpoint_sev,
            value=ratio_display,
            detail="scheduled vs forced",
        )
    )
    if checkpoint_sev not in ("healthy", "unknown"):
        findings.append(
            Finding(
                id="checkpoints-forced",
                category="checkpoints",
                severity=checkpoint_sev,
                title="Checkpoints are mostly being forced, not scheduled",
                summary=(
                    f"{ratio_display} of checkpoints happened on schedule; the rest were forced by write "
                    "pressure, which can hurt write performance."
                ),
                detail=f"checkpoints_timed={timed} checkpoints_req={requested}",
                suggested_action="Consider raising max_wal_size — full config tuning support is coming soon.",
            )
        )

    # Wraparound — oldest table XID age (heap or TOAST), plus the database's
    # own datfrozenxid and multixact ages (app/wraparound.py)
    worst_wrap = None
    for row in table_rows:
        xid_age = row[8]
        if xid_age is not None and (worst_wrap is None or xid_age > worst_wrap[2]):
            worst_wrap = (row[0], row[1], xid_age)
    db_xid_age, db_mxid_age, worst_mxid = fetch_wraparound_inputs(cur, allowed_schemas)
    wrap_category, wrap_findings = build_wraparound_status(worst_wrap, db_xid_age, worst_mxid, db_mxid_age)
    categories.append(wrap_category)
    findings.extend(Finding(**f) for f in wrap_findings)

    # Autovacuum — a live worker count plus the stalest table that actually
    # *needs* a vacuum: dead rows past autovacuum's own trigger
    # (threshold + scale_factor × live rows, server-wide settings). A static
    # table nobody writes to doesn't need vacuuming however long ago it was
    # last done (freezing is the Wraparound tile's job), and a table that's
    # waiting is exactly where autovacuum is falling behind (Sprint 10).
    # Reuses table_rows (already fetched above) rather than a second scan.
    cur.execute(AUTOVACUUM_RUNNING_QUERY)
    autovacuum_workers_running = cur.fetchone()[0]
    cur.execute(AUTOVACUUM_TRIGGER_QUERY)
    vacuum_threshold, vacuum_scale_factor = cur.fetchone()

    now = datetime.now(timezone.utc)
    worst_stale, waiting_count, tables_with_data = find_stalest_waiting_table(
        table_rows, now, vacuum_threshold, vacuum_scale_factor
    )

    if tables_with_data == 0:
        autovacuum_severity, autovacuum_value, autovacuum_detail = "unknown", "—", "no tables with data yet"
    elif worst_stale is None:
        autovacuum_severity, autovacuum_value, autovacuum_detail = (
            "healthy",
            "OK",
            "no table is past autovacuum's dead-row trigger",
        )
    else:
        stale_schema, stale_table, days_since, stale_dead, stale_trigger = worst_stale
        autovacuum_severity = autovacuum_staleness_severity(days_since)
        autovacuum_value = "never" if days_since is None else f"{days_since:.0f}d"
        waiting = f"{waiting_count} table{'s' if waiting_count != 1 else ''} waiting"
        autovacuum_detail = (
            f"{waiting} · stalest: {stale_table}, never vacuumed"
            if days_since is None
            else f"{waiting} · stalest: {stale_table}, last vacuumed {days_since:.0f}d ago"
        )
    if autovacuum_workers_running:
        autovacuum_detail += f" · {autovacuum_workers_running} running now"

    # Saturated or throttled workers over the last half hour (Sprint 12).
    pressure_findings = find_autovacuum_pressure(_fetch_autovacuum_samples(target_id), _fetch_autovacuum_budget(cur))
    if pressure_findings:
        autovacuum_severity = worse(autovacuum_severity, "attention")
        autovacuum_detail += " · " + (
            "all workers busy" if any(f["id"] == "autovacuum-saturated" for f in pressure_findings) else "throttled"
        )
    findings.extend(Finding(**f) for f in pressure_findings)

    categories.append(
        CategoryStatus(
            key="autovacuum", label="Autovacuum", severity=autovacuum_severity, value=autovacuum_value, detail=autovacuum_detail
        )
    )
    if worst_stale is not None and autovacuum_severity != "healthy":
        stale_schema, stale_table, days_since, stale_dead, stale_trigger = worst_stale
        findings.append(
            Finding(
                id=f"autovacuum-stale-{stale_schema}-{stale_table}",
                category="autovacuum",
                severity=autovacuum_severity,
                title=(
                    f"Table {stale_schema}.{stale_table} needs a vacuum and has never had one"
                    if days_since is None
                    else f"Table {stale_schema}.{stale_table} needs a vacuum; the last one was {days_since:.0f} days ago"
                ),
                summary=(
                    f"{stale_table} has {stale_dead:,} dead rows, past autovacuum's trigger of about "
                    f"{stale_trigger:,}, "
                    + (
                        "and no vacuum — manual or automatic — has ever run on it."
                        if days_since is None
                        else f"but it was last vacuumed {days_since:.0f} days ago (autovacuum or manual)."
                    )
                    + " Autovacuum isn't keeping up with this table: dead rows keep taking space and slow "
                    "scans until a vacuum runs."
                ),
                detail=(
                    f"schema={stale_schema} table={stale_table} dead_rows={stale_dead} "
                    f"autovacuum_trigger={stale_trigger} "
                    f"days_since_last_vacuum={'never' if days_since is None else f'{days_since:.1f}'} "
                    f"autovacuum_workers_running={autovacuum_workers_running}"
                ),
                suggested_action="Open Table Health and run Vacuum on this table, and confirm autovacuum is enabled for it.",
                schema_name=stale_schema,
                table_name=stale_table,
            )
        )

    # Vacuum horizon — sessions, prepared transactions and replication slots
    # holding back the xmin horizon, i.e. why dead rows may not be going away
    # even though autovacuum runs (app/xmin_horizon.py)
    horizon_category, horizon_findings = build_xmin_horizon_status(xmin_holder_rows)
    categories.append(horizon_category)
    findings.extend(Finding(**f) for f in horizon_findings)

    # Replication and Backup & WAL Health — same finding-producing functions
    # the Advisor tabs use (app/replication_advisor.py, app/backup_advisor.py),
    # rolled into one tile each here. Filtered through advisor_archive so a
    # finding archived from the Advisor tab doesn't reappear on the Dashboard.
    archived_ids = get_archived_finding_ids(target_id)

    cur.execute(REPLICATION_STATUS_QUERY)
    replication_rows = cur.fetchall()
    replication_slot_rows = fetch_replication_slots(cur)
    replication_category, replication_findings = build_replication_status(replication_rows, replication_slot_rows)
    categories.append(replication_category)
    findings.extend(Finding(**f) for f in replication_findings if f["id"] not in archived_ids)

    cur.execute("SHOW archive_mode")
    archive_mode = cur.fetchone()[0]
    cur.execute(ARCHIVER_STATUS_QUERY)
    failed_count, last_archived_time, last_failed_time, last_failed_wal = cur.fetchone()
    wal_dir_bytes = fetch_wal_dir_bytes(cur)
    cur.execute(MAX_WAL_SIZE_QUERY)
    max_wal_size_bytes = cur.fetchone()[0]
    # Sprint 15: with a backup tool source, the tile also shows the last good
    # backup's age (from the store; the exporter is read by its own job).
    backup_category, backup_findings = build_backup_status(
        archive_mode,
        failed_count,
        last_archived_time,
        last_failed_time,
        last_failed_wal,
        wal_dir_bytes,
        max_wal_size_bytes,
        backup_source=fetch_backup_source_state(target_id),
    )
    categories.append(backup_category)
    findings.extend(Finding(**f) for f in backup_findings if f["id"] not in archived_ids)

    # Sprint 13: far above the normal range for this hour of the week
    # (app/anomalies.py). Findings only — the tiles keep their fixed limits.
    findings.extend(Finding(**f) for f in compute_anomaly_findings(target_id) if f["id"] not in archived_ids)

    # Sprint 14, from the host and I/O history in the store
    # (app/host_io_findings.py). The Disk tile only exists for a target with
    # a host metrics source, like the Pooler tile below.
    disk_category, disk_findings = compute_disk_status(target_id)
    if disk_category is not None:
        categories.append(disk_category)
    findings.extend(Finding(**f) for f in disk_findings if f["id"] not in archived_ids)
    findings.extend(Finding(**f) for f in compute_io_findings(target_id) if f["id"] not in archived_ids)

    # Pooler (PgBouncer) — optional, only present when configured for this target
    cur.execute("SELECT current_database()")
    current_dbname = cur.fetchone()[0]
    pooler_category, pooler_finding = _fetch_pooler_status(target_id, current_dbname)
    if pooler_category:
        categories.append(pooler_category)
    if pooler_finding:
        findings.append(pooler_finding)

    overall = "healthy"
    for category in categories:
        if category.severity != "unknown":
            overall = worse(overall, category.severity)

    return DashboardResponse(overall_severity=overall, categories=categories, findings=findings)
