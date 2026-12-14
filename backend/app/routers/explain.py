import logging
import uuid

import psycopg
from fastapi import APIRouter, BackgroundTasks, HTTPException
from psycopg.types.json import Jsonb

from app import explain_slots
from app.auth import current_actor
from app.db.store import store_conn
from app.explain_analysis import analyze_plan, extract_execution_time_ms
from app.logging_setup import audit
from app.param_hints import build_hints, parse_single_statement
from app.query_guard import ensure_read_only, run_explain_analyze
from app.schemas import (
    ExplainFinding,
    ExplainRequest,
    ExplainResponse,
    ExplainRunOut,
    ExplainRunsResponse,
    ParamHintOut,
    ParamHintsRequest,
    ParamHintsResponse,
)
from app.target_conn import EXPLAIN_ANALYZE_STATEMENT_TIMEOUT_MS, connect_to_target

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/targets", tags=["explain"])


def acquire_explain_slot(target_id: uuid.UUID) -> explain_slots.Slot:
    """A slot for one EXPLAIN ANALYZE on this target, or 429 when the
    database already has as many going as allowed (app/explain_slots.py)."""
    try:
        return explain_slots.acquire(target_id)
    except explain_slots.ExplainLimitReached as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc


@router.post("/{target_id}/param-hints", response_model=ParamHintsResponse)
def param_hints(target_id: uuid.UUID, payload: ParamHintsRequest):
    """Type, column and example values for each $N placeholder of a
    normalized query (app/param_hints.py). Nothing is executed: the query is
    only PREPAREd, inside a READ ONLY transaction that is rolled back. The
    examples come from pg_stats and are real values, so they are returned
    only on this request and never stored or logged."""
    try:
        parse_single_statement(payload.query)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        with connect_to_target(target_id) as conn:
            conn.read_only = True
            try:
                with conn.cursor() as cur:
                    hints, note = build_hints(cur, payload.query)
            finally:
                conn.rollback()
    except psycopg.Error as exc:
        raise HTTPException(status_code=502, detail=f"Could not read parameter hints: {exc}") from exc
    return ParamHintsResponse(hints=[ParamHintOut(**vars(hint)) for hint in hints], note=note)


@router.post("/{target_id}/explain", response_model=ExplainResponse)
def explain_query(target_id: uuid.UUID, payload: ExplainRequest):
    try:
        query = ensure_read_only(payload.query)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        with (
            acquire_explain_slot(target_id),
            connect_to_target(target_id, statement_timeout_ms=EXPLAIN_ANALYZE_STATEMENT_TIMEOUT_MS) as conn,
        ):
            plan_text = run_explain_analyze(conn, query)
    except psycopg.Error as exc:
        raise HTTPException(status_code=502, detail=f"Could not run EXPLAIN: {exc}") from exc

    findings = [ExplainFinding(**finding) for finding in analyze_plan(plan_text)]
    return ExplainResponse(
        plan_text=plan_text,
        execution_time_ms=extract_execution_time_ms(plan_text),
        findings=findings,
    )


# --- EXPLAIN as a background job, with a history --------------------------------
#
# A slow query can take longer to EXPLAIN ANALYZE than the UI proxy waits
# for one request (60 s), and the user wants to carry on meanwhile: the run
# is stored (explain_runs, migration 020), done after the response, and the
# UI is told when it finishes. Kept RETENTION_DAYS (scheduler.py).

RUN_COLUMNS = (
    "id, target_id, query, status, plan_text, execution_time_ms, findings, error, created_by, created_at, completed_at"
)
LIST_COLUMNS = (
    "id, target_id, query, status, NULL, execution_time_ms, NULL, error, created_by, created_at, completed_at, "
    "jsonb_array_length(findings)"
)
LIST_LIMIT = 100
INTERRUPTED_RUN_MESSAGE = "DbButler restarted while this EXPLAIN was running; run it again."


def _row_to_run(row) -> ExplainRunOut:
    findings = row[6]
    return ExplainRunOut(
        id=row[0],
        target_id=row[1],
        query=row[2],
        status=row[3],
        plan_text=row[4],
        execution_time_ms=row[5],
        findings=[ExplainFinding(**f) for f in findings] if findings is not None else None,
        findings_count=row[11] if len(row) > 11 else (len(findings) if findings is not None else None),
        error=row[7],
        created_by=row[8],
        created_at=row[9],
        completed_at=row[10],
    )


def _finish_run(run_id: uuid.UUID, **fields) -> None:
    columns = ", ".join(f"{name} = %s" for name in fields)
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f"UPDATE explain_runs SET {columns}, completed_at = now() WHERE id = %s AND status = 'pending'",
            (*fields.values(), run_id),
        )
        conn.commit()


