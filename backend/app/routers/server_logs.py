"""Sprint 15: a target's server log — where it's read from (a mounted log
directory or pg_read_file, app/log_reader.py), a one-off upload, and the
slow-query plans found in it for the per-query page. Parsing and masking
are app/server_logs.py's; only masked events are stored.

The log source is DbButler's own configuration, not a change to the
monitored database, so read-only mode doesn't apply.
"""

import uuid
import zlib
from collections import Counter

import psycopg
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool

from app.auth import requires_role
from app.config import settings
from app.db.store import store_conn
from app.log_reader import (
    LogSourceError,
    insert_events,
    read_directory,
    read_via_sql,
    resolve_log_directory,
    target_log_timezone,
    zone_from_name,
)
from app.logging_setup import audit
from app.schemas import (
    LogPlan,
    LogPlansResponse,
    LogSourceOut,
    LogSourceTestResult,
    LogSourceUpdate,
    LogUploadResult,
)
from app.server_logs import FORMATS, complete_prefix_length, detect_format, parse_log, query_shape
from app.target_conn import connect_to_target

router = APIRouter(prefix="/api/targets", tags=["server-logs"])

KINDS = ("directory", "pg_read_file")
_COLUMNS = "target_id, kind, format, path, cursor_file, last_read_ok, last_read_at, last_read_message, created_at"
MAX_LOG_PLANS = 20


def _row_to_out(row) -> LogSourceOut:
    target_id, kind, fmt, path, cursor_file, ok, at, message, created_at = row
    return LogSourceOut(
        target_id=target_id,
        kind=kind,
        format=fmt,
        path=path,
        cursor_file=cursor_file,
        last_read_ok=ok,
        last_read_at=at,
        last_read_message=message,
        created_at=created_at,
    )


def _clean(payload: LogSourceUpdate) -> str | None:
    if payload.kind not in KINDS:
        raise HTTPException(status_code=400, detail="kind must be 'directory' or 'pg_read_file'.")
    if payload.format not in FORMATS:
        raise HTTPException(
            status_code=400, detail="format must be 'csvlog' or 'jsonlog' — stderr logs have no fixed format."
        )
    if payload.kind == "pg_read_file":
        return None
    try:
        return resolve_log_directory((payload.path or "").strip(), settings.server_log_root)
    except LogSourceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _describe(chunk, events: int, fmt: str) -> str:
    size_mb = len(chunk.data) / 1024**2
    return f"{chunk.file or 'current log'}: {events} event{'s' if events != 1 else ''} in the last {size_mb:.1f} MB ({fmt})"


def _test(target_id: uuid.UUID, kind: str, fmt: str, path: str | None) -> LogSourceTestResult:
    """Reads the tail of the log (as a first read would) without storing
    anything or moving a cursor."""
    try:
        if kind == "directory":
            chunk = read_directory(path, fmt, None, None)
            zone, _name = timezone_for_target(target_id)
        else:
            with connect_to_target(target_id) as conn, conn.cursor() as cur:
                chunk = read_via_sql(cur, fmt, None, None)
                zone, _name = target_log_timezone(cur)
    except LogSourceError as exc:
        return LogSourceTestResult(ok=False, message=str(exc))
    except psycopg.Error as exc:
        return LogSourceTestResult(ok=False, message=f"Couldn't read the log over SQL: {exc}")
    result = parse_log(chunk.data, fmt, zone)
    if result.records == 0 and chunk.data:
        return LogSourceTestResult(
            ok=False, message=f"The file doesn't look like {fmt} — check the format matches log_destination."
        )
    return LogSourceTestResult(ok=True, summary=_describe(chunk, len(result.events), fmt))


def timezone_for_target(target_id: uuid.UUID):
    """The target's log_timezone, or UTC when it can't be asked."""
    try:
        with connect_to_target(target_id) as conn, conn.cursor() as cur:
            return target_log_timezone(cur)
    except Exception:  # noqa: BLE001 — unreachable: timestamps with an offset are still exact
        return zone_from_name(None)


