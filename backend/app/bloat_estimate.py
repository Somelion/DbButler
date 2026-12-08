"""Physical bloat: how much of a table's or B-tree index's file is empty
space (Sprint 9, Epic 9.1).

Dead rows (pg_stat_user_tables.n_dead_tup) and bloat are different things.
VACUUM turns dead rows into free space inside the file, but only gives
space back to the operating system when whole pages at the very end of the
file are empty. A small table that's updated thousands of times a minute
(a job-lock table like ShedLock's) can show 0 dead rows and still be 99%
empty space, which every sequential scan reads. That's what this module
measures.

Two methods:

  estimate     Statistics-based, after the widely used ioguix queries
               (github.com/ioguix/pgsql-bloat-estimation): from each
               column's average width and null fraction in pg_stats and the
               row count in pg_class, work out how many pages the rows need
               (respecting fillfactor) and compare with the pages the file
               has. Catalog reads only, no table I/O, so it's cheap enough
               for the Dashboard and the Table Health list. It needs
               up-to-date statistics (ANALYZE), and pg_stats only shows
               columns of tables the login role can SELECT from — for a
               pg_monitor-only role without SELECT there is no estimate
               ("unknown"), never a wrong one.
  pgstattuple  pgstattuple_approx() from the pgstattuple extension, used
               for one table at a time (Table Health detail) when the
               extension is installed and the role may run it (pg_monitor
               includes pg_stat_scan_tables, which may). It reads the pages
               the visibility map doesn't mark all-visible, so it's never
               run across all tables, and skipped above
               PGSTATTUPLE_MAX_TABLE_BYTES.

Both are approximations; the UI says which one a number comes from.
"""

import logging
import threading
import time
import uuid
from dataclasses import dataclass

import psycopg

from app.logging_setup import ProblemLog, first_line
from app.schema_filter import schema_filter_params, schema_filter_sql
from app.sql_ident import quote_qualified
from app.units import format_bytes

logger = logging.getLogger(__name__)
_problems = ProblemLog(logger)

# Same internal-schema rule as Index Advisor (routers/index_advisor.py):
# TimescaleDB keeps chunks in _timescaledb_internal, managed by the
# extension, not something to repack by hand.
_INTERNAL_SCHEMA_PATTERN = "^(pg_toast|_timescaledb|timescaledb_)"

# Below this size the estimate's rounding (a page or two either way) is a
# large share of the table, and the space at stake is trivial anyway.
BLOAT_MIN_REAL_BYTES = 10 * 1024 * 1024
BLOAT_MIN_WASTED_BYTES = 5 * 1024 * 1024
TABLE_BLOAT_PCT_ATTENTION = 30
TABLE_BLOAT_PCT_CRITICAL = 60
# A freshly built B-tree is already ~10% free (fillfactor 90, which the
# estimate accounts for) and B-trees settle around 30% after normal page
# splits, so index thresholds sit higher than table ones.
INDEX_BLOAT_PCT_ATTENTION = 40
INDEX_BLOAT_PCT_CRITICAL = 70
# Critical needs both a high share and a lot of space: a 50 MB table that's
# 90% empty is worth fixing, but it isn't an emergency.
BLOAT_CRITICAL_MIN_WASTED_BYTES = 1024 * 1024 * 1024

PGSTATTUPLE_MAX_TABLE_BYTES = 5 * 1024 * 1024 * 1024

# Dashboard and Table Health poll every few seconds; the estimate doesn't
# need to be fresher than the statistics it's built on.
CACHE_TTL_SECONDS = 300

