"""Per-target read-only mode (targets.read_only, migration 009).

Every endpoint that changes something on a monitored database calls
ensure_writable() before it opens a target connection: Index Advisor /
Table Health Apply, Index Testing Drop, Undo of a dropped index, VACUUM,
ANALYZE (single table or whole schema), stats resets, and cancelling or
terminating a session. The UI hides those buttons for a read-only target,
but the refusal here is what actually enforces it — a direct API call gets
the same 403.

Not covered on purpose: EXPLAIN ANALYZE (query_guard.py already limits it
to a single SELECT in a read-only transaction) and What-if (HypoPG
hypothetical indexes exist only in DbButler's own session).
"""

import uuid

from fastapi import HTTPException

from app.db.store import store_conn
from app.logging_setup import audit

READ_ONLY_MESSAGE = (
    "This connection is in read-only mode, so DbButler won't change anything on it. "
    "Turn read-only mode off on the Connections screen to allow this action."
)


def is_read_only(target_id: uuid.UUID) -> bool:
    """Raises 404 for an unknown target, like connect_to_target does."""
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT read_only FROM targets WHERE id = %s", (target_id,))
        row = cur.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Target not found")
    return bool(row[0])


def ensure_writable(target_id: uuid.UUID, action: str) -> None:
    """403 (and an audit line) when the target is read-only. `action` is the
    same short label the endpoint uses for its own audit line."""
    if is_read_only(target_id):
        audit(action, target_id, error="refused: connection is in read-only mode")
        raise HTTPException(status_code=403, detail=READ_ONLY_MESSAGE)
