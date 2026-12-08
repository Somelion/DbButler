import re
import uuid
from datetime import datetime, timezone

import psycopg
from fastapi import APIRouter, HTTPException

from app.bloat_estimate import (
    fetch_single_table_bloat,
    fetch_table_bloat,
    find_table_bloat,
    get_table_bloat,
    table_bloat_severity,
)
from app.db.store import store_conn
from app.live_tuples import LIVE_TUPLES_ESTIMATED_SQL, LIVE_TUPLES_SQL
from app.logging_setup import audit
from app.read_only import ensure_writable
from app.routers.advisor_archive import get_hidden_finding_ids
from app.safe_actions import (
    ActionPlanError,
    StepFailed,
    StepResult,
    action_preview,
    action_run_result,
    plan_statements,
    run_steps,
)
from app.schema_filter import get_allowed_schemas
from app.schemas import (
    ActionPreview,
    ActionRunResult,
    ApplyTableHealthFindingRequest,
    IndexFinding,
    TableAutovacuumDetail,
    TableColumnDetail,
    TableHealthDeepScanStatus,
    TableHealthDetailResponse,
    TableHealthResponse,
    TableHealthRow,
    TableStorageDetail,
)
from app.severity import dead_rows_counts, dead_rows_severity, table_cache_hit_severity, wraparound_severity
from app.sql_ident import split_sql_statements
from app.table_health_advisor import (
    ColumnDetail,
    find_append_only_candidate,
    find_autovacuum_scale_factor_candidate,
    find_autovacuum_tuning,
    find_dead_tuple_finding,
    find_dead_tuple_growth_forecast,
    find_low_hot_update_ratio_candidate,
    find_low_statistics_target_candidates,
    find_never_analyzed,
    find_never_vacuumed,
    find_toast_heavy,
    find_wide_columns,
)
from app.target_conn import MAINTENANCE_STATEMENT_TIMEOUT_MS, connect_to_target
from app.timescaledb_health import aggregate_hypertable_rows, fetch_chunk_map, is_timescaledb_installed
from app.workload_class import QUEUE_BLOAT_NOTE, classify_table, tolerates_dead_rows
from app.xmin_horizon import XMIN_HOLDERS_QUERY, vacuum_blocker_note, vacuum_blockers

router = APIRouter(prefix="/api/targets", tags=["table-health"])

# Every DDL table_health_advisor.py generates is one of these — Apply
# refuses anything else rather than trusting the finding text blindly.
ALLOWED_APPLY_STATEMENT = re.compile(r"^\s*(ALTER\s+TABLE|ANALYZE)\s", re.IGNORECASE)

# pg_statio_user_tables is 1:1 with pg_stat_user_tables (same relid) — a
# LEFT JOIN just in case a table has stats but somehow no I/O row yet, so a
# table never silently drops out of the health list. table_oid/reltoastrelid/
# n_tup_upd/n_tup_hot_upd are appended at the end (not exposed in
# TableHealthRow) purely so compute_table_findings below can run its extra
# checks without extra lookups — dashboard.py::compute_health, which also
# runs this exact query, only reads indices 0-8 and is unaffected.
#
# xid_age is the older of the heap and its TOAST table (VACUUM freezes both,
# and either can be the one that wraps). A partitioned parent holds no rows
# and has relfrozenxid 0, which age() reports as the maximum, so it's 0.
#
# n_live_tup falls back to the catalog's row estimate after a statistics
# reset (app/live_tuples.py); the live_estimated column says so.
#
# heap_blks_read is how many heap blocks came from outside shared_buffers
# since the stats reset: the per-table cache hit % is only colored once it
# passes TABLE_CACHE_HIT_MIN_BLOCK_READS (Sprint 10).
#
# n_tup_ins / n_tup_del (last, Sprint 12) complete the write counters for
# the table's workload class (app/workload_class.py).
_TABLE_HEALTH_COLUMNS = f"""
        s.schemaname,
        s.relname,
        {LIVE_TUPLES_SQL} AS n_live_tup,
        s.n_dead_tup,
        s.last_vacuum,
        s.last_autovacuum,
        s.last_analyze,
        s.last_autoanalyze,
        CASE WHEN c.relkind = 'p' THEN 0
             ELSE greatest(age(c.relfrozenxid), age(toast.relfrozenxid)) END AS xid_age,
        {{total_bytes_expr}} AS total_bytes,
        100.0 * io.heap_blks_hit / nullif(io.heap_blks_hit + io.heap_blks_read, 0) AS cache_hit_pct,
        c.oid AS table_oid,
        c.reltoastrelid,
        s.n_tup_upd,
        s.n_tup_hot_upd,
        {LIVE_TUPLES_ESTIMATED_SQL} AS live_estimated,
        io.heap_blks_read,
        s.n_tup_ins,
        s.n_tup_del
"""