# `%%` because these run with a (possibly empty) params list, so psycopg
# parses placeholders and a bare % (the modulo operator) would be one.
TABLE_BLOAT_SQL = f"""
WITH cols AS (
    SELECT
        ns.nspname AS schemaname,
        tbl.relname AS tblname,
        tbl.reltuples,
        tbl.relpages AS heappages,
        coalesce(toast.relpages, 0) AS toastpages,
        coalesce(toast.reltuples, 0) AS toasttuples,
        coalesce(substring(array_to_string(tbl.reloptions, ' ') FROM 'fillfactor=([0-9]+)')::smallint, 100)
            AS fillfactor,
        current_setting('block_size')::numeric AS bs,
        CASE WHEN version() ~ 'mingw32|64-bit|x86_64|ppc64|ia64|amd64|aarch64|arm64' THEN 8 ELSE 4 END AS ma,
        24 AS page_hdr,
        23 + CASE WHEN max(coalesce(s.null_frac, 0)) > 0 THEN (7 + count(*)) / 8 ELSE 0 END AS tpl_hdr_size,
        sum((1 - coalesce(s.null_frac, 0)) * coalesce(s.avg_width, 0)) AS tpl_data_size,
        bool_or(att.atttypid = 'pg_catalog.name'::regtype) OR count(*) <> count(s.attname) AS is_na
    FROM pg_attribute att
    JOIN pg_class tbl ON tbl.oid = att.attrelid
    JOIN pg_namespace ns ON ns.oid = tbl.relnamespace
    LEFT JOIN pg_stats s ON s.schemaname = ns.nspname AND s.tablename = tbl.relname
                        AND s.inherited = false AND s.attname = att.attname
    LEFT JOIN pg_class toast ON toast.oid = tbl.reltoastrelid
    WHERE att.attnum > 0
      AND NOT att.attisdropped
      AND tbl.relkind IN ('r', 'm')
      AND ns.nspname NOT IN ('pg_catalog', 'information_schema')
      AND ns.nspname !~ '{_INTERNAL_SCHEMA_PATTERN}'
      {{schema_filter}}
    GROUP BY ns.nspname, tbl.relname, tbl.reltuples, tbl.relpages, toast.relpages, toast.reltuples, tbl.reloptions
),
sizes AS (
    SELECT *,
        4 + tpl_hdr_size + tpl_data_size + (2 * ma)
          - CASE WHEN tpl_hdr_size %% ma = 0 THEN ma ELSE tpl_hdr_size %% ma END
          - CASE WHEN ceil(tpl_data_size)::int %% ma = 0 THEN ma ELSE ceil(tpl_data_size)::int %% ma END
          AS tpl_size,
        heappages + toastpages AS tblpages
    FROM cols
),
estimates AS (
    SELECT *,
        ceil(reltuples / ((bs - page_hdr) * fillfactor / (tpl_size * 100))) + ceil(toasttuples / 4) AS est_tblpages_ff
    FROM sizes
)
SELECT
    schemaname,
    tblname,
    reltuples,
    (bs * tblpages)::bigint AS real_bytes,
    CASE WHEN tblpages > est_tblpages_ff THEN ((tblpages - est_tblpages_ff) * bs)::bigint ELSE 0 END AS bloat_bytes,
    CASE WHEN tblpages > 0 AND tblpages > est_tblpages_ff
         THEN 100 * (tblpages - est_tblpages_ff) / tblpages::float ELSE 0 END AS bloat_pct,
    is_na
FROM estimates
"""

