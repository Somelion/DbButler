"""EXPLAIN ANALYZE as a background run with a history (routers/explain.py):
the read-only guard refuses before anything is stored, the run happens
after the response, and the row is never left pending."""

import contextlib
import uuid
from datetime import datetime, timezone

import psycopg
import pytest
from fastapi import BackgroundTasks, HTTPException

from app.routers import explain
from app.schemas import ExplainRequest

TARGET_ID = uuid.UUID("8b0f4c1e-1111-4222-8333-944455556666")
RUN_ID = uuid.UUID("11111111-2222-4333-8444-555555555555")
NOW = datetime(2026, 12, 8, tzinfo=timezone.utc)
PLAN = "Seq Scan on orders  (cost=0.00..1.00 rows=1 width=4) (actual time=0.01..0.02 rows=1 loops=1)\nExecution Time: 12.5 ms"


class FakeStore:
    def __init__(self, row=None):
        self.executed = []
        self.row = row
        self.rowcount = 0
        self.committed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return self

    def commit(self):
        self.committed = True

    def execute(self, sql, params=None):
        self.executed.append((" ".join(sql.split()), params))

    def fetchone(self):
        return self.row

    def fetchall(self):
        return [self.row] if self.row else []


def pending_row(query="SELECT 1"):
    return (RUN_ID, TARGET_ID, query, "pending", None, None, None, None, "dba1", NOW, None)


@pytest.fixture
def store(monkeypatch):
    fake = FakeStore(pending_row())
    monkeypatch.setattr(explain, "store_conn", lambda: fake)
    return fake


def test_start_stores_a_pending_run_and_runs_it_after_the_response(store):
    tasks = BackgroundTasks()
    run = explain.start_explain_run(TARGET_ID, ExplainRequest(query="SELECT 1;"), tasks)
    assert run.status == "pending" and run.id == RUN_ID
    insert_sql, params = store.executed[0]
    assert insert_sql.startswith("INSERT INTO explain_runs") and params[1] == "SELECT 1"
    assert len(tasks.tasks) == 1 and tasks.tasks[0].func is explain._run_explain


def test_a_write_is_refused_before_anything_is_stored(store):
    with pytest.raises(HTTPException) as refused:
        explain.start_explain_run(TARGET_ID, ExplainRequest(query="DELETE FROM orders"), BackgroundTasks())
    assert refused.value.status_code == 400
    assert store.executed == []


def test_finished_run_stores_plan_time_and_findings(store, monkeypatch):
    monkeypatch.setattr(explain, "connect_to_target", lambda *_a, **_k: contextlib.nullcontext(object()))
    monkeypatch.setattr(explain, "run_explain_analyze", lambda _conn, _query: PLAN)
    explain._run_explain(RUN_ID, TARGET_ID, "SELECT 1")
    update_sql, params = store.executed[-1]
    assert "status = %s" in update_sql and "AND status = 'pending'" in update_sql
    assert params[0] == "done" and params[1] == PLAN and params[2] == 12.5
    assert params[-1] == RUN_ID


def test_failed_run_records_the_error(store, monkeypatch):
    def broken(*_a, **_k):
        raise psycopg.OperationalError("connection refused")

    monkeypatch.setattr(explain, "connect_to_target", broken)
    explain._run_explain(RUN_ID, TARGET_ID, "SELECT 1")
    _sql, params = store.executed[-1]
    assert params[0] == "error" and "connection refused" in params[1]


def test_list_leaves_the_plan_out(store):
    store.row = (RUN_ID, TARGET_ID, "SELECT 1", "done", None, 12.5, None, None, "dba1", NOW, NOW, 3)
    (run,) = explain.list_explain_runs(TARGET_ID).runs
    assert run.plan_text is None and run.findings is None and run.findings_count == 3


def test_unknown_run_is_404(store):
    store.row = None
    with pytest.raises(HTTPException) as missing:
        explain.get_explain_run(TARGET_ID, RUN_ID)
    assert missing.value.status_code == 404