# pg_total_relation_size() stats every segment file of a table's heap, TOAST
# and indexes on disk — cheap for one table (TABLE_HEALTH_SINGLE_QUERY below)
# but, run for every user table on every request, its cost scales with table/
# index count and storage latency. The bulk query below leaves total_bytes
# NULL here instead and get_table_health merges in the background-collected
# size snapshot (fetch_table_size_cache) — everything else in
# this query stays pure in-memory catalog/stats reads with no disk I/O.
TABLE_HEALTH_QUERY = f"""
    SELECT
{_TABLE_HEALTH_COLUMNS.format(total_bytes_expr="NULL::bigint")}
    FROM pg_stat_user_tables s
    JOIN pg_class c ON c.oid = s.relid
    LEFT JOIN pg_class toast ON toast.oid = c.reltoastrelid
    LEFT JOIN pg_statio_user_tables io ON io.relid = s.relid
    ORDER BY s.n_dead_tup DESC
"""

TABLE_HEALTH_SINGLE_QUERY = f"""
    SELECT
{_TABLE_HEALTH_COLUMNS.format(total_bytes_expr="pg_total_relation_size(c.oid)")}
    FROM pg_stat_user_tables s
    JOIN pg_class c ON c.oid = s.relid
    LEFT JOIN pg_class toast ON toast.oid = c.reltoastrelid
    LEFT JOIN pg_statio_user_tables io ON io.relid = s.relid
    WHERE s.schemaname = %s AND s.relname = %s
"""

# Latest background-collected size per table (run_table_metrics_cycle,
# scheduler.py, default every 5 min), read from pgdba-store rather than the
# target. Every row of one collection cycle shares one collected_at, so this
# reads exactly the newest cycle (if it's recent enough) — cheap regardless
# of the 30-day retention window or table count.
TABLE_SIZE_CACHE_LOOKBACK_MINUTES = 10
TABLE_SIZE_CACHE_QUERY = """
    SELECT schema_name, table_name, total_bytes, collected_at
    FROM table_stat_snapshots
    WHERE target_id = %(target_id)s AND total_bytes IS NOT NULL
      AND collected_at = (
          SELECT max(collected_at) FROM table_stat_snapshots
          WHERE target_id = %(target_id)s
            AND collected_at >= now() - (%(lookback)s * interval '1 minute')
      )
"""

# One row per column, combining pg_attribute (always present) with pg_stats
# (only populated once ANALYZE has run) via LEFT JOIN, so a never-analyzed
# table's columns still show up with null width/null_frac/n_distinct rather
# than vanishing. is_indexed casts indkey to int2[] (an int2vector's native
# form doesn't support ANY() directly) to check membership in any index's
# key columns, not just a single-column index.
COLUMN_DETAIL_QUERY = """
    SELECT
        a.attname,
        format_type(a.atttypid, a.atttypmod) AS data_type,
        s.avg_width,
        s.null_frac,
        s.n_distinct,
        a.attstattarget,
        EXISTS (
            SELECT 1 FROM pg_index i WHERE i.indrelid = a.attrelid AND a.attnum = ANY(i.indkey::int2[])
        ) AS is_indexed,
        a.attstorage,
        s.correlation
    FROM pg_attribute a
    LEFT JOIN pg_stats s ON s.schemaname = %s AND s.tablename = %s AND s.attname = a.attname
    WHERE a.attrelid = %s AND a.attnum > 0 AND NOT a.attisdropped
    ORDER BY a.attnum
"""

RELOPTIONS_QUERY = "SELECT reloptions FROM pg_class WHERE oid = %s"

# The server-wide values a table without its own override actually runs
# under right now — read live rather than assumed, since these are
# themselves postgresql.conf settings a DBA may have already tuned.
AUTOVACUUM_DEFAULTS_QUERY = """
    SELECT
        current_setting('autovacuum')::boolean,
        current_setting('autovacuum_vacuum_scale_factor')::float,
        current_setting('autovacuum_analyze_scale_factor')::float,
        current_setting('autovacuum_vacuum_threshold')::bigint
"""

# pg_stat_progress_vacuum only has a row for a table while a VACUUM (manual
# or autovacuum) is actively running against it — 0 rows the rest of the
# time. Feeds find_dead_tuple_finding's "already in progress" note and
# TableAutovacuumDetail's live status, so a table sitting at a critical
# dead-tuple % isn't reported as needing action it's already getting.
VACUUM_PROGRESS_QUERY = """
    SELECT phase, heap_blks_total, heap_blks_scanned
    FROM pg_stat_progress_vacuum
    WHERE relid = %s
"""

# Feeds find_dead_tuple_growth_forecast — pgdba-store's own history, not the
# target. Capped to a recent lookback (not the full 30-day retention window)
# since a near-term trend is what a "days until X" projection should be
# based on, not a table's entire history.
DEAD_TUPLE_HISTORY_LOOKBACK_DAYS = 3
DEAD_TUPLE_HISTORY_QUERY = """
    SELECT collected_at, dead_pct
    FROM table_stat_snapshots
    WHERE target_id = %s AND schema_name = %s AND table_name = %s
      AND dead_pct IS NOT NULL
      AND collected_at >= now() - (%s * interval '1 day')
    ORDER BY collected_at ASC
"""