# B-tree only (the estimate models B-tree pages). An expression column's
# statistics live under the index's own name in pg_stats, hence attrelname.
INDEX_BLOAT_SQL = f"""
WITH idx AS (
    SELECT
        ci.oid AS idxoid,
        ci.relname AS idxname,
        ci.reltuples,
        ci.relpages,
        i.indrelid AS tbloid,
        coalesce(substring(array_to_string(ci.reloptions, ' ') FROM 'fillfactor=([0-9]+)')::smallint, 90)
            AS fillfactor,
        i.indnatts,
        string_to_array(textin(int2vectorout(i.indkey)), ' ')::int[] AS indkey
    FROM pg_index i
    JOIN pg_class ci ON ci.oid = i.indexrelid
    WHERE ci.relam = (SELECT oid FROM pg_am WHERE amname = 'btree')
      AND ci.relpages > 0
),
cols AS (
    SELECT
        ct.relnamespace,
        ct.relname AS tblname,
        ic.idxname,
        ic.idxoid,
        ic.reltuples,
        ic.relpages,
        ic.fillfactor,
        ic.indnatts,
        coalesce(a1.attname, a2.attname) AS attname,
        coalesce(a1.atttypid, a2.atttypid) AS atttypid,
        CASE WHEN a1.attnum IS NULL THEN ic.idxname ELSE ct.relname END AS attrelname
    FROM idx ic
    CROSS JOIN LATERAL generate_series(1, ic.indnatts) AS pos(attpos)
    JOIN pg_class ct ON ct.oid = ic.tbloid
    LEFT JOIN pg_attribute a1 ON ic.indkey[pos.attpos] <> 0
                             AND a1.attrelid = ic.tbloid AND a1.attnum = ic.indkey[pos.attpos]
    LEFT JOIN pg_attribute a2 ON ic.indkey[pos.attpos] = 0
                             AND a2.attrelid = ic.idxoid AND a2.attnum = pos.attpos
),
stats AS (
    SELECT
        n.nspname,
        c.tblname,
        c.idxname,
        c.reltuples,
        c.relpages,
        c.fillfactor,
        current_setting('block_size')::numeric AS bs,
        CASE WHEN version() ~ 'mingw32|64-bit|x86_64|ppc64|ia64|amd64|aarch64|arm64' THEN 8 ELSE 4 END AS maxalign,
        24 AS pagehdr,
        16 AS pageopqdata,
        CASE WHEN max(coalesce(s.null_frac, 0)) = 0 THEN 8 ELSE 8 + ((32 + 8 - 1) / 8) END AS index_tuple_hdr_bm,
        sum((1 - coalesce(s.null_frac, 0)) * coalesce(s.avg_width, 1024)) AS nulldatawidth,
        bool_or(c.atttypid = 'pg_catalog.name'::regtype) OR count(*) <> max(c.indnatts) AS is_na
    FROM cols c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    JOIN pg_stats s ON s.schemaname = n.nspname AND s.tablename = c.attrelname
                   AND s.attname = c.attname AND s.inherited = false
    WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
      AND n.nspname !~ '{_INTERNAL_SCHEMA_PATTERN}'
      {{schema_filter}}
    GROUP BY n.nspname, c.tblname, c.idxname, c.idxoid, c.reltuples, c.relpages, c.fillfactor
),
widths AS (
    SELECT *,
        (index_tuple_hdr_bm + maxalign
            - CASE WHEN index_tuple_hdr_bm %% maxalign = 0 THEN maxalign ELSE index_tuple_hdr_bm %% maxalign END
            + nulldatawidth + maxalign
            - CASE WHEN nulldatawidth = 0 THEN 0
                   WHEN nulldatawidth::integer %% maxalign = 0 THEN maxalign
                   ELSE nulldatawidth::integer %% maxalign END
        )::numeric AS nulldatahdrwidth
    FROM stats
),
estimates AS (
    SELECT *,
        1 + ceil(reltuples / nullif(floor(
            (bs - pageopqdata - pagehdr) * fillfactor / (100 * (4 + nulldatahdrwidth)::float)
        ), 0)) AS est_pages_ff
    FROM widths
)
SELECT
    nspname,
    tblname,
    idxname,
    reltuples,
    (bs * relpages)::bigint AS real_bytes,
    CASE WHEN relpages > est_pages_ff THEN (bs * (relpages - est_pages_ff))::bigint ELSE 0 END AS bloat_bytes,
    CASE WHEN relpages > est_pages_ff THEN 100 * (relpages - est_pages_ff)::float / relpages ELSE 0 END AS bloat_pct,
    is_na OR est_pages_ff IS NULL AS is_na
FROM estimates
"""

PGSTATTUPLE_SCHEMA_QUERY = "SELECT extnamespace::regnamespace::text FROM pg_extension WHERE extname = 'pgstattuple'"

TABLE_OID_QUERY = """
    SELECT c.oid, c.relpages::bigint * current_setting('block_size')::bigint,
           coalesce(substring(array_to_string(c.reloptions, ' ') FROM 'fillfactor=([0-9]+)')::int, 100)
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = %s AND c.relname = %s AND c.relkind IN ('r', 'm')
"""


@dataclass(frozen=True)
class Bloat:
    real_bytes: int
    bloat_bytes: int
    bloat_pct: float
    method: str  # "estimate" | "pgstattuple"


def _severity(real_bytes, bloat_bytes, bloat_pct, attention_pct, critical_pct) -> str:
    if real_bytes is None or bloat_bytes is None or bloat_pct is None:
        return "unknown"
    if real_bytes < BLOAT_MIN_REAL_BYTES or bloat_bytes < BLOAT_MIN_WASTED_BYTES:
        return "healthy"
    if bloat_pct >= critical_pct and bloat_bytes >= BLOAT_CRITICAL_MIN_WASTED_BYTES:
        return "critical"
    if bloat_pct >= attention_pct:
        return "attention"
    return "healthy"


def table_bloat_severity(bloat: Bloat | None) -> str:
    if bloat is None:
        return "unknown"
    return _severity(
        bloat.real_bytes, bloat.bloat_bytes, bloat.bloat_pct, TABLE_BLOAT_PCT_ATTENTION, TABLE_BLOAT_PCT_CRITICAL
    )


def index_bloat_severity(real_bytes, bloat_bytes, bloat_pct) -> str:
    return _severity(real_bytes, bloat_bytes, bloat_pct, INDEX_BLOAT_PCT_ATTENTION, INDEX_BLOAT_PCT_CRITICAL)


