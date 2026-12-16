"""In-app assistant (Sprint 16): "why was it slow at 03:12?".

Runs as a background job, like the Time Machine's "Explain this window":
POST starts it, GET polls it. dba and admin only (the default for a POST),
because it's an AI run. The result includes the facts that were sent, so
the user sees exactly what left DbButler.
"""

import logging
import math
import threading
import uuid
from datetime import datetime, timedelta, timezone

from cryptography.fernet import InvalidToken
from fastapi import APIRouter, BackgroundTasks, HTTPException

from app import mcp_tools
from app.ai_providers import AiProviderError, call_ai, is_cloud_provider
from app.assistant import (
    ASSISTANT_PROMPT,
    annotate_answer,
    build_facts,
    findings_text,
    index_suggestions,
    question_window,
    top_queries_text,
)
from app.crypto import decrypt
from app.db.store import store_conn
from app.logging_setup import audit
from app.routers.timeline import build_window_facts, mask_facts_for_cloud
from app.routers.what_if import run_what_if
from app.schemas import AssistantIndexCheck, AssistantRequest, AssistantResponse, IndexCandidate, WhatIfRequest

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/targets", tags=["assistant"])

JOB_TTL = timedelta(hours=1)
WHAT_IF_HOURS = 168
# Separates the question from the facts while both are masked in one pass.
_SEPARATOR = "\n=====\n"

_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()


def _prune(now: datetime) -> None:
    with _jobs_lock:
        for job_id in [j for j, job in _jobs.items() if now - job["created"] > JOB_TTL]:
            del _jobs[job_id]


def _view(job_id: str, job: dict) -> AssistantResponse:
    fields = (
        "status",
        "answer",
        "window_start",
        "window_end",
        "facts",
        "provider",
        "masked",
        "index_checks",
        "error",
    )
    return AssistantResponse(job_id=job_id, **{key: job[key] for key in fields if key in job})


def _finish(job_id: str, **fields) -> None:
    with _jobs_lock:
        if job_id in _jobs:
            _jobs[job_id].update(fields)


def _ai_settings():
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT provider, endpoint_url, model_name, encrypted_api_key FROM ai_settings WHERE id = 1")
        row = cur.fetchone()
    if row is None:
        raise HTTPException(status_code=409, detail="No AI provider is configured. An admin can set one up in Settings.")
    provider, endpoint_url, _model, encrypted_api_key = row
    if provider == "gemini" and not encrypted_api_key:
        raise HTTPException(status_code=409, detail="No Gemini API key is configured. An admin can add one in Settings.")
    if provider == "local" and not endpoint_url:
        raise HTTPException(status_code=409, detail="No local model endpoint is configured. An admin can add one in Settings.")
    return row


@router.post("/{target_id}/assistant", response_model=AssistantResponse)
def ask_assistant(target_id: uuid.UUID, request: AssistantRequest, background_tasks: BackgroundTasks):
    settings_row = _ai_settings()
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT 1 FROM targets WHERE id = %s", (target_id,))
        if cur.fetchone() is None:
            raise HTTPException(status_code=404, detail="Target not found")
    now = datetime.now(timezone.utc)
    window = question_window(request.question, now, request.tz_offset_minutes)
    _prune(now)
    job_id = uuid.uuid4().hex
    with _jobs_lock:
        _jobs[job_id] = {
            "status": "pending",
            "created": now,
            "target_id": target_id,
            "window_start": window.start,
            "window_end": window.end,
            "provider": settings_row[0],
            "masked": is_cloud_provider(settings_row[0], settings_row[1]),
        }
    audit("ask the assistant", target_id, f"provider {settings_row[0]}")
    background_tasks.add_task(_run, job_id, target_id, request.question, window, settings_row)
    return _view(job_id, _jobs[job_id])


@router.get("/{target_id}/assistant/{job_id}", response_model=AssistantResponse)
def get_assistant_job(target_id: uuid.UUID, job_id: str):
    with _jobs_lock:
        job = _jobs.get(job_id)
    if job is None or job["target_id"] != target_id:
        raise HTTPException(status_code=404, detail="This answer has expired or doesn't exist.")
    return _view(job_id, job)