_STORAGE_CODE_LABELS = {"p": "plain", "e": "external", "m": "main", "x": "extended"}


def fetch_table_health_rows(cur, allowed_schemas: list[str] | None = None) -> list:
    """Runs TABLE_HEALTH_QUERY and, when the target has TimescaleDB
    installed, rolls per-chunk rows up onto their parent hypertable
    (app/timescaledb_health.py) before anyone reads them as "the" table
    health rows — otherwise a hypertable shows up as N cryptically-named
    _timescaledb_internal chunk rows plus its own always-near-empty native
    row, instead of one row with real numbers. Shared by this module's own
    endpoints and dashboard.py::compute_health (which reuses this function
    directly for its Bloat/Wraparound tiles), so every screen agrees.

    allowed_schemas (app/schema_filter.py) is applied AFTER aggregation, not
    as a SQL WHERE clause — a hypertable's chunks physically live in
    _timescaledb_internal, not the hypertable's own schema, so filtering at
    the SQL level would silently drop every chunk (and revert to the
    near-empty native-row bug this module works around) for any target whose
    allowlist doesn't happen to also name _timescaledb_internal. Filtering
    the already-aggregated rows by their (now hypertable-identity) schema
    name instead sidesteps that entirely."""
    cur.execute(TABLE_HEALTH_QUERY)
    rows = cur.fetchall()
    if is_timescaledb_installed(cur):
        rows = aggregate_hypertable_rows(rows, cur)
    if allowed_schemas:
        rows = [row for row in rows if row[0] in allowed_schemas]
    return rows


def _reloption_value(reloptions, key, default):
    reloptions = reloptions or []
    prefix = f"{key}="
    for opt in reloptions:
        if opt.startswith(prefix):
            return opt[len(prefix) :]
    return default


def _fetch_toast_bytes(cur, table_oid, reltoastrelid) -> tuple[int, int]:
    cur.execute("SELECT pg_relation_size(%s::oid)", (table_oid,))
    heap_bytes = cur.fetchone()[0]
    toast_bytes = 0
    if reltoastrelid:
        cur.execute("SELECT pg_total_relation_size(%s::oid)", (reltoastrelid,))
        toast_bytes = cur.fetchone()[0]
    return heap_bytes, toast_bytes


def _fetch_vacuum_progress(cur, table_oid) -> tuple[str | None, float | None]:
    cur.execute(VACUUM_PROGRESS_QUERY, (table_oid,))
    row = cur.fetchone()
    if row is None:
        return None, None
    phase, heap_blks_total, heap_blks_scanned = row
    progress_pct = (100.0 * heap_blks_scanned / heap_blks_total) if heap_blks_total else None
    return phase, progress_pct


def _fetch_dead_pct_history(target_id: uuid.UUID, schema_name: str, table_name: str):
    """Reads pgdba-store, not the target — called from inside _analyze_table,
    which both callers wrap in a try/except scoped to target-connection
    errors (psycopg.Error -> 502 "Could not reach target" in the live
    endpoint, a broad Exception -> deep_scan_runs error in the nightly scan).
    A store hiccup here isn't a target problem and, for the deep scan
    especially, shouldn't abort every other table's otherwise-good findings
    just because this one table's forecast history couldn't be read — so it's
    caught locally and treated the same as "not enough history yet"."""
    try:
        with store_conn() as conn, conn.cursor() as cur:
            cur.execute(
                DEAD_TUPLE_HISTORY_QUERY, (target_id, schema_name, table_name, DEAD_TUPLE_HISTORY_LOOKBACK_DAYS)
            )
            return cur.fetchall()
    except psycopg.Error:
        return []


def _rollup_size_cache_for_hypertables(
    size_cache: dict[tuple[str, str], tuple[int, object]],
    chunk_map: dict[tuple[str, str], tuple[str, str]],
) -> dict[tuple[str, str], tuple[int, object]]:
    """run_table_metrics_cycle (scheduler.py) isn't TimescaleDB-aware, so
    size_cache has one raw sample per chunk (plus one for the hypertable's
    own near-empty native relation) rather than one meaningful sample per
    hypertable — mirrors aggregate_hypertable_rows's summation, but over
    cached (bytes, collected_at) pairs instead of live query rows.
    total_bytes_as_of is reported as the OLDEST contributing sample so the
    "as of" hint never claims fresher data than the least-recently-collected
    chunk actually backing it."""
    if not chunk_map:
        return size_cache
    hypertable_identifiers = set(chunk_map.values())
    grouped: dict[tuple[str, str], list[tuple[int, object]]] = {}
    rolled: dict[tuple[str, str], tuple[int, object]] = {}
    for key, sample in size_cache.items():
        hypertable_key = chunk_map.get(key)
        if hypertable_key is not None:
            grouped.setdefault(hypertable_key, []).append(sample)
        elif key in hypertable_identifiers:
            grouped.setdefault(key, []).append(sample)
        else:
            rolled[key] = sample
    for key, samples in grouped.items():
        as_of_values = [as_of for _, as_of in samples if as_of is not None]
        rolled[key] = (sum(bytes_ for bytes_, _ in samples), min(as_of_values) if as_of_values else None)
    return rolled


