import uuid

from fastapi import APIRouter
from psycopg.types.json import Jsonb

from app.db.store import store_conn
from app.logging_setup import audit
from app.schemas import ArchivedFindingOut, ArchivedFindingsResponse, IndexFinding

router = APIRouter(prefix="/api/targets", tags=["advisor-archive"])

_COLUMNS = "id, target_id, finding_id, category, finding, archived_at"

ARCHIVE_UPSERT_SQL = f"""
    INSERT INTO archived_findings (target_id, finding_id, category, finding)
    VALUES (%s, %s, %s, %s)
    ON CONFLICT (target_id, finding_id) DO UPDATE
        SET finding = EXCLUDED.finding, archived_at = now()
    RETURNING {_COLUMNS}
"""

SNOOZED_IDS_SQL = "SELECT finding_id FROM finding_states WHERE target_id = %s AND snoozed_until > now()"


def _row_to_archived(row) -> ArchivedFindingOut:
    return ArchivedFindingOut(
        id=row[0],
        target_id=row[1],
        finding_id=row[2],
        category=row[3],
        finding=IndexFinding(**row[4]),
        archived_at=row[5],
    )


def get_archived_finding_ids(target_id: uuid.UUID) -> set[str]:
    """Shared by index_advisor.py and schema_lint.py to keep an archived
    finding out of live results, even though both checks recompute their
    findings from scratch on every request."""
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT finding_id FROM archived_findings WHERE target_id = %s", (target_id,))
        return {row[0] for row in cur.fetchall()}


def get_snoozed_finding_ids(target_id: uuid.UUID) -> set[str]:
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(SNOOZED_IDS_SQL, (target_id,))
        return {row[0] for row in cur.fetchall()}


def get_hidden_finding_ids(target_id: uuid.UUID) -> set[str]:
    """Archived findings plus the ones snoozed until a later date (Sprint 11,
    routers/finding_states.py) — what every Advisor endpoint leaves out of
    its response. A snooze only hides: the scheduler keeps reconciling the
    finding as usual (compute_health, the deep scan), so it keeps its
    "open since" and isn't reported as new when the snooze ends."""
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT finding_id FROM archived_findings WHERE target_id = %s", (target_id,))
        hidden = {row[0] for row in cur.fetchall()}
        cur.execute(SNOOZED_IDS_SQL, (target_id,))
        hidden.update(row[0] for row in cur.fetchall())
        return hidden


def archive_findings(cur, target_id: uuid.UUID, findings: list[IndexFinding]) -> list[ArchivedFindingOut]:
    """Archives each finding (re-archiving refreshes its snapshot) on an open
    store cursor; the caller commits. Shared with bulk archive."""
    archived = []
    for finding in findings:
        cur.execute(ARCHIVE_UPSERT_SQL, (target_id, finding.id, finding.category, Jsonb(finding.model_dump())))
        archived.append(_row_to_archived(cur.fetchone()))
    return archived


@router.get("/{target_id}/advisor/archive", response_model=ArchivedFindingsResponse)
def list_archived_findings(target_id: uuid.UUID):
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT {_COLUMNS} FROM archived_findings WHERE target_id = %s ORDER BY archived_at DESC",
            (target_id,),
        )
        return ArchivedFindingsResponse(findings=[_row_to_archived(row) for row in cur.fetchall()])


@router.post("/{target_id}/advisor/archive", response_model=ArchivedFindingOut, status_code=201)
def archive_finding(target_id: uuid.UUID, payload: IndexFinding):
    with store_conn() as conn, conn.cursor() as cur:
        (archived,) = archive_findings(cur, target_id, [payload])
        conn.commit()
    audit("archive finding", target_id, payload.id)
    return archived


@router.delete("/{target_id}/advisor/archive/{finding_id}", status_code=204)
def restore_finding(target_id: uuid.UUID, finding_id: str):
    """Un-archives a finding. It reappears in Index Advisor/Schema Lint the
    next time either runs, if the underlying issue is still there."""
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "DELETE FROM archived_findings WHERE target_id = %s AND finding_id = %s",
            (target_id, finding_id),
        )
        conn.commit()
    audit("restore finding", target_id, finding_id)
