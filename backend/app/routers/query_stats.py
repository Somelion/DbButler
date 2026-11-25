import uuid

import psycopg
from fastapi import APIRouter, HTTPException

from app.db.store import store_conn
from app.pg_stat_statements import (
    TOP_QUERY_COLUMN_NAMES,
    available_columns,
    build_query_detail_sql,
    build_top_queries_sql,
    combined_stddev,
    is_enabled,
    unavailable_message,
)
from app.schemas import QueryDetailPoint, QueryDetailResponse, QueryStat, QueryStatsResponse
from app.target_conn import connect_to_target

router = APIRouter(prefix="/api/targets", tags=["query-stats"])

_INTEGER_FIELDS = {
    "shared_blks_hit",
    "shared_blks_read",
    "local_blks_hit",
    "local_blks_read",
    "temp_blks_read",
    "temp_blks_written",
    "wal_bytes",
}


def query_stat_from_row(row) -> QueryStat:
    """One build_top_queries_sql row -> QueryStat. The deeper columns come
    back as float8 (NULL-safe for every extension version); counts are
    turned back into integers here."""
    values = dict(zip(TOP_QUERY_COLUMN_NAMES, row, strict=True))
    for name in _INTEGER_FIELDS:
        if values[name] is not None:
            values[name] = int(values[name])
    if values["queryid"] is not None:
        values["queryid"] = str(values["queryid"])
    return QueryStat(**values)


def _block_size(cur) -> int | None:
    cur.execute("SHOW block_size")
    row = cur.fetchone()
    return int(row[0]) if row else None


@router.get("/{target_id}/query-stats", response_model=QueryStatsResponse)
def get_query_stats(target_id: uuid.UUID, limit: int = 20):
    limit = max(1, min(limit, 500))
    try:
        with connect_to_target(target_id) as conn, conn.cursor() as cur:
            if not is_enabled(cur):
                return QueryStatsResponse(enabled=False, queries=[], message=unavailable_message(cur))

            cur.execute(build_top_queries_sql(available_columns(cur)), (limit,))
            rows = cur.fetchall()
            block_size = _block_size(cur)
    except psycopg.Error as exc:
        raise HTTPException(status_code=502, detail=f"Could not reach target: {exc}") from exc

    return QueryStatsResponse(enabled=True, queries=[query_stat_from_row(row) for row in rows], block_size=block_size)


def live_detail_from_row(queryid: int, row) -> QueryStat:
    """build_query_detail_sql's summed row -> QueryStat for one queryid."""
    (
        query,
        calls,
        total_ms,
        rows,
        sumsq,
        min_ms,
        max_ms,
        plan_ms,
        shared_hit,
        shared_read,
        local_hit,
        local_read,
        temp_read,
        temp_written,
        wal_bytes,
        blk_read_ms,
        database_total_ms,
    ) = row
    calls = calls or 0
    total_ms = total_ms or 0.0

    def as_int(value):
        return int(value) if value is not None else None

    return QueryStat(
        queryid=str(queryid),
        query=query,
        calls=calls,
        total_exec_ms=total_ms,
        mean_exec_ms=total_ms / calls if calls else 0.0,
        rows=rows or 0,
        stddev_exec_ms=combined_stddev(calls, total_ms, sumsq),
        min_exec_ms=min_ms,
        max_exec_ms=max_ms,
        total_plan_ms=plan_ms,
        shared_blks_hit=as_int(shared_hit),
        shared_blks_read=as_int(shared_read),
        local_blks_hit=as_int(local_hit),
        local_blks_read=as_int(local_read),
        temp_blks_read=as_int(temp_read),
        temp_blks_written=as_int(temp_written),
        wal_bytes=as_int(wal_bytes),
        blk_read_ms=blk_read_ms,
        db_time_pct=100.0 * total_ms / database_total_ms if database_total_ms else None,
    )


@router.get("/{target_id}/query-stats/{queryid}", response_model=QueryDetailResponse)
def get_query_detail(target_id: uuid.UUID, queryid: int, hours: int = 24 * 7):
    """One statement (Sprint 13): its live totals, tail latency and I/O
    from pg_stat_statements, plus its Query History intervals from the
    store. Either half may be empty — a statement outside Query History's
    top 50 has no history, and one evicted from pg_stat_statements has no
    live row — and the page says which."""
    hours = max(1, min(hours, 24 * 30))

    live = None
    block_size = None
    message = None
    enabled = False
    try:
        with connect_to_target(target_id) as conn, conn.cursor() as cur:
            enabled = is_enabled(cur)
            if enabled:
                cur.execute(build_query_detail_sql(available_columns(cur)), {"queryid": queryid})
                row = cur.fetchone()
                if row is not None:
                    live = live_detail_from_row(queryid, row)
                block_size = _block_size(cur)
            else:
                message = unavailable_message(cur)
    except psycopg.Error as exc:
        raise HTTPException(status_code=502, detail=f"Could not reach target: {exc}") from exc

    with store_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT id FROM tracked_queries WHERE target_id = %s AND queryid = %s", (target_id, queryid))
        tracked = cur.fetchone()
        points: list[QueryDetailPoint] = []
        if tracked:
            cur.execute(
                """
                SELECT collected_at, calls, mean_exec_ms, stddev_exec_ms, mean_plan_ms, rows,
                       shared_blks_hit, shared_blks_read, temp_blks_written
                FROM query_stat_snapshots
                WHERE tracked_query_id = %s AND collected_at >= now() - (%s * interval '1 hour')
                ORDER BY collected_at
                """,
                (tracked[0], hours),
            )
            points = [
                QueryDetailPoint(
                    ts=ts,
                    calls=calls,
                    mean_exec_ms=mean,
                    stddev_exec_ms=stddev,
                    mean_plan_ms=plan,
                    rows=rows,
                    shared_blks_hit=hit,
                    shared_blks_read=read,
                    temp_blks_written=temp,
                )
                for ts, calls, mean, stddev, plan, rows, hit, read, temp in cur.fetchall()
            ]

    return QueryDetailResponse(
        queryid=str(queryid),
        enabled=enabled,
        message=message,
        live=live,
        block_size=block_size,
        tracked=tracked is not None,
        hours=hours,
        points=points,
    )
