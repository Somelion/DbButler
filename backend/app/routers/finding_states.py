"""Finding lifecycle and the ranked to-do list (Sprint 11).

- A finding can be snoozed until a date (hidden from the Advisor, the
  Dashboard's findings list and the Top 5 until then), acknowledged, given
  an owner and a note. Stored per (target, finding id) in finding_states.
- Bulk snooze / archive for a selection.
- GET …/priorities: the highest-priority open findings across every
  advisor, from deep_scan_findings — the Dashboard's "Top 5 this week".
"""

import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Query
from psycopg.types.json import Jsonb

from app.db.store import store_conn
from app.logging_setup import audit
from app.priority import ACTIONABLE_SEVERITIES, top_findings
from app.routers.advisor_archive import archive_findings
from app.schemas import (
    BulkFindingAction,
    BulkFindingResult,
    FindingStateOut,
    FindingStatesResponse,
    FindingStateUpdate,
    IndexFinding,
    PrioritiesResponse,
    PriorityItem,
)

router = APIRouter(prefix="/api/targets", tags=["finding-states"])

DEFAULT_TOP = 5
MAX_TOP = 50

_COLUMNS = "finding_id, snoozed_until, acknowledged_at, owner, comment, finding, updated_at"

STATE_UPSERT_SQL = f"""
    INSERT INTO finding_states (target_id, finding_id, snoozed_until, acknowledged_at, owner, comment, finding)
    VALUES (%(target_id)s, %(finding_id)s, %(snoozed_until)s,
            CASE WHEN %(acknowledged)s THEN now() END, %(owner)s, %(comment)s, %(finding)s)
    ON CONFLICT (target_id, finding_id) DO UPDATE SET
        snoozed_until = EXCLUDED.snoozed_until,
        acknowledged_at = CASE
            WHEN NOT %(acknowledged)s THEN NULL
            ELSE coalesce(finding_states.acknowledged_at, now())
        END,
        owner = EXCLUDED.owner,
        comment = EXCLUDED.comment,
        finding = coalesce(EXCLUDED.finding, finding_states.finding),
        updated_at = now()
    RETURNING {_COLUMNS}
"""

# Bulk snooze changes only the snooze; owner, note and acknowledgement stay.
SNOOZE_UPSERT_SQL = """
    INSERT INTO finding_states (target_id, finding_id, snoozed_until, finding)
    VALUES (%s, %s, %s, %s)
    ON CONFLICT (target_id, finding_id) DO UPDATE SET
        snoozed_until = EXCLUDED.snoozed_until, finding = EXCLUDED.finding, updated_at = now()
"""

OPEN_FINDINGS_SQL = """
    SELECT finding_id, category, finding, first_seen_at, last_seen_at
    FROM deep_scan_findings
    WHERE target_id = %s AND status = 'open'
"""


def _clean_text(value: str | None) -> str | None:
    value = (value or "").strip()
    return value or None


def snooze_error(snoozed_until: datetime | None, now: datetime) -> str | None:
    """Why a snooze date can't be used, or None when it can (None = no
    snooze, always fine)."""
    if snoozed_until is None:
        return None
    if snoozed_until.tzinfo is None:
        return "The snooze date needs a time zone."
    if snoozed_until <= now:
        return "The snooze date must be in the future."
    return None


def is_snoozed(state: dict | None, now: datetime) -> bool:
    until = (state or {}).get("snoozed_until")
    return until is not None and until > now


def build_priority_items(
    rows: list[tuple], hidden_ids: set[str], states: dict[str, dict], limit: int
) -> tuple[list[PriorityItem], int, int]:
    """rows: (finding_id, category, finding_json, first_seen_at[, last_seen_at]) for open
    deep-scan findings. Returns (top items, open actionable total, how many
    of those are hidden). Scores are recomputed from the JSON, so rows
    written before priority_score existed rank correctly too."""
    actionable = [row for row in rows if (row[2] or {}).get("severity") in ACTIONABLE_SEVERITIES]
    visible = [row for row in actionable if row[0] not in hidden_ids]
    top = top_findings(visible, limit, key=lambda row: row[2])
    items = []
    for finding_id, category, finding, first_seen_at, *rest in top:
        # When a check last confirmed it: an open finding from a scan that
        # hasn't run for days may no longer hold (the Dashboard says so).
        last_seen_at = rest[0] if rest else None
        model = IndexFinding(**finding)
        state = states.get(finding_id) or {}
        items.append(
            PriorityItem(
                finding_id=finding_id,
                category=category,
                severity=model.severity,
                title=model.title,
                summary=model.summary,
                suggested_action=model.suggested_action,
                schema_name=model.schema_name,
                table_name=model.table_name,
                priority=model.priority,
                first_seen_at=first_seen_at,
                last_seen_at=last_seen_at,
                owner=state.get("owner"),
                acknowledged_at=state.get("acknowledged_at"),
            )
        )
    return items, len(actionable), len(actionable) - len(visible)


