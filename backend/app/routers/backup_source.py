"""Sprint 15: a target's backup tool source — a pgBackRest or WAL-G
exporter scraped directly, or an on-prem Prometheus that scrapes one
(app/backup_status.py). The Dashboard's Backup & WAL tile reads the newest
stored status; scheduler.py::_read_backup_status keeps it fresh.

Configuration of DbButler itself, so read-only mode doesn't apply. The
optional token is stored encrypted, never returned, and cleared when the
URL changes (as for the host metrics source).
"""

import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException
from psycopg.types.json import Jsonb

from app.auth import requires_role
from app.backup_status import (
    SOURCE_KINDS,
    TOOLS,
    WANTED,
    BackupStatusError,
    describe_status,
    status_from_samples,
)
from app.crypto import decrypt, encrypt
from app.db.store import store_conn
from app.host_metrics import HostSourceError, fetch_samples
from app.logging_setup import audit
from app.schemas import BackupSourceOut, BackupSourceTestResult, BackupSourceUpdate
from app.url_safety import validate_http_url

router = APIRouter(prefix="/api/targets", tags=["backup-source"])

_COLUMNS = (
    "target_id, tool, kind, url, instance, stanza, encrypted_token, max_age_hours, last_status, last_status_at, "
    "last_test_ok, last_test_at, last_test_message, created_at"
)

EXPORTER_NAMES = {"pgbackrest": "pgbackrest_exporter", "walg": "wal-g exporter"}


def _row_to_out(row) -> BackupSourceOut:
    (
        target_id,
        tool,
        kind,
        url,
        instance,
        stanza,
        encrypted_token,
        max_age_hours,
        last_status,
        last_status_at,
        ok,
        at,
        message,
        created_at,
    ) = row
    return BackupSourceOut(
        target_id=target_id,
        tool=tool,
        kind=kind,
        url=url,
        instance=instance,
        stanza=stanza,
        max_age_hours=max_age_hours,
        has_token=bool(encrypted_token),
        last_status=last_status,
        last_status_at=last_status_at,
        last_test_ok=ok,
        last_test_at=at,
        last_test_message=message,
        created_at=created_at,
    )


def _clean(payload: BackupSourceUpdate) -> tuple[str, str | None, str | None]:
    if payload.tool not in TOOLS:
        raise HTTPException(status_code=400, detail="tool must be 'pgbackrest' or 'walg'.")
    if payload.kind not in SOURCE_KINDS:
        raise HTTPException(status_code=400, detail="kind must be 'exporter' or 'prometheus'.")
    try:
        url = validate_http_url(payload.url, "The exporter URL")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    instance = (payload.instance or "").strip() or None
    if payload.kind == "prometheus" and not instance:
        raise HTTPException(status_code=400, detail="A Prometheus source needs the exporter's instance label.")
    if payload.kind != "prometheus":
        instance = None
    stanza = ((payload.stanza or "").strip() or None) if payload.tool == "pgbackrest" else None
    return url, instance, stanza


def read_backup_status(tool: str, kind: str, url: str, instance: str | None, stanza: str | None, token: str | None):
    """(BackupStatus, None) or (None, error message)."""
    now = datetime.now(timezone.utc)
    try:
        samples = fetch_samples(kind, url, instance, token, WANTED[tool], EXPORTER_NAMES[tool])
        return status_from_samples(tool, samples, now, stanza), None
    except (HostSourceError, BackupStatusError) as exc:
        return None, str(exc)


def _test(tool, kind, url, instance, stanza, token) -> tuple[BackupSourceTestResult, object]:
    status, error = read_backup_status(tool, kind, url, instance, stanza, token)
    if status is None:
        return BackupSourceTestResult(ok=False, message=error), None
    return BackupSourceTestResult(ok=True, summary=describe_status(status, status.collected_at)), status


@router.get("/{target_id}/backup-source", response_model=BackupSourceOut | None)
def get_backup_source(target_id: uuid.UUID):
    """null (not 404) when none is configured — the usual state."""
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(f"SELECT {_COLUMNS} FROM backup_sources WHERE target_id = %s", (target_id,))
        row = cur.fetchone()
    return _row_to_out(row) if row else None


