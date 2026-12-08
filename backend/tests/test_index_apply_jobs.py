"""Index Advisor Apply as a background job: a long REINDEX or CONCURRENTLY
build outlives the UI proxy's 60 s timeout, so the screen starts a job and
polls it. Refusals come back before the job starts; the run itself keeps
the user who started it."""

import contextlib
import uuid

import pytest
from fastapi import BackgroundTasks, HTTPException

from app import auth
from app.routers import index_advisor
from app.safe_actions import ActionPlanError
from app.schemas import ActionRunResult, ApplyIndexFindingRequest
from app.users import Actor

TARGET_ID = uuid.UUID("8b0f4c1e-1111-4222-8333-944455556666")
DDL = "REINDEX INDEX CONCURRENTLY public.orders_note_idx;"


class FakeCursor:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeConn(FakeCursor):
    def cursor(self):
        return FakeCursor()


@pytest.fixture
def fakes(monkeypatch):
    monkeypatch.setattr(index_advisor, "_apply_jobs", {})
    monkeypatch.setattr(index_advisor, "ensure_writable", lambda *_args: None)
    monkeypatch.setattr(index_advisor, "_resolve_index_apply_ddl", lambda *_args: (DDL, "index-bloat-public-x"))
    monkeypatch.setattr(index_advisor, "connect_to_target", lambda *_a, **_k: contextlib.nullcontext(FakeConn()))
    monkeypatch.setattr(index_advisor, "plan_statements", lambda cur, statements: statements)
    runs = []

    def fake_run(target_id, statements, finding_id, ddl):
        runs.append((target_id, statements, finding_id, auth.current_actor()))
        return ActionRunResult(ok=True, message="Applied.", steps=[])

    monkeypatch.setattr(index_advisor, "_run_index_apply", fake_run)
    return runs


def start(tasks=None):
    return index_advisor.start_index_apply_job(
        TARGET_ID, ApplyIndexFindingRequest(finding_id="index-bloat-public-x"), tasks or BackgroundTasks()
    )


def test_job_runs_in_the_background_and_reports_the_result(fakes):
    actor = Actor(user_id=uuid.uuid4(), username="dba1", role="dba", kind="user")
    token = auth.set_current_actor(actor)
    try:
        tasks = BackgroundTasks()
        job = start(tasks)
    finally:
        auth.reset_current_actor(token)
    assert job.status == "running" and job.statements == [DDL.rstrip(";")]
    assert fakes == []  # nothing ran yet: it's after the response

    for task in tasks.tasks:
        task.func(*task.args, **task.kwargs)
    (run,) = fakes
    assert run[3] is actor  # the user who started it, though outside the request
    done = index_advisor.get_index_apply_job(TARGET_ID, job.job_id)
    assert done.status == "done" and done.result.ok and done.finished_at is not None


def test_a_running_job_for_the_same_finding_is_reused(fakes):
    first = start()
    assert start().job_id == first.job_id


def test_failure_is_reported_on_the_job(fakes, monkeypatch):
    def failing(*_args):
        raise HTTPException(status_code=502, detail="Could not apply this change: disk full")

    monkeypatch.setattr(index_advisor, "_run_index_apply", failing)
    tasks = BackgroundTasks()
    job = start(tasks)
    for task in tasks.tasks:
        task.func(*task.args, **task.kwargs)
    failed = index_advisor.get_index_apply_job(TARGET_ID, job.job_id)
    assert failed.status == "error" and "disk full" in failed.error


def test_unplannable_statement_is_refused_before_the_job(fakes, monkeypatch):
    def refuse(*_args):
        raise ActionPlanError("REINDEX … CONCURRENTLY needs PostgreSQL 12 or newer.")

    monkeypatch.setattr(index_advisor, "plan_statements", refuse)
    with pytest.raises(HTTPException) as refused:
        start()
    assert refused.value.status_code == 400
    assert index_advisor._apply_jobs == {}


def test_unknown_or_other_targets_job_is_404(fakes):
    job = start()
    with pytest.raises(HTTPException):
        index_advisor.get_index_apply_job(uuid.uuid4(), job.job_id)
    with pytest.raises(HTTPException):
        index_advisor.get_index_apply_job(TARGET_ID, "nope")