@router.get("/{target_id}/log-source", response_model=LogSourceOut | None)
def get_log_source(target_id: uuid.UUID):
    """null (not 404) when none is configured."""
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(f"SELECT {_COLUMNS} FROM log_sources WHERE target_id = %s", (target_id,))
        row = cur.fetchone()
    return _row_to_out(row) if row else None


@router.post("/{target_id}/log-source/test", response_model=LogSourceTestResult)
@requires_role("admin")
def test_log_source(target_id: uuid.UUID, payload: LogSourceUpdate):
    path = _clean(payload)
    return _test(target_id, payload.kind, payload.format, path)


@router.put("/{target_id}/log-source", response_model=LogSourceOut)
@requires_role("admin")
def save_log_source(target_id: uuid.UUID, payload: LogSourceUpdate):
    """Saving starts reading afresh (the cursor is reset whenever kind,
    format or path change)."""
    path = _clean(payload)
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT 1 FROM targets WHERE id = %s", (target_id,))
        if cur.fetchone() is None:
            raise HTTPException(status_code=404, detail="Target not found")
    result = _test(target_id, payload.kind, payload.format, path)
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f"""
            INSERT INTO log_sources (target_id, kind, format, path, last_read_ok, last_read_at, last_read_message)
            VALUES (%s, %s, %s, %s, %s, now(), %s)
            ON CONFLICT (target_id) DO UPDATE
                SET cursor_file = CASE WHEN (log_sources.kind, log_sources.format, log_sources.path)
                                       IS NOT DISTINCT FROM (EXCLUDED.kind, EXCLUDED.format, EXCLUDED.path)
                                  THEN log_sources.cursor_file END,
                    cursor_offset = CASE WHEN (log_sources.kind, log_sources.format, log_sources.path)
                                         IS NOT DISTINCT FROM (EXCLUDED.kind, EXCLUDED.format, EXCLUDED.path)
                                    THEN log_sources.cursor_offset END,
                    kind = EXCLUDED.kind, format = EXCLUDED.format, path = EXCLUDED.path,
                    last_read_ok = EXCLUDED.last_read_ok, last_read_at = now(),
                    last_read_message = EXCLUDED.last_read_message, updated_at = now()
            RETURNING {_COLUMNS}
            """,
            (target_id, payload.kind, payload.format, path, result.ok, result.message),
        )
        row = cur.fetchone()
        conn.commit()
    audit("save server log source", target_id, f"{payload.kind} {payload.format}{f' {path}' if path else ''}")
    return _row_to_out(row)


@router.delete("/{target_id}/log-source", status_code=204)
@requires_role("admin")
def delete_log_source(target_id: uuid.UUID):
    """Stops reading; events already stored stay until retention removes them."""
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM log_sources WHERE target_id = %s", (target_id,))
        deleted = cur.rowcount
        conn.commit()
    if deleted:
        audit("remove server log source", target_id)


# --- Upload ---------------------------------------------------------------------------


def _gunzip_capped(data: bytes, limit: int) -> bytes:
    """A gzip file's content, refusing to unpack past `limit` bytes (a
    small file can unpack to gigabytes)."""
    inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        out = inflater.decompress(data, limit + 1)
    except zlib.error as exc:
        raise HTTPException(status_code=400, detail=f"The gzip file can't be unpacked: {exc}") from exc
    if len(out) > limit:
        raise HTTPException(status_code=413, detail=f"The unpacked log is larger than {limit // 1024**2} MB.")
    return out