def _run_explain(
    run_id: uuid.UUID, target_id: uuid.UUID, query: str, slot: explain_slots.Slot | None = None
) -> None:
    """After the response; never leaves the row pending. Gives back the
    slot the request took, whatever happens. A stop (stop_explain_run) has
    already marked the row cancelled, so whatever this run writes after it
    is dropped (_finish_run only touches a pending row)."""
    try:
        with connect_to_target(target_id, statement_timeout_ms=EXPLAIN_ANALYZE_STATEMENT_TIMEOUT_MS) as conn:
            if not explain_slots.register_connection(run_id, conn):
                return  # stopped before the EXPLAIN began
            plan_text = run_explain_analyze(conn, query)
        findings = analyze_plan(plan_text)
        _finish_run(
            run_id,
            status="done",
            plan_text=plan_text,
            execution_time_ms=extract_execution_time_ms(plan_text),
            findings=Jsonb([ExplainFinding(**f).model_dump(mode="json") for f in findings]),
        )
    except psycopg.Error as exc:
        _finish_run(run_id, status="error", error=f"Could not run EXPLAIN: {exc}")
    except Exception as exc:  # noqa: BLE001 — must never stay "pending"
        logger.exception("EXPLAIN run %s failed unexpectedly", run_id)
        try:
            _finish_run(run_id, status="error", error=f"Unexpected error: {exc}")
        except Exception:  # noqa: BLE001 — the store itself is unreachable
            logger.exception("Could not record the failure of EXPLAIN run %s", run_id)
    finally:
        explain_slots.unregister(run_id)
        if slot is not None:
            slot.release()


def fail_interrupted_explain_runs() -> int:
    """At startup: a run still pending lost its background task with the
    previous process (single worker)."""
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE explain_runs SET status = 'error', error = %s, completed_at = now() WHERE status = 'pending'",
            (INTERRUPTED_RUN_MESSAGE,),
        )
        count = cur.rowcount
        conn.commit()
    return count


@router.post("/{target_id}/explain-runs", response_model=ExplainRunOut, status_code=201)
def start_explain_run(target_id: uuid.UUID, payload: ExplainRequest, background_tasks: BackgroundTasks):
    """Starts EXPLAIN ANALYZE in the background (same read-only checks as
    POST …/explain); poll GET …/explain-runs/{run_id} or the list. Refused
    with 429, before anything is stored, when the database already has as
    many EXPLAINs going as allowed."""
    try:
        query = ensure_read_only(payload.query)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    slot = acquire_explain_slot(target_id)
    try:
        actor = current_actor()
        with store_conn() as conn, conn.cursor() as cur:
            cur.execute(
                f"INSERT INTO explain_runs (target_id, query, created_by) VALUES (%s, %s, %s) RETURNING {RUN_COLUMNS}",
                (target_id, query, actor.username if actor else None),
            )
            row = cur.fetchone()
            conn.commit()
    except BaseException:
        slot.release()
        raise
    background_tasks.add_task(_run_explain, row[0], target_id, query, slot)
    return _row_to_run(row)


@router.post("/{target_id}/explain-runs/{run_id}/stop", response_model=ExplainRunOut)
def stop_explain_run(target_id: uuid.UUID, run_id: uuid.UUID):
    """Stops a run that is still going (dba, like starting one). The row is
    marked cancelled first, so the run's own late result is dropped; then
    its statement is cancelled on the target, which also frees its slot."""
    actor = current_actor()
    who = actor.username if actor else "system"
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f"""
            UPDATE explain_runs
            SET status = 'cancelled', error = %s, completed_at = now()
            WHERE id = %s AND target_id = %s AND status = 'pending'
            RETURNING {RUN_COLUMNS}
            """,
            (f"Stopped by {who}.", run_id, target_id),
        )
        row = cur.fetchone()
        exists = row is not None
        if not exists:
            cur.execute("SELECT 1 FROM explain_runs WHERE id = %s AND target_id = %s", (run_id, target_id))
            exists = cur.fetchone() is not None
        conn.commit()

    if not exists:
        raise HTTPException(status_code=404, detail="No such EXPLAIN run (runs are kept for 30 days).")
    if row is None:
        raise HTTPException(status_code=409, detail="This EXPLAIN run has already finished.")
    explain_slots.request_stop(run_id)
    audit("stop EXPLAIN run", target_id, f"run {run_id}")
    return _row_to_run(row)


@router.get("/{target_id}/explain-runs", response_model=ExplainRunsResponse)
def list_explain_runs(target_id: uuid.UUID):
    """The newest runs first, without their plans."""
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT {LIST_COLUMNS} FROM explain_runs WHERE target_id = %s ORDER BY created_at DESC LIMIT %s",
            (target_id, LIST_LIMIT),
        )
        return ExplainRunsResponse(runs=[_row_to_run(row) for row in cur.fetchall()])


@router.get("/{target_id}/explain-runs/{run_id}", response_model=ExplainRunOut)
def get_explain_run(target_id: uuid.UUID, run_id: uuid.UUID):
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(f"SELECT {RUN_COLUMNS} FROM explain_runs WHERE id = %s AND target_id = %s", (run_id, target_id))
        row = cur.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="No such EXPLAIN run (runs are kept for 30 days).")
    return _row_to_run(row)