def fetch_table_size_cache(
    target_id: uuid.UUID, chunk_map: dict[tuple[str, str], tuple[str, str]] | None = None
) -> dict[tuple[str, str], tuple[int, object]]:
    """Latest background-collected size per (schema, table) — see
    TABLE_SIZE_CACHE_QUERY above. Only used by the bulk list endpoint
    (get_table_health); a store hiccup here just leaves Size unavailable for
    this request rather than failing the whole list, same degradation as
    _fetch_dead_pct_history."""
    try:
        with store_conn() as conn, conn.cursor() as cur:
            cur.execute(
                TABLE_SIZE_CACHE_QUERY, {"target_id": target_id, "lookback": TABLE_SIZE_CACHE_LOOKBACK_MINUTES}
            )
            size_cache = {
                (schema, table): (int(value), collected_at) for schema, table, value, collected_at in cur.fetchall()
            }
    except psycopg.Error:
        return {}
    if chunk_map:
        size_cache = _rollup_size_cache_for_hypertables(size_cache, chunk_map)
    return size_cache


def _build_table_health_row(row, size_cache: dict | None = None, bloat_map: dict | None = None) -> TableHealthRow:
    """bloat_map: (schema, table) -> Bloat from app/bloat_estimate.py; a
    table missing from it (no usable statistics) shows bloat as unknown."""
    (
        schema_name,
        table_name,
        live_tuples,
        dead_tuples,
        last_vacuum,
        last_autovacuum,
        last_analyze,
        last_autoanalyze,
        xid_age,
        total_bytes,
        cache_hit_pct,
        _table_oid,
        _reltoastrelid,
        n_tup_upd,
        _n_tup_hot_upd,
        live_estimated,
        heap_blocks_read,
        n_tup_ins,
        n_tup_del,
    ) = row
    live_tuples = live_tuples or 0
    dead_tuples = dead_tuples or 0
    total = live_tuples + dead_tuples
    dead_pct = (100.0 * dead_tuples / total) if total > 0 else 0.0
    workload_class = classify_table(live_tuples, n_tup_ins, n_tup_upd, n_tup_del)
    total_bytes_as_of = None
    known_bytes = total_bytes
    if size_cache is not None:
        cached = size_cache.get((schema_name, table_name))
        total_bytes, total_bytes_as_of = cached if cached else (0, None)
        known_bytes = cached[0] if cached else None
    bloat = (bloat_map or {}).get((schema_name, table_name))
    return TableHealthRow(
        schema_name=schema_name,
        table_name=table_name,
        live_tuples=live_tuples,
        live_tuples_estimated=bool(live_estimated),
        dead_tuples=dead_tuples,
        dead_pct=dead_pct,
        # A queue or lock table lives with dead rows; its bloat column is
        # what to watch (Sprint 12).
        dead_pct_severity=(
            "healthy" if tolerates_dead_rows(workload_class) else dead_rows_severity(dead_pct, dead_tuples, known_bytes)
        ),
        workload_class=workload_class,
        bloat_bytes=bloat.bloat_bytes if bloat else None,
        bloat_pct=bloat.bloat_pct if bloat else None,
        bloat_severity=table_bloat_severity(bloat),
        last_vacuum=last_vacuum,
        last_autovacuum=last_autovacuum,
        last_analyze=last_analyze,
        last_autoanalyze=last_autoanalyze,
        xid_age=xid_age,
        wraparound_severity=wraparound_severity(xid_age),
        total_bytes=total_bytes,
        total_bytes_as_of=total_bytes_as_of,
        cache_hit_pct=cache_hit_pct,
        cache_hit_pct_severity=table_cache_hit_severity(cache_hit_pct, heap_blocks_read),
    )


def _autovacuum_overrides(reloptions) -> dict[str, str]:
    """The table's own autovacuum and fillfactor storage parameters (its
    TOAST table's too, as toast.*), as {name: value}."""
    overrides = {}
    for opt in reloptions or []:
        name, _, value = opt.partition("=")
        if name.startswith(("autovacuum_", "toast.autovacuum_")) or name == "fillfactor":
            overrides[name] = value
    return overrides


def _seconds_since(*timestamps) -> float | None:
    known = [ts for ts in timestamps if ts is not None]
    if not known:
        return None
    return max(0.0, (datetime.now(timezone.utc) - max(known)).total_seconds())