def _reliable(reltuples, is_na) -> bool:
    # reltuples is -1 on PostgreSQL 14+ for a table never vacuumed or
    # analyzed: no row count, no estimate.
    return not is_na and reltuples is not None and reltuples >= 0


def _fetch_guarded(cur, sql: str, params: list, what: str) -> list[tuple]:
    """Runs one estimate query inside a savepoint. The Dashboard and Table
    Health run it on the same connection as their other checks, so a
    failure here (an unexpected catalog quirk on some server version) must
    cost only the bloat numbers — "unknown" — not the whole screen."""
    try:
        with cur.connection.transaction():
            cur.execute(sql, params)
            return cur.fetchall()
    except psycopg.Error as exc:
        _problems.problem(("bloat-estimate", what), "%s bloat estimate failed: %s", what, first_line(exc))
        return []


def fetch_table_bloat(cur, allowed_schemas: list[str] | None = None) -> dict[tuple[str, str], Bloat]:
    """(schema, table) -> estimated Bloat, only for tables the estimate can
    be trusted for (statistics present for every column, a row count)."""
    rows = _fetch_guarded(
        cur,
        TABLE_BLOAT_SQL.format(schema_filter=schema_filter_sql("ns.nspname", allowed_schemas)),
        schema_filter_params(allowed_schemas),
        "table",
    )
    result = {}
    for schema, table, reltuples, real_bytes, bloat_bytes, bloat_pct, is_na in rows:
        if _reliable(reltuples, is_na):
            result[(schema, table)] = Bloat(int(real_bytes), int(bloat_bytes), float(bloat_pct), "estimate")
    return result


_cache: dict[uuid.UUID, tuple[float, tuple, dict]] = {}
_cache_lock = threading.Lock()


def get_table_bloat(cur, target_id: uuid.UUID, allowed_schemas: list[str] | None = None) -> dict:
    """fetch_table_bloat, cached per target for CACHE_TTL_SECONDS — the
    Dashboard and the Table Health list both poll."""
    key = tuple(sorted(allowed_schemas or []))
    now = time.monotonic()
    with _cache_lock:
        cached = _cache.get(target_id)
        if cached and cached[1] == key and now - cached[0] < CACHE_TTL_SECONDS:
            return cached[2]
    result = fetch_table_bloat(cur, allowed_schemas)
    with _cache_lock:
        _cache[target_id] = (now, key, result)
    return result


def _pgstattuple_schema(cur) -> str | None:
    cur.execute(PGSTATTUPLE_SCHEMA_QUERY)
    row = cur.fetchone()
    return row[0] if row else None


def fetch_single_table_bloat(cur, schema_name: str, table_name: str) -> Bloat | None:
    """One table, as exactly as available: pgstattuple_approx() when the
    extension is installed, the role may run it and the table isn't huge;
    otherwise the statistics estimate. None when neither works.

    pgstattuple_approx counts the heap only (not TOAST). Free space up to
    the table's fillfactor reserve is intended, so it isn't counted as
    bloat. Runs inside a savepoint so a permission error doesn't abort the
    caller's transaction."""
    cur.execute(TABLE_OID_QUERY, (schema_name, table_name))
    row = cur.fetchone()
    if row is None:
        return None
    table_oid, approx_bytes, fillfactor = row

    extension_schema = _pgstattuple_schema(cur)
    if extension_schema and (approx_bytes or 0) <= PGSTATTUPLE_MAX_TABLE_BYTES:
        try:
            with cur.connection.transaction():
                cur.execute(
                    f"SELECT table_len, dead_tuple_len, approx_free_space "
                    f"FROM {quote_qualified(extension_schema, 'pgstattuple_approx')}(%s::oid::regclass)",
                    (table_oid,),
                )
                table_len, dead_len, free_space = cur.fetchone()
        except Exception:  # noqa: BLE001 — no privilege / old version: fall back to the estimate
            pass
        else:
            reserve = table_len * (100 - fillfactor) / 100
            wasted = max(0, int(dead_len + free_space - reserve))
            pct = 100.0 * wasted / table_len if table_len else 0.0
            return Bloat(int(table_len), wasted, pct, "pgstattuple")

    return fetch_table_bloat(cur, [schema_name]).get((schema_name, table_name))