def _row_to_state(row) -> FindingStateOut:
    return FindingStateOut(
        finding_id=row[0],
        snoozed_until=row[1],
        acknowledged_at=row[2],
        owner=row[3],
        comment=row[4],
        finding=IndexFinding(**row[5]) if row[5] else None,
        updated_at=row[6],
    )


def load_states(cur, target_id) -> dict[str, dict]:
    cur.execute(f"SELECT {_COLUMNS} FROM finding_states WHERE target_id = %s", (target_id,))
    return {
        row[0]: {"snoozed_until": row[1], "acknowledged_at": row[2], "owner": row[3], "comment": row[4]}
        for row in cur.fetchall()
    }


@router.get("/{target_id}/finding-states", response_model=FindingStatesResponse)
def list_finding_states(target_id: uuid.UUID):
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT {_COLUMNS} FROM finding_states WHERE target_id = %s ORDER BY updated_at DESC", (target_id,)
        )
        return FindingStatesResponse(states=[_row_to_state(row) for row in cur.fetchall()])


@router.put("/{target_id}/finding-states/{finding_id}", response_model=FindingStateOut)
def save_finding_state(target_id: uuid.UUID, finding_id: str, payload: FindingStateUpdate):
    error = snooze_error(payload.snoozed_until, datetime.now(timezone.utc))
    if error:
        raise HTTPException(status_code=400, detail=error)
    if payload.finding is not None and payload.finding.id != finding_id:
        raise HTTPException(status_code=400, detail="The finding sent doesn't match the finding id in the URL.")
    params = {
        "target_id": target_id,
        "finding_id": finding_id,
        "snoozed_until": payload.snoozed_until,
        "acknowledged": payload.acknowledged,
        "owner": _clean_text(payload.owner),
        "comment": _clean_text(payload.comment),
        "finding": Jsonb(payload.finding.model_dump(mode="json")) if payload.finding else None,
    }
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(STATE_UPSERT_SQL, params)
        row = cur.fetchone()
        conn.commit()
    audit("track finding", target_id, finding_id)
    return _row_to_state(row)


@router.delete("/{target_id}/finding-states/{finding_id}", status_code=204)
def clear_finding_state(target_id: uuid.UUID, finding_id: str):
    """Forgets the snooze, acknowledgement, owner and note."""
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM finding_states WHERE target_id = %s AND finding_id = %s", (target_id, finding_id))
        conn.commit()
    audit("clear finding state", target_id, finding_id)


@router.post("/{target_id}/finding-states/bulk", response_model=BulkFindingResult)
def bulk_finding_action(target_id: uuid.UUID, payload: BulkFindingAction):
    """Snooze or archive a selection in one transaction (e.g. every unused
    index on a reporting replica's tables)."""
    if payload.action == "snooze":
        error = snooze_error(payload.snoozed_until, datetime.now(timezone.utc))
        if payload.snoozed_until is None:
            error = "Choose a date to snooze until."
        if error:
            raise HTTPException(status_code=400, detail=error)
        with store_conn() as conn, conn.cursor() as cur:
            cur.executemany(
                SNOOZE_UPSERT_SQL,
                [
                    (target_id, finding.id, payload.snoozed_until, Jsonb(finding.model_dump(mode="json")))
                    for finding in payload.findings
                ],
            )
            conn.commit()
    elif payload.action == "archive":
        with store_conn() as conn, conn.cursor() as cur:
            archive_findings(cur, target_id, payload.findings)
            conn.commit()
    else:
        raise HTTPException(status_code=400, detail="action must be 'snooze' or 'archive'.")
    audit(f"{payload.action} findings", target_id, f"{len(payload.findings)} findings")
    return BulkFindingResult(action=payload.action, count=len(payload.findings))


@router.get("/{target_id}/priorities", response_model=PrioritiesResponse)
def get_priorities(target_id: uuid.UUID, limit: int = Query(default=DEFAULT_TOP, ge=1, le=MAX_TOP)):
    """The highest-priority open findings across every advisor (what the
    nightly deep scan and the live findings cycle have stored), without the
    archived and snoozed ones."""
    now = datetime.now(timezone.utc)
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(OPEN_FINDINGS_SQL, (target_id,))
        rows = cur.fetchall()
        cur.execute("SELECT finding_id FROM archived_findings WHERE target_id = %s", (target_id,))
        archived = {row[0] for row in cur.fetchall()}
        states = load_states(cur, target_id)
    hidden = archived | {finding_id for finding_id, state in states.items() if is_snoozed(state, now)}
    items, open_total, hidden_count = build_priority_items(rows, hidden, states, limit)
    return PrioritiesResponse(items=items, open_total=open_total, hidden_count=hidden_count)
