"""Sprint 14: a target's host metrics source (an on-prem node_exporter or
Prometheus — app/host_metrics.py) and the Trends data built on it and on
the Postgres I/O counters (app/io_stats.py).

The source is DbButler's own configuration, not a change to the monitored
database, so read-only mode doesn't apply. Its optional token is stored
encrypted and never returned; like the AI key (routers/ai_settings.py) it is
cleared when the URL changes, so whoever can edit the URL can't have the
saved token sent to a server of their choosing.
"""

import time
import uuid

from fastapi import APIRouter, HTTPException

from app.auth import requires_role
from app.crypto import decrypt, encrypt
from app.db.store import store_conn
from app.forecasting import fit_linear_trend
from app.host_metrics import (
    HostSourceError,
    choose_filesystem,
    describe_reading,
    fetch_samples,
    reading_from_samples,
    validate_source,
)
from app.logging_setup import audit
from app.schemas import (
    HostSourceOut,
    HostSourceTestResult,
    HostSourceUpdate,
    HostTrendsResponse,
    IoPanel,
    IoTrendsResponse,
    NamedSeries,
    TrendForecast,
    TrendPoint,
    TrendSeries,
)
from app.target_conn import connect_to_target

router = APIRouter(prefix="/api/targets", tags=["host-metrics"])

_COLUMNS = (
    "target_id, kind, url, instance, mountpoint, encrypted_token, last_test_ok, last_test_at, "
    "last_test_message, created_at"
)

MAX_HOURS = 24 * 90


def _row_to_out(row) -> HostSourceOut:
    target_id, kind, url, instance, mountpoint, encrypted_token, ok, at, message, created_at = row
    return HostSourceOut(
        target_id=target_id,
        kind=kind,
        url=url,
        instance=instance,
        mountpoint=mountpoint,
        has_token=bool(encrypted_token),
        last_test_ok=ok,
        last_test_at=at,
        last_test_message=message,
        created_at=created_at,
    )


def _clean(payload: HostSourceUpdate) -> tuple[str, str | None, str | None]:
    try:
        url = validate_source(payload.kind, payload.url, payload.instance)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    instance = ((payload.instance or "").strip() or None) if payload.kind == "prometheus" else None
    mountpoint = (payload.mountpoint or "").strip() or None
    if mountpoint and not mountpoint.startswith("/"):
        raise HTTPException(status_code=400, detail="The mountpoint must be an absolute path, e.g. /var/lib/postgresql.")
    return url, instance, mountpoint


def _data_directory(target_id: uuid.UUID) -> str | None:
    try:
        with connect_to_target(target_id) as conn, conn.cursor() as cur:
            cur.execute("SHOW data_directory")
            return cur.fetchone()[0]
    except Exception:  # noqa: BLE001 — not readable by this role, or the target is down: fall back to "/"
        return None


def _test(target_id: uuid.UUID, kind: str, url: str, instance: str | None, mountpoint: str | None, token: str | None):
    try:
        reading = reading_from_samples(fetch_samples(kind, url, instance, token), time.time())
    except HostSourceError as exc:
        return HostSourceTestResult(ok=False, message=str(exc))
    filesystem = choose_filesystem(reading.filesystems, mountpoint, None if mountpoint else _data_directory(target_id))
    if filesystem is None and mountpoint:
        return HostSourceTestResult(
            ok=False,
            summary=describe_reading(reading, None),
            message=f"The source doesn't report a filesystem mounted at {mountpoint}.",
        )
    return HostSourceTestResult(
        ok=True,
        summary=describe_reading(reading, filesystem),
        mountpoint=filesystem.mountpoint if filesystem else None,
    )


@router.get("/{target_id}/host-source", response_model=HostSourceOut | None)
def get_host_source(target_id: uuid.UUID):
    """null (not 404) when none is configured — the usual state."""
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(f"SELECT {_COLUMNS} FROM host_metric_sources WHERE target_id = %s", (target_id,))
        row = cur.fetchone()
    return _row_to_out(row) if row else None


def _stored_token(target_id: uuid.UUID, url: str) -> str | None:
    """The saved token, only while the URL stays the same."""
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT url, encrypted_token FROM host_metric_sources WHERE target_id = %s", (target_id,))
        row = cur.fetchone()
    if row is None or row[0] != url or not row[1]:
        return None
    try:
        return decrypt(row[1])
    except Exception:  # noqa: BLE001 — a token from an old SECRET_KEY: test without it
        return None


@router.post("/{target_id}/host-source/test", response_model=HostSourceTestResult)
@requires_role("admin")
def test_host_source(target_id: uuid.UUID, payload: HostSourceUpdate):
    """Tests a candidate source without saving it. A blank token means the
    saved one (if the URL is unchanged)."""
    url, instance, mountpoint = _clean(payload)
    token = payload.token if payload.token else _stored_token(target_id, url)
    return _test(target_id, payload.kind, url, instance, mountpoint, token)