def fetch_index_bloat(cur, allowed_schemas: list[str] | None = None) -> list[tuple]:
    """(schema, table, index, real_bytes, bloat_bytes, bloat_pct) for every
    B-tree index the estimate can be trusted for."""
    rows = _fetch_guarded(
        cur,
        INDEX_BLOAT_SQL.format(schema_filter=schema_filter_sql("n.nspname", allowed_schemas)),
        schema_filter_params(allowed_schemas),
        "index",
    )
    return [
        (schema, table, index, int(real_bytes), int(bloat_bytes), float(bloat_pct))
        for schema, table, index, reltuples, real_bytes, bloat_bytes, bloat_pct, is_na in rows
        if _reliable(reltuples, is_na)
    ]


METHOD_LABELS = {"estimate": "estimated from table statistics", "pgstattuple": "measured with pgstattuple"}

TABLE_BLOAT_FIX = (
    "VACUUM won't help here: it makes the space reusable inside the file but doesn't shrink it. To give the "
    "space back, rebuild the table. pg_repack does it online — it holds an ACCESS EXCLUSIVE lock only briefly "
    "at the start and end — but needs the pg_repack extension, a primary key or unique index, and free disk "
    "about the size of the table. VACUUM FULL needs no extension, but holds an ACCESS EXCLUSIVE lock for the "
    "whole rewrite (every read and write on the table waits), so run it only in a maintenance window. "
    "Afterwards look for the cause: frequent updates while a long transaction holds back vacuum (Dashboard → "
    "Vacuum Horizon), or autovacuum running too rarely for this table."
)


def find_table_bloat(schema_name: str, table_name: str, bloat: Bloat | None, category: str) -> list[dict]:
    """A finding when a table's file is mostly empty space. `category` is
    "bloat" on the Dashboard and "table health" in Table Health."""
    severity = table_bloat_severity(bloat)
    if severity not in ("attention", "critical"):
        return []
    return [
        {
            "id": f"table-bloat-{schema_name}-{table_name}",
            "category": category,
            "severity": severity,
            "title": f"Table {schema_name}.{table_name} is {bloat.bloat_pct:.0f}% empty space",
            "summary": (
                f"About {format_bytes(bloat.bloat_bytes)} of its {format_bytes(bloat.real_bytes)} on disk holds no "
                f"live rows ({METHOD_LABELS[bloat.method]}). Every sequential scan and backup still reads that space."
            ),
            "detail": (
                f"real_bytes={bloat.real_bytes} bloat_bytes={bloat.bloat_bytes} "
                f"bloat_pct={bloat.bloat_pct:.1f} method={bloat.method}"
            ),
            "suggested_action": TABLE_BLOAT_FIX,
            "schema_name": schema_name,
            "table_name": table_name,
        }
    ]


def find_bloated_indexes(index_bloat_rows: list[tuple]) -> list[dict]:
    """Index Advisor findings for B-tree indexes that are mostly empty
    pages. The suggested REINDEX INDEX CONCURRENTLY can be run with Apply
    (app/safe_actions.py: nothing to undo, the index is checked afterwards)."""
    findings = []
    for schema, table, index, real_bytes, bloat_bytes, bloat_pct in index_bloat_rows:
        severity = index_bloat_severity(real_bytes, bloat_bytes, bloat_pct)
        if severity not in ("attention", "critical"):
            continue
        findings.append(
            {
                "id": f"index-bloat-{schema}-{index}",
                "category": "index advisor",
                "severity": severity,
                "title": f"Index {index} on {table} is {bloat_pct:.0f}% empty space",
                "summary": (
                    f"About {format_bytes(bloat_bytes)} of its {format_bytes(real_bytes)} is free space left by "
                    "deleted and updated rows (estimated from table statistics). A bloated index costs memory and "
                    "I/O on every scan that uses it."
                ),
                "detail": f"real_bytes={real_bytes} bloat_bytes={bloat_bytes} bloat_pct={bloat_pct:.1f} method=estimate",
                "suggested_action": (
                    "Rebuild it with REINDEX INDEX CONCURRENTLY (PostgreSQL 12+): reads and writes carry on (it "
                    "takes a SHARE UPDATE EXCLUSIVE lock), it needs free disk about the size of the index, and it "
                    "can't run inside a transaction block. If it's interrupted it leaves an INVALID copy named "
                    "…_ccnew behind — drop that before trying again. On older versions, CREATE INDEX CONCURRENTLY a "
                    "copy and drop the old one."
                ),
                "recommended_ddl": f"REINDEX INDEX CONCURRENTLY {quote_qualified(schema, index)};",
                "schema_name": schema,
                "table_name": table,
            }
        )
    return findings
