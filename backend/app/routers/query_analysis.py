import logging
import uuid

from cryptography.fernet import InvalidToken
from fastapi import APIRouter, BackgroundTasks, HTTPException
from psycopg import Error as PsycopgError
from psycopg.types.json import Jsonb

from app import explain_slots
from app.ai_providers import (
    INTERRUPTED_MESSAGE,
    UNDECRYPTABLE_API_KEY_MESSAGE,
    AiProviderError,
    call_ai,
    is_cloud_provider,
)
from app.auth import current_actor
from app.crypto import decrypt
from app.db.store import store_conn
from app.query_anonymizer import anonymize_query_and_plan
from app.query_guard import ensure_read_only, run_explain_analyze
from app.routers.explain import acquire_explain_slot
from app.schemas import (
    AnonymizePreviewRequest,
    AnonymizePreviewResponse,
    QueryAnalysesResponse,
    QueryAnalysisOut,
    QueryAnalysisRequest,
)
from app.target_conn import EXPLAIN_ANALYZE_STATEMENT_TIMEOUT_MS, connect_to_target

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/targets", tags=["query-analysis"])

_COLUMNS = (
    "id, target_id, original_query, anonymize, anonymized_query, explain_plan, "
    "provider, model_name, status, ai_response, error, created_at, completed_at"
)

PROMPT_TEMPLATE = """You are a senior PostgreSQL performance engineer. Analyze the query below \
together with its EXPLAIN (ANALYZE, BUFFERS) plan.

Structure your response in exactly two parts:

## What's wrong
Plain-language diagnosis. Be specific — reference the actual plan nodes, estimated vs. actual row \
counts, and timings you see in the plan above, not generic advice. If the query is already \
well-optimized given this plan, say so plainly instead of inventing problems.

## Suggested rewrites
2-3 concrete alternative versions of this query that address the issues you found above (e.g. \
narrowing a WHERE clause, rewriting a correlated subquery as a JOIN, restructuring to allow an \
index scan, adding a covering or partial index). For each one:
- Show the rewritten SQL in a ```sql code block.
- Follow it with one sentence explaining what changed and why it should be faster.
Only reference table/column names that actually appear in the query or plan above — never invent \
one that isn't there. If no rewrite would meaningfully help, say so instead of forcing examples.

Query:
{query}

EXPLAIN (ANALYZE, BUFFERS) output:
{plan}
"""


def _row_to_out(row) -> QueryAnalysisOut:
    return QueryAnalysisOut(
        id=row[0],
        target_id=row[1],
        original_query=row[2],
        anonymize=row[3],
        anonymized_query=row[4],
        explain_plan=row[5],
        provider=row[6],
        model_name=row[7],
        status=row[8],
        ai_response=row[9],
        error=row[10],
        created_at=row[11],
        completed_at=row[12],
    )


@router.post("/{target_id}/anonymize-preview", response_model=AnonymizePreviewResponse)
def anonymize_preview(target_id: uuid.UUID, payload: AnonymizePreviewRequest):
    """Stateless preview for the modal's Anonymize toggle — shows the user
    what would be sent before they commit to Run Analysis. Nothing here is
    persisted; the actual run re-derives its own mapping independently (see
    _run_analysis below), so skipping this preview changes nothing about
    what a real analysis does."""
    try:
        with connect_to_target(target_id) as conn, conn.cursor() as cur:
            anonymized = anonymize_query_and_plan(cur, payload.query, "")
    except PsycopgError as exc:
        raise HTTPException(status_code=502, detail=f"Could not reach target: {exc}") from exc

    return AnonymizePreviewResponse(anonymized_query=anonymized.query)