def _ingest_upload(target_id: uuid.UUID, data: bytes, zone_name: str | None) -> LogUploadResult:
    limit = settings.max_log_upload_mb * 1024**2
    if data[:2] == b"\x1f\x8b":
        data = _gunzip_capped(data, limit)
    fmt = detect_format(data)
    if fmt is None:
        raise HTTPException(
            status_code=400,
            detail=(
                "This doesn't look like a csvlog or jsonlog file. stderr logs can't be read (their line prefix "
                "varies); set log_destination to csvlog or jsonlog."
            ),
        )
    # A file cut off mid-record (copied while the server wrote it) still
    # gives everything before the cut; a final record without its newline
    # counts as complete.
    if not data.endswith(b"\n"):
        data += b"\n"
    data = data[: complete_prefix_length(data, fmt)]
    zone, used_name = zone_from_name(zone_name) if zone_name else timezone_for_target(target_id)
    result = parse_log(data, fmt, zone)
    if result.records == 0:
        raise HTTPException(status_code=400, detail=f"No {fmt} records could be read from this file.")
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT 1 FROM targets WHERE id = %s", (target_id,))
        if cur.fetchone() is None:
            raise HTTPException(status_code=404, detail="Target not found")
        new_events = insert_events(cur, target_id, result.events, "upload")
        conn.commit()
    times = [event.occurred_at for event in result.events]
    return LogUploadResult(
        format=fmt,
        records=result.records,
        unreadable=result.unreadable,
        events=len(result.events),
        new_events=new_events,
        by_kind=dict(Counter(event.kind for event in result.events)),
        first_at=min(times) if times else None,
        last_at=max(times) if times else None,
        timezone=used_name,
    )


@router.post("/{target_id}/server-logs/upload", response_model=LogUploadResult)
async def upload_server_log(
    target_id: uuid.UUID,
    request: Request,
    timezone_name: str | None = Query(None, alias="timezone", max_length=64),
):
    """A csvlog or jsonlog file (optionally gzipped) as the raw request
    body. Its events are parsed, masked and stored like the reader's; the
    file itself is never kept. timezone: the zone for timestamps written
    without an offset (default: the target's log_timezone, else UTC)."""
    limit = settings.max_log_upload_mb * 1024**2
    chunks = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise HTTPException(status_code=413, detail=f"The file is larger than {settings.max_log_upload_mb} MB.")
        chunks.append(chunk)
    data = b"".join(chunks)
    if not data.strip():
        raise HTTPException(status_code=400, detail="The file is empty.")
    result = await run_in_threadpool(_ingest_upload, target_id, data, timezone_name)
    audit("upload server log", target_id, f"{result.format} {total} bytes, {result.new_events} new events")
    return result


# --- Slow-query plans for the per-query page -------------------------------------------

LOG_PLANS_SQL = """
    SELECT id, occurred_at, detail, queryid
    FROM log_events
    WHERE target_id = %(target_id)s AND kind = 'slow_query'
      AND (queryid = %(queryid)s OR (%(shape)s::text IS NOT NULL AND query_shape = %(shape)s))
    ORDER BY occurred_at DESC
    LIMIT %(limit)s
"""


@router.get("/{target_id}/server-logs/plans", response_model=LogPlansResponse)
def get_log_plans(target_id: uuid.UUID, queryid: int = Query(...)):
    """Slow statements from the server log that belong to one
    pg_stat_statements entry: by the log's query_id (compute_query_id on),
    else by the statement's shape against the tracked query text."""
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT query_text FROM tracked_queries WHERE target_id = %s AND queryid = %s LIMIT 1",
            (target_id, queryid),
        )
        row = cur.fetchone()
        shape = query_shape(row[0]) if row else None
        cur.execute(LOG_PLANS_SQL, {"target_id": target_id, "queryid": queryid, "shape": shape, "limit": MAX_LOG_PLANS})
        rows = cur.fetchall()
        cur.execute(
            "SELECT EXISTS (SELECT 1 FROM log_sources WHERE target_id = %s) "
            "OR EXISTS (SELECT 1 FROM log_events WHERE target_id = %s)",
            (target_id, target_id),
        )
        has_source = cur.fetchone()[0]
    plans = [
        LogPlan(
            id=event_id,
            at=at,
            duration_ms=(detail or {}).get("duration_ms"),
            query=(detail or {}).get("query"),
            plan=(detail or {}).get("plan"),
            plan_format=(detail or {}).get("plan_format"),
            matched_by="queryid" if event_queryid == queryid else "shape",
        )
        for event_id, at, detail, event_queryid in rows
    ]
    return LogPlansResponse(has_source=has_source, plans=plans)
