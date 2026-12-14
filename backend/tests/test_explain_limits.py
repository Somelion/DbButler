"""EXPLAIN ANALYZE load controls (security audit 2026-12-14, H2/M6): at most
`explain_max_active` EXPLAINs going against one database at a time
(app/explain_slots.py), and a running EXPLAIN History run can be stopped,
which cancels its statement on the target. Also M8: what the AI analyses
send carries no literal values and no comments."""

import contextlib
import uuid
from datetime import datetime, timezone

import pytest
from fastapi import BackgroundTasks, HTTPException

from app import explain_slots, thresholds
from app.auth import required_role, set_current_actor
from app.query_anonymizer import anonymize_query_and_plan
from app.routers import explain, index_coverage_analysis, query_analysis
from app.schemas import ExplainRequest, QueryAnalysisRequest
from app.users import Actor

TARGET_ID = uuid.UUID("8b0f4c1e-1111-4222-8333-944455556666")
OTHER_TARGET_ID = uuid.UUID("8b0f4c1e-1111-4222-8333-000000000000")
RUN_ID = uuid.UUID("11111111-2222-4333-8444-555555555555")
NOW = datetime(2026, 12, 14, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    monkeypatch.setattr(thresholds, "_overrides", {})
    monkeypatch.setattr(thresholds, "_loaded_at", None)
    monkeypatch.setattr(explain_slots, "_active", {})
    monkeypatch.setattr(explain_slots, "_connections", {})
    monkeypatch.setattr(explain_slots, "_stopped", set())


@pytest.fixture
def as_alice():
    token = set_current_actor(Actor(username="alice", role="dba"))
    yield
    from app.auth import _current_actor

    _current_actor.reset(token)


class FakeStore:
    """store_conn() stand-in: `answer(sql, params)` is what fetchone() gives."""

    def __init__(self, answer=lambda sql, params: None):
        self.answer = answer
        self.executed = []
        self._last = None

    def __call__(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return self

    def commit(self):
        pass

    def execute(self, sql, params=()):
        sql = " ".join(sql.split())
        self.executed.append((sql, params))
        self._last = self.answer(sql, params)

    def fetchone(self):
        return self._last

    def fetchall(self):
        return []


def run_row(status="pending", error=None):
    return (RUN_ID, TARGET_ID, "SELECT 1", status, None, None, None, error, "alice", NOW, None)


class FakeConn:
    def __init__(self):
        self.cancelled = 0

    def cancel_safe(self):
        self.cancelled += 1


# --- The slots ------------------------------------------------------------------


def test_default_limit_is_two_per_database():
    assert thresholds.get("explain_max_active") == 2
    explain_slots.acquire(TARGET_ID)
    explain_slots.acquire(TARGET_ID)
    with pytest.raises(explain_slots.ExplainLimitReached):
        explain_slots.acquire(TARGET_ID)
    # Another database has its own slots.
    explain_slots.acquire(OTHER_TARGET_ID)


def test_a_released_slot_can_be_taken_again_and_release_is_idempotent():
    first = explain_slots.acquire(TARGET_ID)
    explain_slots.acquire(TARGET_ID)
    first.release()
    first.release()
    assert explain_slots.active_count(TARGET_ID) == 1
    explain_slots.acquire(TARGET_ID)
    assert explain_slots.active_count(TARGET_ID) == 2


def test_the_limit_follows_the_admin_setting(monkeypatch):
    monkeypatch.setattr(thresholds, "_overrides", {"explain_max_active": 1.0})
    explain_slots.acquire(TARGET_ID)
    with pytest.raises(explain_slots.ExplainLimitReached) as reached:
        explain_slots.acquire(TARGET_ID)
    assert reached.value.limit == 1


def test_limit_setting_is_validated():
    assert thresholds.validate({"explain_max_active": 0})
    assert thresholds.validate({"explain_max_active": 21})
    assert not thresholds.validate({"explain_max_active": 5})


def test_stop_cancels_a_running_statement():
    conn = FakeConn()
    assert explain_slots.register_connection(RUN_ID, conn)
    assert explain_slots.request_stop(RUN_ID) is True
    assert conn.cancelled == 1


def test_stop_before_the_explain_began_keeps_it_from_starting():
    assert explain_slots.request_stop(RUN_ID) is False
    assert explain_slots.register_connection(RUN_ID, FakeConn()) is False
    explain_slots.unregister(RUN_ID)
    assert explain_slots.register_connection(RUN_ID, FakeConn()) is True


# --- EXPLAIN History runs -------------------------------------------------------------


def test_start_over_the_limit_is_429_and_stores_nothing(monkeypatch):
    store = FakeStore(lambda sql, params: run_row())
    monkeypatch.setattr(explain, "store_conn", store)
    explain_slots.acquire(TARGET_ID)
    explain_slots.acquire(TARGET_ID)
    with pytest.raises(HTTPException) as refused:
        explain.start_explain_run(TARGET_ID, ExplainRequest(query="SELECT 1"), BackgroundTasks())
    assert refused.value.status_code == 429
    assert "EXPLAIN History" in refused.value.detail
    assert store.executed == []


def test_a_run_holds_its_slot_until_it_is_over(monkeypatch):
    monkeypatch.setattr(explain, "store_conn", FakeStore(lambda sql, params: run_row()))
    tasks = BackgroundTasks()
    explain.start_explain_run(TARGET_ID, ExplainRequest(query="SELECT 1"), tasks)
    assert explain_slots.active_count(TARGET_ID) == 1

    conn = FakeConn()
    seen = {}

    def fake_explain(c, _query):
        seen["registered"] = explain_slots._connections.get(RUN_ID) is c
        return "Result  (cost=0.00..0.01 rows=1 width=4)\nExecution Time: 0.1 ms"

    monkeypatch.setattr(explain, "connect_to_target", lambda *_a, **_k: contextlib.nullcontext(conn))
    monkeypatch.setattr(explain, "run_explain_analyze", fake_explain)
    task = tasks.tasks[0]
    task.func(*task.args, **task.kwargs)

    assert seen["registered"] is True
    assert explain_slots.active_count(TARGET_ID) == 0
    assert RUN_ID not in explain_slots._connections


def test_a_failed_insert_gives_the_slot_back(monkeypatch):
    def broken():
        raise RuntimeError("store down")

    monkeypatch.setattr(explain, "store_conn", broken)
    with pytest.raises(RuntimeError):
        explain.start_explain_run(TARGET_ID, ExplainRequest(query="SELECT 1"), BackgroundTasks())
    assert explain_slots.active_count(TARGET_ID) == 0


def test_the_inline_explain_counts_too(monkeypatch):
    explain_slots.acquire(TARGET_ID)
    explain_slots.acquire(TARGET_ID)
    with pytest.raises(HTTPException) as refused:
        explain.explain_query(TARGET_ID, ExplainRequest(query="SELECT 1"))
    assert refused.value.status_code == 429


def test_stop_marks_the_run_cancelled_and_cancels_its_statement(monkeypatch, as_alice):
    def answer(sql, params):
        if sql.startswith("UPDATE explain_runs SET status = 'cancelled'"):
            return run_row("cancelled", params[0])
        return None

    store = FakeStore(answer)
    monkeypatch.setattr(explain, "store_conn", store)
    conn = FakeConn()
    explain_slots.register_connection(RUN_ID, conn)

    run = explain.stop_explain_run(TARGET_ID, RUN_ID)

    assert run.status == "cancelled" and run.error == "Stopped by alice."
    sql, params = store.executed[0]
    assert "status = 'pending'" in sql and params[1:] == (RUN_ID, TARGET_ID)
    assert conn.cancelled == 1


def test_a_stopped_runs_late_result_is_dropped(monkeypatch):
    store = FakeStore()
    monkeypatch.setattr(explain, "store_conn", store)
    monkeypatch.setattr(explain, "connect_to_target", lambda *_a, **_k: contextlib.nullcontext(FakeConn()))
    explain_slots.request_stop(RUN_ID)  # stopped before its EXPLAIN began
    called = []
    monkeypatch.setattr(explain, "run_explain_analyze", lambda *_a: called.append(1))
    slot = explain_slots.acquire(TARGET_ID)

    explain._run_explain(RUN_ID, TARGET_ID, "SELECT 1", slot)

    assert called == []
    assert store.executed == []
    assert explain_slots.active_count(TARGET_ID) == 0


def test_stop_on_a_finished_run_is_409_and_unknown_is_404(monkeypatch, as_alice):
    monkeypatch.setattr(
        explain, "store_conn", FakeStore(lambda sql, _p: (1,) if sql.startswith("SELECT 1 FROM explain_runs") else None)
    )
    with pytest.raises(HTTPException) as finished:
        explain.stop_explain_run(TARGET_ID, RUN_ID)
    assert finished.value.status_code == 409

    monkeypatch.setattr(explain, "store_conn", FakeStore())
    with pytest.raises(HTTPException) as missing:
        explain.stop_explain_run(TARGET_ID, RUN_ID)
    assert missing.value.status_code == 404


def test_stop_route_is_registered_and_needs_dba():
    [route] = [
        r for r in explain.router.routes if getattr(r, "path", "") == "/api/targets/{target_id}/explain-runs/{run_id}/stop"
    ]
    assert route.methods == {"POST"}
    assert required_role(route.endpoint, "POST") == "dba"


# --- AI query analysis ----------------------------------------------------------------


def test_query_analysis_over_the_limit_is_429(monkeypatch):
    store = FakeStore()
    monkeypatch.setattr(query_analysis, "store_conn", store)
    explain_slots.acquire(TARGET_ID)
    explain_slots.acquire(TARGET_ID)
    with pytest.raises(HTTPException) as refused:
        query_analysis.create_query_analysis(TARGET_ID, QueryAnalysisRequest(query="SELECT 1"), BackgroundTasks())
    assert refused.value.status_code == 429
    assert store.executed == []


def test_query_analysis_hands_its_slot_to_the_task(monkeypatch):
    def answer(sql, _params):
        if sql.startswith("INSERT INTO query_analyses"):
            return (RUN_ID, TARGET_ID, "SELECT 1", False, None, None, None, None, "pending", None, None, NOW, None)
        return None

    monkeypatch.setattr(query_analysis, "store_conn", FakeStore(answer))
    tasks = BackgroundTasks()
    query_analysis.create_query_analysis(TARGET_ID, QueryAnalysisRequest(query="SELECT 1"), tasks)
    assert explain_slots.active_count(TARGET_ID) == 1
    (task,) = tasks.tasks
    slot = task.args[1]
    assert isinstance(slot, explain_slots.Slot)

    # The row is gone by the time the task runs: it ends, and frees the slot.
    task.func(*task.args, **task.kwargs)
    assert explain_slots.active_count(TARGET_ID) == 0


def test_stopping_an_analysis_cancels_its_explain(monkeypatch, as_alice):
    def answer(sql, params):
        if sql.startswith("UPDATE query_analyses SET status = 'cancelled'"):
            return (RUN_ID, TARGET_ID, "SELECT 1", True, None, None, None, None, "cancelled", None, params[0], NOW, NOW)
        return None

    monkeypatch.setattr(query_analysis, "store_conn", FakeStore(answer))
    conn = FakeConn()
    explain_slots.register_connection(RUN_ID, conn)
    query_analysis.cancel_query_analysis(TARGET_ID, RUN_ID)
    assert conn.cancelled == 1


# --- M8: nothing real reaches the AI ---------------------------------------------------


class CatalogCursor:
    """The target cursor build_identifier_map reads the catalog through."""

    def __init__(self, rows):
        self.rows = rows

    def execute(self, *_args):
        pass

    def fetchall(self):
        return self.rows


def test_analysed_query_loses_its_comments_and_literals():
    query = "/* user=alice@example.com */ SELECT * FROM orders WHERE email = 'bob@example.com' -- ticket 4711\n AND id = 42"
    masked = anonymize_query_and_plan(CatalogCursor([("public", "orders", "r", "email")]), query, "")
    for secret in ("alice@example.com", "bob@example.com", "4711", "42", "orders", "email"):
        assert secret not in masked.query
    assert masked.restore("'str_1'") == "'bob@example.com'"


def test_index_coverage_prompt_has_no_literals_or_comments(monkeypatch):
    def answer(sql, _params):
        if sql.startswith("SELECT target_id, schema_name"):
            return (TARGET_ID, "public", "orders", "orders_idx")
        if sql.startswith("SELECT provider"):
            return ("gemini", None, "gemini-2.5-flash", "token")
        return None

    monkeypatch.setattr(index_coverage_analysis, "store_conn", FakeStore(answer))
    monkeypatch.setattr(index_coverage_analysis, "decrypt", lambda _t: "key")

    class FakeTargetConn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def cursor(self):
            return self

        def execute(self, *_args):
            pass

        def fetchall(self):
            return []

    monkeypatch.setattr(index_coverage_analysis, "connect_to_target", lambda *_a, **_k: FakeTargetConn())
    index_row = ("public", "orders", "orders_idx", "btree", False, ["customer_id", "status"], {"table_relname": "orders"})
    monkeypatch.setattr(index_coverage_analysis, "fetch_index_rows", lambda _cur: [index_row])
    monkeypatch.setattr(
        index_coverage_analysis,
        "queries_referencing_table",
        lambda *_a: [
            "/* traceparent='00-abc', user='carol@example.com' */ "
            "SELECT status FROM orders WHERE customer_id = 9876 AND note = 'secret note'"
        ],
    )
    monkeypatch.setattr(
        index_coverage_analysis,
        "build_identifier_map",
        lambda *_a: {"orders": "table_1", "customer_id": "column_1", "status": "column_2", "orders_idx": "index_1"},
    )
    prompts = []

    def fake_ai(_provider, _key, _url, _model, prompt):
        prompts.append(prompt)
        return "Looks fine; num_1 is a typical customer."

    monkeypatch.setattr(index_coverage_analysis, "call_ai", fake_ai)

    index_coverage_analysis._run_covering_analysis(RUN_ID)

    (prompt,) = prompts
    for secret in ("carol@example.com", "traceparent", "9876", "secret note", "customer_id", "orders"):
        assert secret not in prompt
    assert "column_1 = num_1" in prompt
