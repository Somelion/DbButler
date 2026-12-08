import uuid

import psycopg
from cryptography.fernet import InvalidToken
from fastapi import APIRouter, HTTPException

from app.auth import requires_role
from app.crypto import decrypt, encrypt
from app.db.store import store_conn
from app.logging_setup import audit
from app.pg_probe import test_connection
from app.schemas import (
    ConnectionTestRequest,
    ConnectionTestResult,
    SchemaInfo,
    SchemaListOut,
    TargetCreate,
    TargetOut,
    TargetUpdate,
)
from app.target_conn import connect_to_target, open_target_connection

router = APIRouter(prefix="/api/targets", tags=["targets"])

# libpq's sslmode values (the UI's SSL_MODE_OPTIONS).
SSL_MODES = {"disable", "allow", "prefer", "require", "verify-ca", "verify-full"}

# Every user schema with its table count (tables, partitioned tables and
# materialized views), for picking the schema allowlist. System schemas
# (pg_catalog, pg_toast, temp schemas, information_schema) are left out.
SCHEMAS_QUERY = """
SELECT n.nspname, count(c.oid) FILTER (WHERE c.relkind IN ('r', 'p', 'm'))::int
FROM pg_namespace n
LEFT JOIN pg_class c ON c.relnamespace = n.oid
WHERE n.nspname <> 'information_schema' AND n.nspname NOT LIKE 'pg\\_%'
GROUP BY n.nspname
ORDER BY n.nspname
"""

_COLUMNS = (
    "id, name, host, port, dbname, username, sslmode, detected_pg_version, "
    "last_test_ok, last_test_at, last_test_message, is_active, created_at, allowed_schemas, "
    "read_only, role_is_superuser, role_has_pg_monitor"
)


def _row_to_target(row) -> TargetOut:
    return TargetOut(
        id=row[0],
        name=row[1],
        host=row[2],
        port=row[3],
        dbname=row[4],
        username=row[5],
        sslmode=row[6],
        detected_pg_version=row[7],
        last_test_ok=row[8],
        last_test_at=row[9],
        last_test_message=row[10],
        is_active=row[11],
        created_at=row[12],
        allowed_schemas=row[13],
        read_only=row[14],
        role_is_superuser=row[15],
        role_has_pg_monitor=row[16],
    )


@router.get("", response_model=list[TargetOut])
def list_targets():
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(f"SELECT {_COLUMNS} FROM targets ORDER BY created_at")
        return [_row_to_target(row) for row in cur.fetchall()]


@router.post("", response_model=TargetOut, status_code=201)
@requires_role("admin")
def create_target(payload: TargetCreate):
    result = test_connection(
        payload.host, payload.port, payload.dbname, payload.username, payload.password, payload.sslmode
    )
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f"""
            INSERT INTO targets
                (name, host, port, dbname, username, encrypted_password, sslmode,
                 detected_pg_version, last_test_ok, last_test_at, last_test_message, allowed_schemas,
                 role_is_superuser, role_has_pg_monitor)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, now(), %s, %s, %s, %s)
            RETURNING {_COLUMNS}
            """,
            (
                payload.name,
                payload.host,
                payload.port,
                payload.dbname,
                payload.username,
                encrypt(payload.password),
                payload.sslmode,
                result.get("pg_version"),
                result["ok"],
                result.get("message"),
                payload.allowed_schemas or None,
                result.get("is_superuser"),
                result.get("has_pg_monitor"),
            ),
        )
        row = cur.fetchone()
        conn.commit()
    audit("add connection", row[0], f"{payload.username}@{payload.host}:{payload.port}/{payload.dbname}")
    return _row_to_target(row)