def _analyze_table(
    cur, row, target_id: uuid.UUID, bloat_map: dict | None = None, xmin_holders: list | None = None
) -> tuple[list[dict], dict]:
    """Runs every Table Health advisor query for one table once, and returns
    (findings, detail) — detail carries the raw supporting data (every
    column's stats, storage breakdown, effective autovacuum settings) the
    live per-table endpoint shows alongside the findings themselves.
    compute_table_findings below (used by the nightly deep scan) just takes
    the findings half; the detail half is never persisted.

    target_id is only needed for find_dead_tuple_growth_forecast, which
    reads pgdba-store's own table_stat_snapshots history (table_metrics_cycle) —
    everything else here queries the target via cur, same as before.

    For a TimescaleDB hypertable, `row`'s dead/live tuple counts are already
    a chunk-aggregate (app/timescaledb_health.py), but `table_oid`/
    `reltoastrelid` still point at the hypertable's own (real, but nearly
    empty) relation — so this function's own heap/TOAST byte lookups
    (_fetch_toast_bytes) and column/reloptions reads describe that one
    relation, not a chunk-aggregate. Known, scoped limitation: the primary
    Table Health list is chunk-aware; this expandable per-table detail panel
    isn't yet.

    Sprint 12: the table's workload class (app/workload_class.py) decides
    which dead-row findings apply and adds tuning advice; xmin_holders
    (XMIN_HOLDERS_QUERY rows, read here when not given — the deep scan
    reads them once for all tables) name what keeps dead rows from being
    removed."""
    (
        schema_name,
        table_name,
        n_live_tup,
        n_dead_tup,
        last_vacuum,
        last_autovacuum,
        last_analyze,
        last_autoanalyze,
        _xid_age,
        total_bytes,
        _cache_hit_pct,
        table_oid,
        reltoastrelid,
        n_tup_upd,
        n_tup_hot_upd,
        _live_estimated,
        _heap_blocks_read,
        n_tup_ins,
        n_tup_del,
    ) = row
    n_live_tup = n_live_tup or 0
    n_dead_tup = n_dead_tup or 0
    n_tup_upd = n_tup_upd or 0
    n_tup_hot_upd = n_tup_hot_upd or 0
    total = n_live_tup + n_dead_tup
    dead_pct = (100.0 * n_dead_tup / total) if total > 0 else 0.0
    workload_class = classify_table(n_live_tup, n_tup_ins, n_tup_upd, n_tup_del)

    heap_bytes, toast_bytes = _fetch_toast_bytes(cur, table_oid, reltoastrelid)
    raw_severity = dead_rows_severity(dead_pct, n_dead_tup, heap_bytes + toast_bytes)
    # A queue or lock table isn't judged by its dead-row share (Sprint 12).
    severity = "healthy" if tolerates_dead_rows(workload_class) else raw_severity

    blocker_note = None
    if severity != "healthy":
        if xmin_holders is None:
            cur.execute(XMIN_HOLDERS_QUERY)
            xmin_holders = cur.fetchall()
        blocker_note = vacuum_blocker_note(
            vacuum_blockers(xmin_holders, _seconds_since(last_vacuum, last_autovacuum))
        )
    # The deep scan passes one bulk estimate for all tables; the live detail
    # endpoint measures this one table as exactly as it can (pgstattuple).
    if bloat_map is not None:
        bloat = bloat_map.get((schema_name, table_name))
    else:
        bloat = fetch_single_table_bloat(cur, schema_name, table_name)

    cur.execute(COLUMN_DETAIL_QUERY, (schema_name, table_name, table_oid))
    column_rows = [ColumnDetail(*col_row) for col_row in cur.fetchall()]
    # attstorage comes back as a single-char code (p/e/m/x) — resolved to a
    # readable label once here rather than in every consumer.
    column_rows = [col._replace(storage=_STORAGE_CODE_LABELS.get(col.storage, col.storage)) for col in column_rows]

    cur.execute(RELOPTIONS_QUERY, (table_oid,))
    reloptions_row = cur.fetchone()
    reloptions = reloptions_row[0] if reloptions_row else None

    cur.execute(AUTOVACUUM_DEFAULTS_QUERY)
    (
        server_autovacuum_enabled,
        server_vacuum_scale_factor,
        server_analyze_scale_factor,
        server_vacuum_threshold,
    ) = cur.fetchone()
    overrides = _autovacuum_overrides(reloptions)

    autovacuum_enabled_override = _reloption_value(reloptions, "autovacuum_enabled", None)
    autovacuum_enabled = (
        (autovacuum_enabled_override != "false") if autovacuum_enabled_override is not None else server_autovacuum_enabled
    )
    has_custom_scale_factor = _reloption_value(reloptions, "autovacuum_vacuum_scale_factor", None) is not None
    vacuum_scale_factor = float(
        _reloption_value(reloptions, "autovacuum_vacuum_scale_factor", server_vacuum_scale_factor)
    )
    analyze_scale_factor = float(
        _reloption_value(reloptions, "autovacuum_analyze_scale_factor", server_analyze_scale_factor)
    )
    fillfactor = int(_reloption_value(reloptions, "fillfactor", 100))
    vacuum_threshold = int(_reloption_value(reloptions, "autovacuum_vacuum_threshold", server_vacuum_threshold))
    autovacuum_trigger = int(vacuum_threshold + vacuum_scale_factor * n_live_tup)
    hot_update_ratio = (n_tup_hot_upd / n_tup_upd) if n_tup_upd > 0 else None

    vacuum_phase, vacuum_progress_pct = _fetch_vacuum_progress(cur, table_oid)
    # A queue table gets no dead-% forecast either, so skip its history read.
    dead_pct_history = (
        [] if tolerates_dead_rows(workload_class) else _fetch_dead_pct_history(target_id, schema_name, table_name)
    )

    bloat_findings = find_table_bloat(schema_name, table_name, bloat, "table health")
    if tolerates_dead_rows(workload_class):
        for finding in bloat_findings:
            finding["summary"] += QUEUE_BLOAT_NOTE
    # A queue or hot-update table gets its own tuning suggestion, which
    # covers what the generic large-table scale-factor one would say.
    tuned_classes = ("queue", "hot_update")
    findings = (
        find_never_vacuumed(schema_name, table_name, n_live_tup, last_vacuum, last_autovacuum)
        + find_never_analyzed(schema_name, table_name, n_live_tup, last_analyze, last_autoanalyze)
        + find_dead_tuple_finding(
            schema_name, table_name, dead_pct, severity, vacuum_phase, vacuum_progress_pct, blocker_note
        )
        + find_dead_tuple_growth_forecast(
            schema_name,
            table_name,
            dead_pct,
            severity,
            dead_pct_history,
            counts=dead_rows_counts(n_dead_tup, heap_bytes + toast_bytes),
        )
        + bloat_findings
        + find_toast_heavy(schema_name, table_name, heap_bytes, toast_bytes, column_rows)
        + find_wide_columns(schema_name, table_name, column_rows)
        + find_low_statistics_target_candidates(schema_name, table_name, n_live_tup, column_rows)
        + (
            []
            if workload_class in tuned_classes
            else find_autovacuum_scale_factor_candidate(
                schema_name, table_name, n_live_tup, has_custom_scale_factor, vacuum_scale_factor
            )
        )
        + find_autovacuum_tuning(
            schema_name,
            table_name,
            workload_class,
            n_live_tup,
            heap_bytes + toast_bytes,
            vacuum_scale_factor,
            overrides,
            dead_rows_piling=raw_severity != "healthy",
        )
        + find_low_hot_update_ratio_candidate(schema_name, table_name, n_tup_upd, n_tup_hot_upd, fillfactor)
        + find_append_only_candidate(schema_name, table_name, workload_class, heap_bytes + toast_bytes, column_rows)
    )

    detail = {
        "columns": column_rows,
        "heap_bytes": heap_bytes,
        "toast_bytes": toast_bytes,
        "total_bytes": total_bytes,
        "autovacuum_enabled": autovacuum_enabled,
        "vacuum_scale_factor": vacuum_scale_factor,
        "analyze_scale_factor": analyze_scale_factor,
        "has_custom_scale_factor": has_custom_scale_factor,
        "fillfactor": fillfactor,
        "n_live_tup": n_live_tup,
        "n_dead_tup": n_dead_tup,
        "n_tup_upd": n_tup_upd,
        "n_tup_hot_upd": n_tup_hot_upd,
        "hot_update_ratio": hot_update_ratio,
        "vacuum_phase": vacuum_phase,
        "vacuum_progress_pct": vacuum_progress_pct,
        "bloat": bloat,
        "workload_class": workload_class,
        "n_tup_ins": int(n_tup_ins or 0),
        "n_tup_del": int(n_tup_del or 0),
        "vacuum_threshold": vacuum_threshold,
        "autovacuum_trigger": autovacuum_trigger,
        "overrides": overrides,
    }
    return findings, detail


