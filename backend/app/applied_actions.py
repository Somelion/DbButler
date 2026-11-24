"""Reversible changes DbButler runs on a target (Sprint 9, migration 009).

Today that is one action: DROP INDEX CONCURRENTLY, from Index Advisor's
Apply and Index Testing's Drop. Before the DROP runs, the index's own
definition (pg_get_indexdef) is read from the target and saved to
applied_actions as a CREATE INDEX CONCURRENTLY statement. If saving fails,
the DROP doesn't run at all: an index is never dropped without a way back.

routers/applied_actions.py lists the saved rows and runs the Undo.
"""

import logging
import uuid

import psycopg

from app.db.store import store_conn
from app.logging_setup import first_line
from app.sql_ident import concurrent_rollback_ddl

logger = logging.getLogger(__name__)

ACTION_DROP_INDEX = "drop_index"

INDEX_DEFINITION_QUERY = """
    SELECT t.relname, pg_get_indexdef(c.oid), pg_relation_size(c.oid)
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    JOIN pg_index i ON i.indexrelid = c.oid
    JOIN pg_class t ON t.oid = i.indrelid
    WHERE n.nspname = %s AND c.relname = %s AND c.relkind IN ('i', 'I')
"""


def _record_pending(
    target_id: uuid.UUID,
    schema_name: str,
    table_name: str | None,
    index_name: str,
    executed_ddl: str,
    rollback_ddl: str | None,
    object_bytes: int | None,
    source_finding_id: str | None,
) -> uuid.UUID:
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO applied_actions
                (target_id, action, schema_name, table_name, object_name, executed_ddl, rollback_ddl,
                 object_bytes, source_finding_id, status)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending')
            RETURNING id
            """,
            (
                target_id,
                ACTION_DROP_INDEX,
                schema_name,
                table_name,
                index_name,
                executed_ddl,
                rollback_ddl,
                object_bytes,
                source_finding_id,
            ),
        )
        action_id = cur.fetchone()[0]
        conn.commit()
    return action_id


def _set_status(action_id: uuid.UUID, status: str, error: str | None = None) -> None:
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute("UPDATE applied_actions SET status = %s, error = %s WHERE id = %s", (status, error, action_id))
        conn.commit()


def drop_index_with_rollback(
    target_cur,
    target_id: uuid.UUID,
    schema_name: str,
    index_name: str,
    drop_statement: str,
    source_finding_id: str | None = None,
) -> str | None:
    """Saves the index's definition, then runs drop_statement on target_cur
    (an autocommit connection — DROP INDEX CONCURRENTLY refuses to run in a
    transaction block). Returns the table name, or None when the index
    wasn't found (the DROP still runs, and fails with PostgreSQL's own
    "does not exist" message). A store failure while saving raises before
    anything is dropped."""
    target_cur.execute(INDEX_DEFINITION_QUERY, (schema_name, index_name))
    row = target_cur.fetchone()
    if row is None:
        target_cur.execute(drop_statement)
        return None
    table_name, index_definition, object_bytes = row

    action_id = _record_pending(
        target_id,
        schema_name,
        table_name,
        index_name,
        drop_statement,
        concurrent_rollback_ddl(index_definition),
        object_bytes,
        source_finding_id,
    )
    try:
        target_cur.execute(drop_statement)
    except psycopg.Error as exc:
        _set_status(action_id, "failed", first_line(exc))
        raise
    try:
        _set_status(action_id, "applied")
    except psycopg.Error:
        # The DROP itself worked and the rollback DDL is already saved; the
        # row just stays 'pending', which Undo also accepts.
        logger.warning("index %s.%s dropped, but its applied_actions row couldn't be updated", schema_name, index_name)
    return table_name