@router.post("/{target_id}/query-analyses", response_model=QueryAnalysisOut, status_code=201)
def create_query_analysis(
    target_id: uuid.UUID, payload: QueryAnalysisRequest, background_tasks: BackgroundTasks
):
    try:
        ensure_read_only(payload.query)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # The analysis runs EXPLAIN ANALYZE, so it counts against the database's
    # limit of EXPLAINs going at once (429 when it's reached).
    slot = acquire_explain_slot(target_id)
    try:
        with store_conn() as conn, conn.cursor() as cur:
            # Sprint 14: a cloud provider only ever gets masked data, whatever
            # the switch said. (_run_analysis checks again, in case the provider
            # changes in between.)
            cur.execute("SELECT provider, endpoint_url FROM ai_settings WHERE id = 1")
            settings_row = cur.fetchone()
            anonymize = payload.anonymize or (settings_row is not None and is_cloud_provider(*settings_row))
            cur.execute(
                f"""
                INSERT INTO query_analyses (target_id, original_query, anonymize)
                VALUES (%s, %s, %s)
                RETURNING {_COLUMNS}
                """,
                (target_id, payload.query, anonymize),
            )
            row = cur.fetchone()
            conn.commit()
    except BaseException:
        slot.release()
        raise

    # Returns immediately; the EXPLAIN + AI call happen after the response is
    # sent, so the caller isn't blocked on however long the AI provider takes.
    background_tasks.add_task(_run_analysis, row[0], slot)
    return _row_to_out(row)


@router.get("/{target_id}/query-analyses", response_model=QueryAnalysesResponse)
def list_query_analyses(target_id: uuid.UUID):
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT {_COLUMNS} FROM query_analyses WHERE target_id = %s ORDER BY created_at DESC",
            (target_id,),
        )
        return QueryAnalysesResponse(analyses=[_row_to_out(row) for row in cur.fetchall()])


def _record_error(analysis_id: uuid.UUID, message: str, **extra_fields) -> None:
    """Fails a still-pending analysis. A row the user stopped meanwhile is
    left as it is."""
    fields ={"status": "error", "error": message, "completed_at": "now()", **extra_fields}
    set_clauses = []
    values = []
    for column, value in fields.items():
        if value == "now()":
            set_clauses.append(f"{column} = now()")
        else:
            set_clauses.append(f"{column} = %s")
            values.append(value)
    values.append(analysis_id)

    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f"UPDATE query_analyses SET {', '.join(set_clauses)} WHERE id = %s AND status = 'pending'",
            values,
        )
        conn.commit()


def _is_pending(analysis_id: uuid.UUID) -> bool:
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT status FROM query_analyses WHERE id = %s", (analysis_id,))
        row = cur.fetchone()
    return row is not None and row[0] == "pending"


@router.post("/{target_id}/query-analyses/{analysis_id}/cancel", response_model=QueryAnalysisOut)
def cancel_query_analysis(target_id: uuid.UUID, analysis_id: uuid.UUID):
    """Stops a pending analysis. A running EXPLAIN is cancelled on the
    target (which frees its slot); an AI call can't be interrupted, but the
    task checks the row before calling the AI and only ever writes to a
    pending row, so a late result is dropped."""
    actor = current_actor()
    who = actor.username if actor else "system"
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f"""
            UPDATE query_analyses
            SET status = 'cancelled', error = %s, completed_at = now()
            WHERE id = %s AND target_id = %s AND status = 'pending'
            RETURNING {_COLUMNS}
            """,
            (f"Stopped by {who}.", analysis_id, target_id),
        )
        row = cur.fetchone()
        exists = row is not None
        if not exists:
            cur.execute(
                "SELECT 1 FROM query_analyses WHERE id = %s AND target_id = %s", (analysis_id, target_id)
            )
            exists = cur.fetchone() is not None
        conn.commit()

    if not exists:
        raise HTTPException(status_code=404, detail="No such analysis.")
    if row is None:
        raise HTTPException(status_code=409, detail="This analysis has already finished.")
    explain_slots.request_stop(analysis_id)
    return _row_to_out(row)


def fail_interrupted_analyses() -> int:
    """Run once at startup: a row still 'pending' then lost its background
    task when the process stopped, and would otherwise show "Running…"
    forever. Safe because the backend runs a single worker process."""
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE query_analyses SET status = 'error', error = %s, completed_at = now() WHERE status = 'pending'",
            (INTERRUPTED_MESSAGE,),
        )
        count = cur.rowcount
        conn.commit()
    return count


def _run_analysis(analysis_id: uuid.UUID, slot: explain_slots.Slot | None = None) -> None:
    """Runs entirely outside the request/response cycle (FastAPI
    BackgroundTasks) — a one-off per user click, not a recurring job, so
    this doesn't belong in scheduler.py alongside the interval/cron jobs.

    Never leaves the row 'pending': an exception FastAPI would otherwise
    only log becomes the analysis's error, so the UI sees it. Always gives
    back the EXPLAIN slot the request took."""
    try:
        _run_analysis_steps(analysis_id, slot)
    except Exception as exc:  # noqa: BLE001 — must never leave the analysis stuck in "pending" forever
        logger.exception("AI query analysis %s failed unexpectedly", analysis_id)
        try:
            _record_error(analysis_id, f"Unexpected error: {exc}")
        except Exception:  # noqa: BLE001 — the store itself is unreachable; the log line above is all we can do
            logger.exception("Could not record the failure of AI query analysis %s", analysis_id)
    finally:
        explain_slots.unregister(analysis_id)
        if slot is not None:
            slot.release()


