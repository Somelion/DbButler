import uuid

import psycopg
from fastapi import APIRouter, HTTPException

from app.auth import current_actor
from app.db.store import store_conn
from app.logging_setup import audit
from app.read_only import ensure_writable
from app.safe_actions import ROLLBACK_STATEMENT
from app.schemas import AppliedActionOut, AppliedActionsResponse, MaintenanceResult
from app.sql_ident import split_sql_statements
from app.target_conn import MAINTENANCE_STATEMENT_TIMEOUT_MS, connect_to_target

router = APIRouter(prefix="/api/targets", tags=["applied-actions"])

APPLIED_ACTIONS_LIMIT = 200

_COLUMNS = (
    "id, action, schema_name, table_name, object_name, executed_ddl, rollback_ddl, object_bytes, "
    "source_finding_id, status, error, applied_at, undone_at, applied_by, verified, verify_message, undone_by"
)

# Undo is offered for a DROP that went through ('applied'), and for one the
# backend lost track of half-way ('pending'): if the index still exists the
# CREATE simply fails with "already exists" and nothing changes.
UNDOABLE_STATUSES = ("applied", "pending")

UNDO_LABELS = {
    "drop_index": "undo index drop",
    "create_index": "undo index creation",
    "alter_table": "undo table setting",
}
UNDO_MESSAGES = {
    "drop_index": "Recreated {subject}.",
    "create_index": "Dropped {subject} again.",
    "alter_table": "Put the previous settings of {subject} back.",
}


def _row_to_action(row) -> AppliedActionOut:
    return AppliedActionOut(
        id=row[0],
        action=row[1],
        schema_name=row[2],
        table_name=row[3],
        object_name=row[4],
        executed_ddl=row[5],
        rollback_ddl=row[6],
        object_bytes=row[7],
        source_finding_id=row[8],
        status=row[9],
        error=row[10],
        applied_at=row[11],
        undone_at=row[12],
        applied_by=row[13],
        verified=row[14],
        verify_message=row[15],
        undone_by=row[16],
        can_undo=row[9] in UNDOABLE_STATUSES and bool(row[6]),
    )


@router.get("/{target_id}/applied-actions", response_model=AppliedActionsResponse)
def list_applied_actions(target_id: uuid.UUID):
    """Newest first: every reversible change run from DbButler on this
    target (index DROP and CREATE, table settings), with the saved
    statement that reverses it."""
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT {_COLUMNS} FROM applied_actions WHERE target_id = %s ORDER BY applied_at DESC LIMIT %s",
            (target_id, APPLIED_ACTIONS_LIMIT),
        )
        return AppliedActionsResponse(actions=[_row_to_action(row) for row in cur.fetchall()])


@router.post("/{target_id}/applied-actions/{action_id}/undo", response_model=MaintenanceResult)
def undo_applied_action(target_id: uuid.UUID, action_id: uuid.UUID):
    """Runs a change's saved rollback: recreates a dropped index, drops an
    index DbButler created, or puts a table setting back. The statement is
    read from the store (written by app/safe_actions.py from the target's
    own catalog before the change ran), never taken from the client, and
    must be a single statement of the kinds safe_actions writes. Same
    connection settings as Apply: autocommit, the long maintenance timeout,
    no lock timeout (CONCURRENTLY waits out older transactions by design)."""
    ensure_writable(target_id, "undo change")
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT {_COLUMNS} FROM applied_actions WHERE id = %s AND target_id = %s",
            (action_id, target_id),
        )
        row = cur.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="This change isn't in the history.")
    action = _row_to_action(row)
    if not action.can_undo:
        raise HTTPException(status_code=409, detail="This change can't be undone (already undone, or it never ran).")

    statements = split_sql_statements(action.rollback_ddl or "")
    if len(statements) != 1 or not ROLLBACK_STATEMENT.match(statements[0]):
        raise HTTPException(status_code=400, detail="The saved statement isn't one DbButler runs as an Undo.")

    label = UNDO_LABELS.get(action.action, "undo change")
    subject = f"{action.schema_name}.{action.object_name}"
    try:
        with connect_to_target(
            target_id, autocommit=True, statement_timeout_ms=MAINTENANCE_STATEMENT_TIMEOUT_MS, lock_timeout_ms=0
        ) as conn, conn.cursor() as cur:
            cur.execute(statements[0])
    except psycopg.Error as exc:
        audit(label, target_id, subject, exc, applied_action_id=action_id)
        hint = (
            " If the build was interrupted, PostgreSQL may have left an INVALID index behind — drop it before "
            "trying again."
            if action.action == "drop_index"
            else ""
        )
        raise HTTPException(status_code=502, detail=f"Could not undo this change: {exc}{hint}") from exc

    actor = current_actor()
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE applied_actions SET status = 'undone', undone_at = now(), undone_by = %s WHERE id = %s",
            (actor.username if actor else "system", action_id),
        )
        if action.action == "drop_index":
            # A recreated index that Index Testing was tracking is live again.
            cur.execute(
                "UPDATE tracked_indexes SET dropped_at = NULL "
                "WHERE target_id = %s AND schema_name = %s AND index_name = %s",
                (target_id, action.schema_name, action.object_name),
            )
        elif action.action == "create_index":
            cur.execute(
                "UPDATE tracked_indexes SET dropped_at = now() "
                "WHERE target_id = %s AND schema_name = %s AND index_name = %s AND dropped_at IS NULL",
                (target_id, action.schema_name, action.object_name),
            )
        conn.commit()
    audit(label, target_id, subject, applied_action_id=action_id)
    return MaintenanceResult(ok=True, message=UNDO_MESSAGES.get(action.action, "Undone: {subject}.").format(subject=subject))