@router.put("/{target_id}/host-source", response_model=HostSourceOut)
@requires_role("admin")
def save_host_source(target_id: uuid.UUID, payload: HostSourceUpdate):
    url, instance, mountpoint = _clean(payload)
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT 1 FROM targets WHERE id = %s", (target_id,))
        if cur.fetchone() is None:
            raise HTTPException(status_code=404, detail="Target not found")
        cur.execute("SELECT url, encrypted_token FROM host_metric_sources WHERE target_id = %s", (target_id,))
        current = cur.fetchone()

    if payload.token is not None:
        token = payload.token or None
        encrypted_token = encrypt(token) if token else None
    elif current is not None and current[0] == url:
        encrypted_token = current[1]
        token = _stored_token(target_id, url)
    else:
        encrypted_token, token = None, None

    result = _test(target_id, payload.kind, url, instance, mountpoint, token)
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f"""
            INSERT INTO host_metric_sources
                (target_id, kind, url, instance, mountpoint, encrypted_token,
                 last_test_ok, last_test_at, last_test_message)
            VALUES (%s, %s, %s, %s, %s, %s, %s, now(), %s)
            ON CONFLICT (target_id) DO UPDATE
                SET kind = EXCLUDED.kind, url = EXCLUDED.url, instance = EXCLUDED.instance,
                    mountpoint = EXCLUDED.mountpoint, encrypted_token = EXCLUDED.encrypted_token,
                    last_test_ok = EXCLUDED.last_test_ok, last_test_at = now(),
                    last_test_message = EXCLUDED.last_test_message, updated_at = now()
            RETURNING {_COLUMNS}
            """,
            (target_id, payload.kind, url, instance, mountpoint, encrypted_token, result.ok, result.message),
        )
        row = cur.fetchone()
        conn.commit()
    audit("save host metrics source", target_id, f"{payload.kind} {url}{f' instance {instance}' if instance else ''}")
    return _row_to_out(row)


@router.delete("/{target_id}/host-source", status_code=204)
@requires_role("admin")
def delete_host_source(target_id: uuid.UUID):
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM host_metric_sources WHERE target_id = %s", (target_id,))
        deleted = cur.rowcount
        conn.commit()
    if deleted:
        audit("remove host metrics source", target_id)


# --- Trends -------------------------------------------------------------------------

# (metric_name, label, unit) for the Trends "Host" card.
HOST_TREND_METRICS = [
    ("host_cpu_busy_pct", "CPU Busy", "%"),
    ("host_cpu_iowait_pct", "CPU Waiting on Disk (iowait)", "%"),
    ("host_memory_available_bytes", "Memory Available", "bytes"),
    ("host_disk_free_bytes", "Disk Free", "bytes"),
    ("host_disk_read_iops", "Disk Reads", "/s"),
    ("host_disk_write_iops", "Disk Writes", "/s"),
]

DISK_FORECAST_MIN_SPAN_HOURS = 24

SERIES_QUERY = """
    SELECT collected_at, value FROM metric_points
    WHERE target_id = %s AND metric_name = %s AND collected_at >= now() - (%s * interval '1 hour')
    ORDER BY collected_at
"""


def disk_free_forecast(points: list[TrendPoint]) -> TrendForecast | None:
    """Days until free space reaches zero, from this series' own trend."""
    trend = fit_linear_trend([(p.ts, p.value) for p in points], min_span_hours=DISK_FORECAST_MIN_SPAN_HOURS)
    if trend is None or trend[0] >= 0:
        return None
    slope, span_days = trend
    return TrendForecast(
        slope_per_day=slope,
        span_days=span_days,
        days_to_threshold=points[-1].value / -slope,
        threshold_label="a full disk",
    )


@router.get("/{target_id}/host-trends", response_model=HostTrendsResponse)
def get_host_trends(target_id: uuid.UUID, hours: int = 24):
    hours = max(1, min(hours, MAX_HOURS))
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT 1 FROM host_metric_sources WHERE target_id = %s", (target_id,))
        configured = cur.fetchone() is not None
        series = []
        for metric_name, label, unit in HOST_TREND_METRICS:
            cur.execute(SERIES_QUERY, (target_id, metric_name, hours))
            points = [TrendPoint(ts=ts, value=value) for ts, value in cur.fetchall()]
            if not points and not configured:
                continue
            forecast = disk_free_forecast(points) if metric_name == "host_disk_free_bytes" and points else None
            series.append(TrendSeries(metric_name=metric_name, label=label, unit=unit, points=points, forecast=forecast))
    return HostTrendsResponse(hours=hours, configured=configured, series=series)


# (panel key, label, unit, metric_name, split by backend type)
IO_PANELS = [
    ("reads", "Reads by Backend Type", "bytes/s", "io_read_bytes_per_second", True),
    ("writes", "Writes by Backend Type", "bytes/s", "io_write_bytes_per_second", True),
    ("wal", "WAL Written", "bytes/s", "wal_bytes_per_second", False),
    ("checkpoint_writes", "Checkpoint Writes", "bytes/s", "checkpoint_write_bytes_per_second", False),
    ("checkpoints", "Checkpoints per Hour", "per hour", "checkpoints_per_hour", False),
    ("read_wait", "Waiting on Reads (busy sessions)", "sessions", "io_read_wait_per_second", False),
]

IO_SERIES_QUERY = """
    SELECT coalesce(labels->>'backend_type', ''), collected_at, value FROM metric_points
    WHERE target_id = %s AND metric_name = %s AND collected_at >= now() - (%s * interval '1 hour')
    ORDER BY 1, collected_at
"""


@router.get("/{target_id}/io-trends", response_model=IoTrendsResponse)
def get_io_trends(target_id: uuid.UUID, hours: int = 24):
    hours = max(1, min(hours, MAX_HOURS))
    panels = []
    per_backend = True
    with store_conn() as conn, conn.cursor() as cur:
        for key, label, unit, metric_name, split in IO_PANELS:
            cur.execute(IO_SERIES_QUERY, (target_id, metric_name, hours))
            by_name: dict[str, list[TrendPoint]] = {}
            for name, ts, value in cur.fetchall():
                by_name.setdefault(name if split else label, []).append(TrendPoint(ts=ts, value=value))
            if split and set(by_name) == {"all backends"}:
                per_backend = False
            panels.append(
                IoPanel(
                    key=key,
                    label=label,
                    unit=unit,
                    series=[NamedSeries(name=name, points=points) for name, points in by_name.items()],
                )
            )
    return IoTrendsResponse(hours=hours, per_backend=per_backend, panels=panels)