def compute_table_findings(
    cur, row, target_id: uuid.UUID, bloat_map: dict | None = None, xmin_holders: list | None = None
) -> list[dict]:
    """Findings only — used by compute_all_table_health_findings (the
    nightly deep scan's per-table loop), which has no use for the detail
    half _analyze_table also computes."""
    return _analyze_table(cur, row, target_id, bloat_map, xmin_holders)[0]


def compute_all_table_health_findings(cur, target_id: uuid.UUID) -> list[dict]:
    """Loops compute_table_findings across every user table — used only by
    the nightly deep scan (scheduler.py::run_deep_scan_cycle) and its manual
    "Run Deep Scan Now" trigger. The live Table Health screen never calls
    this: it fetches per-table findings lazily, only for a table the user
    actually expands, to keep the existing 15s poll cheap. Already has
    target_id in scope (table-health's one special case needing it, per its
    own dead-tuple-growth-forecast use below), so its schema allowlist
    (app/schema_filter.py) is applied here too, unlike the other seven deep
    scan categories."""
    allowed_schemas = get_allowed_schemas(target_id)
    rows = fetch_table_health_rows(cur, allowed_schemas)
    bloat_map = fetch_table_bloat(cur, allowed_schemas)
    cur.execute(XMIN_HOLDERS_QUERY)
    xmin_holders = cur.fetchall()
    findings = []
    for row in rows:
        findings += compute_table_findings(cur, row, target_id, bloat_map, xmin_holders)
    return findings