@router.patch("/{target_id}", response_model=TargetOut)
@requires_role("admin")
def update_target(target_id: uuid.UUID, payload: TargetUpdate):
    """Rename, pause-resume (is_active), change the login (username and/or
    password) and/or the schema allowlist of a saved connection —
    deliberately separate from deleting it. Pausing stops the scheduler's
    background collection/deep-scan/alerting for this one target
    (scheduler.py::_active_targets filters on is_active) without losing its
    saved credentials or history. COALESCE leaves whichever field wasn't
    sent untouched, so a rename-only or pause-only call doesn't need to
    resend the others.

    A login change re-tests immediately with the new credentials (same
    reasoning as retest_target below) so last_test_ok reflects reality right
    away rather than waiting for a separate manual "Test again" click — this
    is also the fix for a target whose stored password can no longer be
    decrypted (see target_conn.py::connect_to_target's InvalidToken
    handling). A new username without a new password keeps the stored
    password. A login that fails the test isn't saved (422 with the
    reason): the working login stays, so a typo can't break monitoring.

    allowed_schemas follows the same COALESCE convention: omitted/null
    leaves the existing allowlist untouched, an empty list clears it back
    to "no filter" (app/schema_filter.py). So does read_only (app/read_only.py)."""
    username = payload.username.strip() if payload.username is not None else None
    if payload.username is not None and not username:
        raise HTTPException(status_code=400, detail="The database user can't be empty.")
    host = payload.host.strip() if payload.host is not None else None
    if payload.host is not None and not host:
        raise HTTPException(status_code=400, detail="The host can't be empty.")
    dbname = payload.dbname.strip() if payload.dbname is not None else None
    if payload.dbname is not None and not dbname:
        raise HTTPException(status_code=400, detail="The database name can't be empty.")
    if payload.port is not None and not 1 <= payload.port <= 65535:
        raise HTTPException(status_code=400, detail="The port must be between 1 and 65535.")
    if payload.sslmode is not None and payload.sslmode not in SSL_MODES:
        raise HTTPException(status_code=400, detail=f"Unknown SSL mode {payload.sslmode!r}.")
    # Anything that changes how DbButler reaches the database is tested
    # before it's saved.
    connection_change = (
        bool(payload.password)
        or username is not None
        or host is not None
        or payload.port is not None
        or dbname is not None
        or payload.sslmode is not None
    )
    if (
        payload.name is None
        and payload.is_active is None
        and not connection_change
        and payload.allowed_schemas is None
        and payload.read_only is None
    ):
        raise HTTPException(
            status_code=400,
            detail="Nothing to update — send name, is_active, host, port, dbname, sslmode, username, password, "
            "allowed_schemas and/or read_only.",
        )

    with store_conn() as conn, conn.cursor() as cur:
        if connection_change:
            cur.execute(
                "SELECT host, port, dbname, username, encrypted_password, sslmode FROM targets WHERE id = %s",
                (target_id,),
            )
            row = cur.fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="Target not found")
            current_host, current_port, current_dbname, current_username, enc_password, current_sslmode = row
            new_username = username or current_username
            new_host = host or current_host
            new_port = payload.port if payload.port is not None else current_port
            new_dbname = dbname or current_dbname
            new_sslmode = payload.sslmode or current_sslmode
            if payload.password:
                password = payload.password
            else:
                try:
                    password = decrypt(enc_password)
                except InvalidToken as exc:
                    raise HTTPException(
                        status_code=409,
                        detail="The stored password can no longer be decrypted (the server's encryption key "
                        "changed since it was saved) — enter the password together with the new user.",
                    ) from exc
            result = test_connection(new_host, new_port, new_dbname, new_username, password, new_sslmode)
            address = f"{new_username}@{new_host}:{new_port}/{new_dbname}"
            if not result["ok"]:
                # Keep the connection that's there: a typo in the new address,
                # user or password must not break monitoring of a working
                # database.
                audit("change connection", target_id, f"to {address}", result.get("message") or "unknown error")
                raise HTTPException(
                    status_code=422,
                    detail=f"Couldn't connect as {new_username}: {result.get('message') or 'unknown error'} "
                    "Nothing was changed.",
                )
            cur.execute(
                f"""
                UPDATE targets
                SET name = COALESCE(%s, name),
                    is_active = COALESCE(%s, is_active),
                    allowed_schemas = COALESCE(%s, allowed_schemas),
                    username = %s,
                    encrypted_password = %s,
                    detected_pg_version = %s,
                    last_test_ok = %s,
                    last_test_at = now(),
                    last_test_message = %s,
                    role_is_superuser = %s,
                    role_has_pg_monitor = %s,
                    read_only = COALESCE(%s, read_only),
                    host = %s,
                    port = %s,
                    dbname = %s,
                    sslmode = %s
                WHERE id = %s
                RETURNING {_COLUMNS}
                """,
                (
                    payload.name,
                    payload.is_active,
                    payload.allowed_schemas,
                    new_username,
                    encrypt(password),
                    result.get("pg_version"),
                    result["ok"],
                    result.get("message"),
                    result.get("is_superuser"),
                    result.get("has_pg_monitor"),
                    payload.read_only,
                    new_host,
                    new_port,
                    new_dbname,
                    new_sslmode,
                    target_id,
                ),
            )
        else:
            cur.execute(
                f"""
                UPDATE targets
                SET name = COALESCE(%s, name),
                    is_active = COALESCE(%s, is_active),
                    allowed_schemas = COALESCE(%s, allowed_schemas),
                    read_only = COALESCE(%s, read_only)
                WHERE id = %s
                RETURNING {_COLUMNS}
                """,
                (payload.name, payload.is_active, payload.allowed_schemas, payload.read_only, target_id),
            )
        row = cur.fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Target not found")
        conn.commit()
    if connection_change:
        audit("change connection", target_id, f"to {row[5]}@{row[2]}:{row[3]}/{row[4]}")
    if payload.name is not None:
        audit("rename connection", target_id, f"to {payload.name}")
    if payload.is_active is not None:
        audit("resume monitoring" if payload.is_active else "pause monitoring", target_id)
    if payload.allowed_schemas is not None:
        audit("set schema filter", target_id, ", ".join(payload.allowed_schemas) or "(all schemas)")
    if payload.read_only is not None:
        audit("turn on read-only mode" if payload.read_only else "turn off read-only mode", target_id)
    return _row_to_target(row)


