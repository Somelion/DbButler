"""Standing warnings a person can put off for a few days (UX3).

The superuser warning ("DbButler logs in to this database as a
superuser") is true until someone changes the login, so the UI shows it as
a small badge in the header rather than a banner on every screen. Each user
can choose "Remind me in 7 days" per connection: stored here, per user, in
notice_snoozes, and written to the audit log so the choice is visible to
admins. Any role may do it — it changes only what that person sees."""

import uuid
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, HTTPException

from app.auth import current_actor, requires_role
from app.db.store import store_conn
from app.logging_setup import audit
from app.schemas import NoticeSnoozeIn, NoticeSnoozeOut, NoticeSnoozesResponse

router = APIRouter(prefix="/api", tags=["notices"])

Notice = Literal["superuser"]

LIST_SQL = """
    SELECT target_id, notice, until FROM notice_snoozes
    WHERE user_id = %(user_id)s AND until > now()
    ORDER BY target_id, notice
"""

UPSERT_SQL = """
    INSERT INTO notice_snoozes (user_id, target_id, notice, until)
    VALUES (%(user_id)s, %(target_id)s, %(notice)s, %(until)s)
    ON CONFLICT (user_id, target_id, notice) DO UPDATE SET until = EXCLUDED.until, created_at = now()
"""

DELETE_SQL = """
    DELETE FROM notice_snoozes
    WHERE user_id = %(user_id)s AND target_id = %(target_id)s AND notice = %(notice)s
"""


def _user_id() -> uuid.UUID:
    """Snoozes belong to a person. The shared API token has no user to
    remember them for."""
    actor = current_actor()
    if actor is None or actor.user_id is None:
        raise HTTPException(status_code=400, detail="Only a logged-in user can put off a warning.")
    return actor.user_id


@router.get("/notices/snoozes", response_model=NoticeSnoozesResponse)
def list_snoozes():
    """The current user's warnings that are still put off."""
    actor = current_actor()
    if actor is None or actor.user_id is None:
        return NoticeSnoozesResponse(snoozes=[])
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(LIST_SQL, {"user_id": actor.user_id})
        rows = cur.fetchall()
    return NoticeSnoozesResponse(
        snoozes=[NoticeSnoozeOut(target_id=row[0], notice=row[1], until=row[2]) for row in rows]
    )


@router.put("/targets/{target_id}/notices/{notice}/snooze", response_model=NoticeSnoozeOut)
@requires_role("viewer")
def snooze_notice(target_id: uuid.UUID, notice: Notice, body: NoticeSnoozeIn | None = None):
    days = (body or NoticeSnoozeIn()).days
    user_id = _user_id()
    until = datetime.now(timezone.utc) + timedelta(days=days)
    try:
        with store_conn() as conn, conn.cursor() as cur:
            cur.execute(UPSERT_SQL, {"user_id": user_id, "target_id": target_id, "notice": notice, "until": until})
            conn.commit()
    except Exception as exc:
        audit("snooze warning", target_id, f"{notice} for {days} days", exc)
        raise
    audit("snooze warning", target_id, f"{notice} for {days} days")
    return NoticeSnoozeOut(target_id=target_id, notice=notice, until=until)


@router.delete("/targets/{target_id}/notices/{notice}/snooze", status_code=204)
@requires_role("viewer")
def unsnooze_notice(target_id: uuid.UUID, notice: Notice):
    user_id = _user_id()
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(DELETE_SQL, {"user_id": user_id, "target_id": target_id, "notice": notice})
        conn.commit()
    audit("show warning again", target_id, notice)