@router.get("/{target_id}/table-health", response_model=TableHealthResponse)
def get_table_health(target_id: uuid.UUID):
    allowed_schemas = get_allowed_schemas(target_id)
    try:
        with connect_to_target(target_id) as conn, conn.cursor() as cur:
            rows = fetch_table_health_rows(cur, allowed_schemas)
            # Needed to roll the (TimescaleDB-unaware) background size cache
            # up from per-chunk samples onto their hypertable, same as `rows`
            # itself was just rolled up above — read here, while the target
            # connection is still open, rather than from fetch_table_size_cache
            # (which only talks to pgdba-store, not the target).
            chunk_map = fetch_chunk_map(cur) if is_timescaledb_installed(cur) else {}
            bloat_map = get_table_bloat(cur, target_id, allowed_schemas)
    except psycopg.Error as exc:
        raise HTTPException(status_code=502, detail=f"Could not reach target: {exc}") from exc

    size_cache = fetch_table_size_cache(target_id, chunk_map)
    return TableHealthResponse(tables=[_build_table_health_row(row, size_cache, bloat_map) for row in rows])


@router.get(
    "/{target_id}/table-health/{schema_name}/{table_name}/findings",
    response_model=TableHealthDetailResponse,
)
def get_table_health_findings(target_id: uuid.UUID, schema_name: str, table_name: str):
    try:
        with connect_to_target(target_id) as conn, conn.cursor() as cur:
            cur.execute(TABLE_HEALTH_SINGLE_QUERY, (schema_name, table_name))
            row = cur.fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="Table not found on target.")
            findings, detail = _analyze_table(cur, row, target_id)
    except psycopg.Error as exc:
        raise HTTPException(status_code=502, detail=f"Could not reach target: {exc}") from exc

    hidden_ids = get_hidden_finding_ids(target_id)
    findings = [finding for finding in findings if finding["id"] not in hidden_ids]

    index_bytes = max(0, detail["total_bytes"] - detail["heap_bytes"] - detail["toast_bytes"])

    return TableHealthDetailResponse(
        findings=[IndexFinding(**finding) for finding in findings],
        columns=[
            TableColumnDetail(
                attname=col.attname,
                data_type=col.data_type,
                avg_width=col.avg_width,
                null_frac=col.null_frac,
                n_distinct=col.n_distinct,
                attstattarget=col.attstattarget,
                is_indexed=col.is_indexed,
                storage=col.storage,
                correlation=col.correlation,
            )
            for col in detail["columns"]
        ],
        storage=TableStorageDetail(
            heap_bytes=detail["heap_bytes"],
            toast_bytes=detail["toast_bytes"],
            index_bytes=index_bytes,
            total_bytes=detail["total_bytes"],
            bloat_bytes=detail["bloat"].bloat_bytes if detail["bloat"] else None,
            bloat_pct=detail["bloat"].bloat_pct if detail["bloat"] else None,
            bloat_method=detail["bloat"].method if detail["bloat"] else None,
        ),
        autovacuum=TableAutovacuumDetail(
            autovacuum_enabled=detail["autovacuum_enabled"],
            vacuum_scale_factor=detail["vacuum_scale_factor"],
            analyze_scale_factor=detail["analyze_scale_factor"],
            has_custom_scale_factor=detail["has_custom_scale_factor"],
            fillfactor=detail["fillfactor"],
            n_live_tup=detail["n_live_tup"],
            n_dead_tup=detail["n_dead_tup"],
            n_tup_upd=detail["n_tup_upd"],
            n_tup_hot_upd=detail["n_tup_hot_upd"],
            hot_update_ratio=detail["hot_update_ratio"],
            vacuum_in_progress=detail["vacuum_phase"] is not None,
            vacuum_phase=detail["vacuum_phase"],
            vacuum_progress_pct=detail["vacuum_progress_pct"],
            workload_class=detail["workload_class"],
            n_tup_ins=detail["n_tup_ins"],
            n_tup_del=detail["n_tup_del"],
            vacuum_threshold=detail["vacuum_threshold"],
            autovacuum_trigger=detail["autovacuum_trigger"],
            overrides=detail["overrides"],
        ),
    )