def gather_facts(target_id: uuid.UUID, window, application_names: set) -> str:
    timeline = build_window_facts(target_id, window.start, window.end, application_names)
    hours = max(1, min(720, math.ceil((datetime.now(timezone.utc) - window.start).total_seconds() / 3600)))
    reference = str(target_id)
    top = mcp_tools.get_top_queries({"target": reference, "order_by": "total_time", "hours": hours, "limit": 10})
    findings = mcp_tools.list_findings({"target": reference, "status": "open", "severity": "any", "limit": 10})
    return build_facts(window, timeline, top_queries_text(top), findings_text(findings))


def check_indexes(target_id: uuid.UUID, answer: str) -> tuple[str, list[AssistantIndexCheck]]:
    """Costs each index the answer suggests with HypoPG (the What-if
    workbench, read-only) and notes the verdict next to it."""
    suggestions = index_suggestions(answer)
    if not suggestions:
        return answer, []
    candidates = [IndexCandidate(schema_name=s.schema_name, table_name=s.table_name, columns=list(s.columns)) for s in suggestions]
    verdicts: list[tuple] = []
    checks: list[AssistantIndexCheck] = []
    failure = ""
    try:
        result = run_what_if(target_id, WhatIfRequest(candidates=candidates, hours=WHAT_IF_HOURS))
    except HTTPException as exc:
        result, failure = None, str(exc.detail)
    except Exception as exc:  # noqa: BLE001 — the answer is still worth showing without the check
        result, failure = None, str(exc)
    for index, suggestion in enumerate(suggestions):
        if result is None or not result.hypopg_installed:
            message = (result.message if result is not None else failure) or "HypoPG isn't available."
            verdicts.append((suggestion, "not_checked", None))
            checks.append(AssistantIndexCheck(ddl=suggestion.text, verdict="not_checked", message=message))
            continue
        candidate = result.candidates[index]
        verdict = "error" if candidate.error else candidate.verdict
        verdicts.append((suggestion, verdict, candidate.weighted_improvement_pct))
        checks.append(
            AssistantIndexCheck(
                ddl=suggestion.text,
                verdict=verdict,
                weighted_improvement_pct=candidate.weighted_improvement_pct,
                message=candidate.error,
            )
        )
    return annotate_answer(answer, verdicts), checks


def _run(job_id: str, target_id: uuid.UUID, question: str, window, settings_row) -> None:
    provider, endpoint_url, model_name, encrypted_api_key = settings_row
    application_names: set[str] = set()
    try:
        facts = gather_facts(target_id, window, application_names)
    except Exception as exc:  # noqa: BLE001 — reported to the waiting screen
        logger.exception("assistant %s: gathering facts for target %s failed", job_id, target_id)
        _finish(job_id, status="error", error=f"Couldn't gather the facts: {exc}")
        return

    masked = None
    sent_question, sent_facts = question, facts
    if is_cloud_provider(provider, endpoint_url):
        try:
            masked = mask_facts_for_cloud(target_id, f"{question}{_SEPARATOR}{facts}", application_names)
        except Exception as exc:  # noqa: BLE001 — unmasked facts must never be sent instead
            _finish(
                job_id,
                status="error",
                error="An AI provider outside your network only gets masked data, and masking needs this database's table names — it couldn't "
                f"be reached ({exc}). Nothing was sent.",
            )
            return
        sent_question, _, sent_facts = masked.text.partition(_SEPARATOR)

    try:
        api_key = decrypt(encrypted_api_key) if encrypted_api_key else None
        answer = call_ai(
            provider,
            api_key,
            endpoint_url,
            model_name,
            ASSISTANT_PROMPT.format(question=sent_question, facts=sent_facts),
        )
        if masked is not None:
            answer = masked.restore(answer)
    except InvalidToken:
        _finish(
            job_id,
            status="error",
            facts=sent_facts,
            error="The stored AI API key can no longer be decrypted (SECRET_KEY changed?) — an admin must re-enter it.",
        )
        return
    except AiProviderError as exc:
        _finish(job_id, status="error", error=str(exc), facts=sent_facts)
        return
    except Exception as exc:  # noqa: BLE001 — must never leave the screen waiting forever
        logger.exception("assistant %s for target %s failed unexpectedly", job_id, target_id)
        _finish(job_id, status="error", error=f"Unexpected error: {exc}", facts=sent_facts)
        return

    answer, checks = check_indexes(target_id, answer.strip())
    _finish(job_id, status="done", answer=answer, facts=sent_facts, index_checks=checks)