def _stored_token(target_id: uuid.UUID, url: str) -> tuple[str | None, str | None]:
    """(plain token, encrypted token) — only while the URL stays the same."""
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT url, encrypted_token FROM backup_sources WHERE target_id = %s", (target_id,))
        row = cur.fetchone()
    if row is None or row[0] != url or not row[1]:
        return None, None
    try:
        return decrypt(row[1]), row[1]
    except Exception:  # noqa: BLE001 — a token from an old SECRET_KEY: use none
        return None, None


@router.post("/{target_id}/backup-source/test", response_model=BackupSourceTestResult)
@requires_role("admin")
def test_backup_source(target_id: uuid.UUID, payload: BackupSourceUpdate):
    """Tests a candidate source without saving it. A blank token means the
    saved one (if the URL is unchanged)."""
    url, instance, stanza = _clean(payload)
    token = payload.token if payload.token else _stored_token(target_id, url)[0]
    result, _status = _test(payload.tool, payload.kind, url, instance, stanza, token)
    return result


@router.put("/{target_id}/backup-source", response_model=BackupSourceOut)
@requires_role("admin")
def save_backup_source(target_id: uuid.UUID, payload: BackupSourceUpdate):
    url, instance, stanza = _clean(payload)
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT 1 FROM targets WHERE id = %s", (target_id,))
        if cur.fetchone() is None:
            raise HTTPException(status_code=404, detail="Target not found")

    if payload.token is not None:
        token = payload.token or None
        encrypted_token = encrypt(token) if token else None
    else:
        token, encrypted_token = _stored_token(target_id, url)

    result, status = _test(payload.tool, payload.kind, url, instance, stanza, token)
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f"""
            INSERT INTO backup_sources
                (target_id, tool, kind, url, instance, stanza, encrypted_token, max_age_hours,
                 last_status, last_status_at, last_test_ok, last_test_at, last_test_message)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now(), %s)
            ON CONFLICT (target_id) DO UPDATE
                SET tool = EXCLUDED.tool, kind = EXCLUDED.kind, url = EXCLUDED.url,
                    instance = EXCLUDED.instance, stanza = EXCLUDED.stanza,
                    encrypted_token = EXCLUDED.encrypted_token, max_age_hours = EXCLUDED.max_age_hours,
                    last_status = COALESCE(EXCLUDED.last_status, CASE
                        WHEN (backup_sources.tool, backup_sources.url) = (EXCLUDED.tool, EXCLUDED.url)
                        THEN backup_sources.last_status END),
                    last_status_at = COALESCE(EXCLUDED.last_status_at, CASE
                        WHEN (backup_sources.tool, backup_sources.url) = (EXCLUDED.tool, EXCLUDED.url)
                        THEN backup_sources.last_status_at END),
                    last_test_ok = EXCLUDED.last_test_ok, last_test_at = now(),
                    last_test_message = EXCLUDED.last_test_message, updated_at = now()
            RETURNING {_COLUMNS}
            """,
            (
                target_id,
                payload.tool,
                payload.kind,
                url,
                instance,
                stanza,
                encrypted_token,
                payload.max_age_hours,
                Jsonb(status.to_json()) if status else None,
                status.collected_at if status else None,
                result.ok,
                result.message,
            ),
        )
        row = cur.fetchone()
        conn.commit()
    audit(
        "save backup tool source",
        target_id,
        f"{payload.tool} {payload.kind} {url}{f' instance {instance}' if instance else ''} limit {payload.max_age_hours}h",
    )
    return _row_to_out(row)


@router.delete("/{target_id}/backup-source", status_code=204)
@requires_role("admin")
def delete_backup_source(target_id: uuid.UUID):
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM backup_sources WHERE target_id = %s", (target_id,))
        deleted = cur.rowcount
        conn.commit()
    if deleted:
        audit("remove backup tool source", target_id)