@router.post("/{target_id}/table-health/apply", response_model=ActionRunResult)
def apply_table_health_finding(target_id: uuid.UUID, payload: ApplyTableHealthFindingRequest):
    """Re-derives the finding's DDL server-side from the target's current
    catalog state — statistics target, autovacuum scale factor, and
    fillfactor are the checks that have one — and runs only that. The
    client names which table and which finding to apply, never the DDL
    itself. All three are fast, non-destructive ALTER TABLE metadata changes
    (no CONCURRENTLY, no lock beyond a brief catalog update), so this runs
    in a normal transaction rather than needing autocommit."""
    ensure_writable(target_id, "apply table health finding")
    statements = _table_health_statements(target_id, payload)
    done: list[StepResult] = []
    try:
        with connect_to_target(
            target_id, autocommit=True, statement_timeout_ms=MAINTENANCE_STATEMENT_TIMEOUT_MS
        ) as conn, conn.cursor() as cur:
            # Sprint 16: through the safe-action pipeline — the current
            # setting is saved as the rollback before the change runs, and
            # the catalog is checked afterwards.
            steps = plan_statements(cur, statements)
            try:
                done = run_steps(cur, target_id, steps, payload.finding_id)
            except StepFailed as failed:
                done = failed.done
                raise failed.error from failed
            finally:
                for result in done:
                    audit(
                        "apply table health finding",
                        target_id,
                        f"{payload.finding_id}: {result.statement[:120]}",
                        applied_action_id=result.applied_action_id,
                    )
    except ActionPlanError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except psycopg.Error as exc:
        audit("apply table health finding", target_id, payload.finding_id, exc)
        raise HTTPException(status_code=502, detail=f"Could not apply this change: {exc}") from exc

    return action_run_result(done)


def _table_health_statements(target_id: uuid.UUID, payload: ApplyTableHealthFindingRequest) -> list[str]:
    try:
        with connect_to_target(target_id) as conn, conn.cursor() as cur:
            cur.execute(TABLE_HEALTH_SINGLE_QUERY, (payload.schema_name, payload.table_name))
            row = cur.fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="Table not found on target.")
            # bloat_map={}: the bloat finding has no DDL to apply, so don't
            # spend a pgstattuple scan on it here.
            findings, _detail = _analyze_table(cur, row, target_id, bloat_map={})
    except psycopg.Error as exc:
        raise HTTPException(status_code=502, detail=f"Could not reach target: {exc}") from exc

    finding = next((f for f in findings if f["id"] == payload.finding_id), None)
    if finding is None:
        raise HTTPException(
            status_code=404, detail="This finding no longer applies — it may have been resolved already."
        )
    if not finding.get("recommended_ddl"):
        raise HTTPException(status_code=400, detail="This finding has no DDL to apply.")

    # Split on semicolons outside quotes, not by line — a quoted identifier
    # may itself contain a newline (see app/sql_ident.py).
    statements = split_sql_statements(finding["recommended_ddl"])
    if not statements or not all(ALLOWED_APPLY_STATEMENT.match(statement) for statement in statements):
        raise HTTPException(status_code=400, detail="This finding's DDL can't be applied from here.")
    return statements


@router.post("/{target_id}/table-health/preview", response_model=ActionPreview)
def preview_table_health_finding(target_id: uuid.UUID, payload: ApplyTableHealthFindingRequest):
    """What Apply would run, with each statement's rollback (the current
    setting, read now) and the check that follows it. Nothing changes."""
    ensure_writable(target_id, "apply table health finding")
    statements = _table_health_statements(target_id, payload)
    try:
        with connect_to_target(target_id) as conn, conn.cursor() as cur:
            steps = plan_statements(cur, statements)
    except ActionPlanError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except psycopg.Error as exc:
        raise HTTPException(status_code=502, detail=f"Could not reach target: {exc}") from exc
    return action_preview(steps)


def _table_health_deep_scan_status(target_id: uuid.UUID) -> TableHealthDeepScanStatus:
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT finished_at, status, error FROM deep_scan_runs
            WHERE target_id = %s AND category = 'table health'
            ORDER BY finished_at DESC LIMIT 1
            """,
            (target_id,),
        )
        run_row = cur.fetchone()

        cur.execute(
            "SELECT count(*) FROM deep_scan_findings WHERE target_id = %s AND category = 'table health' AND status = 'open'",
            (target_id,),
        )
        open_findings = cur.fetchone()[0]

    return TableHealthDeepScanStatus(
        last_run_at=run_row[0] if run_row else None,
        last_run_status=run_row[1] if run_row else None,
        last_run_error=run_row[2] if run_row else None,
        open_findings=open_findings,
    )


@router.get("/{target_id}/table-health/deep-scan", response_model=TableHealthDeepScanStatus)
def get_table_health_deep_scan_status(target_id: uuid.UUID):
    return _table_health_deep_scan_status(target_id)


@router.post("/{target_id}/table-health/deep-scan", response_model=TableHealthDeepScanStatus)
def run_table_health_deep_scan(target_id: uuid.UUID):
    """"Run Deep Scan Now" — runs the table-health category immediately for
    this target instead of waiting for the nightly cron, writing to the
    same deep_scan_findings/deep_scan_runs history (docs/DATA_MODEL.md).

    Imports scheduler locally (not at module level) since scheduler.py
    itself imports compute_all_table_health_findings from this module —
    a module-level import here would be a circular import at startup."""
    from app import scheduler

    try:
        scheduler.run_table_health_deep_scan_now(target_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    audit("run table health deep scan", target_id)

    return _table_health_deep_scan_status(target_id)
