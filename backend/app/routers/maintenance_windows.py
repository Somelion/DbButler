"""Maintenance windows per target (Sprint 11): planned work during which
finding alerts are not sent (app/alerting.py::maybe_send_alert). Collection,
findings history and the Time Machine carry on as usual, so what happened
during the window can still be looked at afterwards."""

import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException

from app.db.store import store_conn
from app.logging_setup import audit
from app.schemas import MaintenanceWindowCreate, MaintenanceWindowOut, MaintenanceWindowsResponse

router = APIRouter(prefix="/api/targets", tags=["maintenance-windows"])

# Long enough for a weekend upgrade, short enough that a forgotten window
# can't silence alerts for a month.
MAX_WINDOW = timedelta(days=7)
# Ended windows stay listed this long, so "what was muted yesterday" is
# visible; the retention job deletes them much later.
RECENT_ENDED = timedelta(days=7)

_COLUMNS = "id, target_id, starts_at, ends_at, reason, created_at"


def window_error(starts_at: datetime, ends_at: datetime, now: datetime) -> str | None:
    if starts_at.tzinfo is None or ends_at.tzinfo is None:
        return "Start and end need a time zone."
    if ends_at <= starts_at:
        return "The window must end after it starts."
    if ends_at <= now:
        return "The window has already ended."
    if ends_at - starts_at > MAX_WINDOW:
        return "A maintenance window can be at most 7 days long."
    return None


def is_active(starts_at: datetime, ends_at: datetime, now: datetime) -> bool:
    return starts_at <= now < ends_at


def _row_to_window(row, now: datetime) -> MaintenanceWindowOut:
    return MaintenanceWindowOut(
        id=row[0],
        target_id=row[1],
        starts_at=row[2],
        ends_at=row[3],
        reason=row[4],
        created_at=row[5],
        active=is_active(row[2], row[3], now),
    )


@router.get("/{target_id}/maintenance-windows", response_model=MaintenanceWindowsResponse)
def list_maintenance_windows(target_id: uuid.UUID):
    now = datetime.now(timezone.utc)
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT {_COLUMNS} FROM maintenance_windows WHERE target_id = %s AND ends_at > %s ORDER BY starts_at",
            (target_id, now - RECENT_ENDED),
        )
        windows = [_row_to_window(row, now) for row in cur.fetchall()]
    return MaintenanceWindowsResponse(windows=windows, active=any(w.active for w in windows))


@router.post("/{target_id}/maintenance-windows", response_model=MaintenanceWindowOut, status_code=201)
def create_maintenance_window(target_id: uuid.UUID, payload: MaintenanceWindowCreate):
    now = datetime.now(timezone.utc)
    error = window_error(payload.starts_at, payload.ends_at, now)
    if error:
        raise HTTPException(status_code=400, detail=error)
    reason = (payload.reason or "").strip() or None
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT 1 FROM targets WHERE id = %s", (target_id,))
        if cur.fetchone() is None:
            raise HTTPException(status_code=404, detail="Target not found")
        cur.execute(
            f"""
            INSERT INTO maintenance_windows (target_id, starts_at, ends_at, reason)
            VALUES (%s, %s, %s, %s)
            RETURNING {_COLUMNS}
            """,
            (target_id, payload.starts_at, payload.ends_at, reason),
        )
        row = cur.fetchone()
        conn.commit()
    audit("plan maintenance window", target_id, f"{payload.starts_at:%Y-%m-%d %H:%M} – {payload.ends_at:%Y-%m-%d %H:%M}")
    return _row_to_window(row, now)


@router.delete("/{target_id}/maintenance-windows/{window_id}", status_code=204)
def delete_maintenance_window(target_id: uuid.UUID, window_id: uuid.UUID):
    """Removes a window; deleting an open one ends the mute right away."""
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM maintenance_windows WHERE target_id = %s AND id = %s", (target_id, window_id))
        conn.commit()
    audit("remove maintenance window", target_id)