def _run_analysis_steps(analysis_id: uuid.UUID, slot: explain_slots.Slot | None = None) -> None:
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT target_id, original_query, anonymize, status FROM query_analyses WHERE id = %s",
            (analysis_id,),
        )
        row = cur.fetchone()
        if row is None or row[3] != "pending":
            return
        target_id, original_query, anonymize, _status = row

        cur.execute("SELECT provider, endpoint_url, model_name, encrypted_api_key FROM ai_settings WHERE id = 1")
        settings_row = cur.fetchone()

    if settings_row is None:
        _record_error(analysis_id, "AI analysis isn't set up yet. An admin can configure it in Settings → AI.")
        return
    provider, endpoint_url, model_name, encrypted_api_key = settings_row

    try:
        api_key = decrypt(encrypted_api_key) if encrypted_api_key else None
    except InvalidToken:
        _record_error(analysis_id, UNDECRYPTABLE_API_KEY_MESSAGE)
        return
    if provider == "gemini" and not api_key:
        _record_error(analysis_id, "No Gemini API key is configured. Add one in Settings.")
        return
    # Checked again here: the provider, its endpoint or what the endpoint's
    # name resolves to may have changed since the request.
    anonymize = anonymize or is_cloud_provider(provider, endpoint_url)
    if provider == "local" and not endpoint_url:
        _record_error(analysis_id, "No local model endpoint URL is configured. Add one in Settings.")
        return

    try:
        query = ensure_read_only(original_query)
    except ValueError as exc:
        _record_error(analysis_id, str(exc))
        return

    try:
        with connect_to_target(target_id, statement_timeout_ms=EXPLAIN_ANALYZE_STATEMENT_TIMEOUT_MS) as target_conn:
            if not explain_slots.register_connection(analysis_id, target_conn):
                return  # stopped before the EXPLAIN began
            plan_text = run_explain_analyze(target_conn, query)
            explain_slots.unregister(analysis_id)

            anonymized = None
            if anonymize:
                with target_conn.cursor() as cur:
                    anonymized = anonymize_query_and_plan(cur, query, plan_text)
    except Exception as exc:  # noqa: BLE001 — target unreachable, permissions, bad query, etc. all land here
        _record_error(analysis_id, f"Could not run EXPLAIN against the target: {exc}")
        return
    finally:
        # The EXPLAIN is over: the AI call that follows doesn't load the
        # database, so it doesn't hold the slot.
        if slot is not None:
            slot.release()

    query_for_ai = anonymized.query if anonymized else query
    plan_for_ai = anonymized.plan if anonymized else plan_text
    prompt = PROMPT_TEMPLATE.format(query=query_for_ai, plan=plan_for_ai)

    # Stopped while EXPLAIN ran: send nothing to the AI provider.
    if not _is_pending(analysis_id):
        return

    try:
        raw_response = call_ai(provider, api_key, endpoint_url, model_name, prompt)
    except AiProviderError as exc:
        _record_error(
            analysis_id,
            str(exc),
            anonymized_query=query_for_ai if anonymize else None,
            explain_plan=plan_text,
            prompt=prompt,
            provider=provider,
            model_name=model_name,
        )
        return

    final_response = anonymized.restore(raw_response) if anonymized else raw_response

    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            UPDATE query_analyses
            SET anonymize = %s, anonymized_query = %s, anonymization_map = %s, explain_plan = %s, prompt = %s,
                provider = %s, model_name = %s, status = 'done', ai_response = %s, completed_at = now()
            WHERE id = %s AND status = 'pending'
            """,
            (
                anonymize,
                query_for_ai if anonymize else None,
                Jsonb(anonymized.stored_map()) if anonymized else None,
                plan_text,
                prompt,
                provider,
                model_name,
                final_response,
                analysis_id,
            ),
        )
        conn.commit()
