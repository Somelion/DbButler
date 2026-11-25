"""The Audit log screen (Sprint 16): which user ran what action on which
target, with the result and, for a reversible change, its Undo. Rows are
written by app/logging_setup.py::audit."""

import uuid

from fastapi import APIRouter, Query

from app.db.store import store_conn
from app.routers.applied_actions import UNDOABLE_STATUSES
from app.schemas import AuditEntryOut, AuditLogResponse

router = APIRouter(prefix="/api/audit-log", tags=["audit-log"])

MAX_PAGE = 500


@router.get("", response_model=AuditLogResponse)
def list_audit_log(
    limit: int = Query(default=100, ge=1, le=MAX_PAGE),
    before_id: int | None = Query(default=None, ge=1),
    target_id: uuid.UUID | None = None,
    username: str | None = Query(default=None, max_length=64),
    result: str | None = Query(default=None, pattern=r"^(ok|failed|refused)$"),
):
    """Newest first, one page at a time (before_id = the last id seen)."""
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT l.id, l.at, l.username, l.actor_kind, l.target_id, l.target_name, l.action, l.detail,
                   l.result, l.error, l.applied_action_id, a.status, a.rollback_ddl IS NOT NULL
            FROM audit_log l
            LEFT JOIN applied_actions a ON a.id = l.applied_action_id
            WHERE (%(before)s::bigint IS NULL OR l.id < %(before)s)
              AND (%(target)s::uuid IS NULL OR l.target_id = %(target)s)
              AND (%(username)s::text IS NULL OR lower(l.username) = lower(%(username)s))
              AND (%(result)s::text IS NULL OR l.result = %(result)s)
            ORDER BY l.id DESC
            LIMIT %(limit)s
            """,
            {"before": before_id, "target": target_id, "username": username, "result": result, "limit": limit},
        )
        rows = cur.fetchall()
    entries = [
        AuditEntryOut(
            id=row[0],
            at=row[1],
            username=row[2],
            actor_kind=row[3],
            target_id=row[4],
            target_name=row[5],
            action=row[6],
            detail=row[7],
            result=row[8],
            error=row[9],
            applied_action_id=row[10],
            applied_action_status=row[11],
            can_undo=bool(row[11] in UNDOABLE_STATUSES and row[12] and row[4]),
        )
        for row in rows
    ]
    return AuditLogResponse(entries=entries, has_more=len(rows) == limit)
