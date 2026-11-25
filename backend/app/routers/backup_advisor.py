import uuid
from datetime import datetime, timezone

import psycopg
from fastapi import APIRouter, HTTPException

from app.backup_advisor import (
    BackupSourceState,
    backup_source_findings_for,
    find_archive_mode_off_findings,
    find_wal_archiving_failure_findings,
    find_wal_dir_size_findings,
)
from app.backup_status import BackupStatus
from app.db.store import store_conn
from app.routers.advisor_archive import get_hidden_finding_ids
from app.schemas import BackupAdvisorResponse, IndexFinding
from app.target_conn import connect_to_target

router = APIRouter(prefix="/api/targets", tags=["backup-advisor"])

# pg_stat_archiver is a single, un-keyed row of cumulative counters since
# its own last reset (pg_stat_reset_shared('archiver')) — not per-WAL-file
# history, just the latest success/failure snapshot.
ARCHIVER_STATUS_QUERY = """
    SELECT failed_count, last_archived_time, last_failed_time, last_failed_wal
    FROM pg_stat_archiver
"""

# pg_ls_waldir() lists pg_wal's own contents over SQL, with no filesystem
# access needed — by default restricted to superusers and pg_monitor
# members, the role this app already recommends everywhere else.
WAL_DIR_SIZE_QUERY = "SELECT COALESCE(sum(size), 0) FROM pg_ls_waldir()"
WAL_DIR_ACCESS_QUERY = "SELECT has_function_privilege('pg_catalog.pg_ls_waldir()', 'EXECUTE')"

MAX_WAL_SIZE_QUERY = "SELECT pg_size_bytes(current_setting('max_wal_size'))"


@router.get("/{target_id}/backup-advisor", response_model=BackupAdvisorResponse)
def get_backup_advisor(target_id: uuid.UUID):
    try:
        with connect_to_target(target_id) as conn, conn.cursor() as cur:
            findings = compute_backup_advisor_findings(cur, target_id)
    except psycopg.Error as exc:
        raise HTTPException(status_code=502, detail=f"Could not reach target: {exc}") from exc

    hidden_ids = get_hidden_finding_ids(target_id)
    findings = [finding for finding in findings if finding["id"] not in hidden_ids]
    return BackupAdvisorResponse(findings=[IndexFinding(**finding) for finding in findings])


def fetch_wal_dir_bytes(cur) -> int | None:
    """Size of pg_wal, or None when the monitoring role may not call
    pg_ls_waldir() (only superusers and pg_monitor members can by default).
    The privilege is checked first rather than catching the error: a failed
    statement would abort the caller's transaction and take every later
    check on the same connection down with it."""
    cur.execute(WAL_DIR_ACCESS_QUERY)
    if not cur.fetchone()[0]:
        return None
    cur.execute(WAL_DIR_SIZE_QUERY)
    return cur.fetchone()[0]


BACKUP_SOURCE_STATE_QUERY = """
    SELECT tool, max_age_hours, last_status, last_test_ok, last_test_message
    FROM backup_sources WHERE target_id = %s
"""


def fetch_backup_source_state(target_id) -> BackupSourceState | None:
    """The target's backup tool source and its newest stored reading
    (Sprint 15), or None when it has none. Store only — the exporter is
    read by scheduler.py::_read_backup_status."""
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(BACKUP_SOURCE_STATE_QUERY, (target_id,))
        row = cur.fetchone()
    if row is None:
        return None
    tool, max_age_hours, last_status, last_ok, last_message = row
    status = None
    if last_status:
        try:
            status = BackupStatus.from_json(last_status)
        except (TypeError, ValueError):
            status = None
    return BackupSourceState(tool, status, max_age_hours, None if last_ok is not False else last_message)


def compute_backup_advisor_findings(cur, target_id=None) -> list[dict]:
    """Runs all Backup & WAL Health checks against an already-open target
    cursor and returns raw finding dicts, unfiltered by archive state. Shared
    by the on-demand endpoint above and the nightly deep scan
    (scheduler.py::run_deep_scan_cycle) so the two never drift apart. With
    target_id, the backup tool's findings (Sprint 15, from the store) are
    added — the Dashboard's live cycle adds them too, and both reconcile the
    same category."""
    cur.execute("SHOW archive_mode")
    archive_mode = cur.fetchone()[0]

    cur.execute(ARCHIVER_STATUS_QUERY)
    failed_count, last_archived_time, last_failed_time, last_failed_wal = cur.fetchone()

    wal_dir_bytes = fetch_wal_dir_bytes(cur)

    cur.execute(MAX_WAL_SIZE_QUERY)
    max_wal_size_bytes = cur.fetchone()[0]

    return (
        find_archive_mode_off_findings(archive_mode)
        + find_wal_archiving_failure_findings(
            archive_mode, failed_count, last_archived_time, last_failed_time, last_failed_wal
        )
        + find_wal_dir_size_findings(wal_dir_bytes, max_wal_size_bytes)
        + (
            backup_source_findings_for(fetch_backup_source_state(target_id), datetime.now(timezone.utc))
            if target_id is not None
            else []
        )
    )