@router.delete("/{target_id}", status_code=204)
@requires_role("admin")
def delete_target(target_id: uuid.UUID):
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM targets WHERE id = %s", (target_id,))
        deleted = cur.rowcount
        conn.commit()
    if deleted:
        audit("remove connection", target_id)


@router.post("/test", response_model=ConnectionTestResult)
@requires_role("admin")
def test_new_connection(payload: ConnectionTestRequest):
    result = test_connection(
        payload.host, payload.port, payload.dbname, payload.username, payload.password, payload.sslmode
    )
    return ConnectionTestResult(**result)


def _list_schemas(conn) -> SchemaListOut:
    with conn.cursor() as cur:
        cur.execute(SCHEMAS_QUERY)
        return SchemaListOut(schemas=[SchemaInfo(name=name, table_count=count) for name, count in cur.fetchall()])


@router.post("/schemas", response_model=SchemaListOut)
@requires_role("admin")
def list_new_connection_schemas(payload: ConnectionTestRequest):
    """The schemas of a connection that isn't saved yet (the add-connection
    form), with the credentials typed into it."""
    try:
        with open_target_connection(
            payload.host, payload.port, payload.dbname, payload.username, payload.password, payload.sslmode
        ) as conn:
            return _list_schemas(conn)
    except psycopg.Error as exc:
        raise HTTPException(status_code=502, detail=f"Could not reach target: {exc}") from exc


@router.get("/{target_id}/schemas", response_model=SchemaListOut)
def list_target_schemas(target_id: uuid.UUID):
    """All schemas of a saved connection, ignoring its own allowlist."""
    try:
        with connect_to_target(target_id) as conn:
            return _list_schemas(conn)
    except psycopg.Error as exc:
        raise HTTPException(status_code=502, detail=f"Could not reach target: {exc}") from exc


@router.post("/{target_id}/test", response_model=ConnectionTestResult)
@requires_role("admin")
def retest_target(target_id: uuid.UUID):
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT host, port, dbname, username, encrypted_password, sslmode FROM targets WHERE id = %s",
            (target_id,),
        )
        row = cur.fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Target not found")
        host, port, dbname, username, enc_password, sslmode = row
        try:
            password = decrypt(enc_password)
        except InvalidToken:
            # Same cause as target_conn.py::connect_to_target's InvalidToken
            # handling (the server's encryption key changed since this
            # password was saved) — surfaced as a normal failed-test result
            # here rather than a raised error, so it shows up in the
            # Connections card's existing "Not connected" state like any
            # other failure, with the fix spelled out in the message.
            result = {
                "ok": False,
                "pg_version": None,
                "uptime_seconds": None,
                "uptime_human": None,
                "message": "Stored password can no longer be decrypted (the server's encryption key "
                "changed since it was saved) — update the password for this connection to fix it.",
            }
        else:
            result = test_connection(host, port, dbname, username, password, sslmode)
        # A failed test can't see the role, so it keeps the last known flags
        # rather than blanking the superuser warning.
        cur.execute(
            """
            UPDATE targets
            SET detected_pg_version = %s, last_test_ok = %s, last_test_at = now(), last_test_message = %s,
                role_is_superuser = COALESCE(%s, role_is_superuser),
                role_has_pg_monitor = COALESCE(%s, role_has_pg_monitor)
            WHERE id = %s
            """,
            (
                result.get("pg_version"),
                result["ok"],
                result.get("message"),
                result.get("is_superuser"),
                result.get("has_pg_monitor"),
                target_id,
            ),
        )
        conn.commit()
    return ConnectionTestResult(**result)
