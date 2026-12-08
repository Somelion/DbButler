import uuid

import psycopg
from fastapi import APIRouter, HTTPException

from app.explain_analysis import analyze_plan, extract_execution_time_ms
from app.param_hints import build_hints, parse_single_statement
from app.query_guard import ensure_read_only, run_explain_analyze
from app.schemas import (
    ExplainFinding,
    ExplainRequest,
    ExplainResponse,
    ParamHintOut,
    ParamHintsRequest,
    ParamHintsResponse,
)
from app.target_conn import EXPLAIN_ANALYZE_STATEMENT_TIMEOUT_MS, connect_to_target

router = APIRouter(prefix="/api/targets", tags=["explain"])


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
        with connect_to_target(target_id, statement_timeout_ms=EXPLAIN_ANALYZE_STATEMENT_TIMEOUT_MS) as conn:
            plan_text = run_explain_analyze(conn, query)
    except psycopg.Error as exc:
        raise HTTPException(status_code=502, detail=f"Could not run EXPLAIN: {exc}") from exc

    findings = [ExplainFinding(**finding) for finding in analyze_plan(plan_text)]
    return ExplainResponse(
        plan_text=plan_text,
        execution_time_ms=extract_execution_time_ms(plan_text),
        findings=findings,
    )
