"""AI analysis background jobs never stay 'pending', and a pending query
analysis can be stopped. Nothing here connects to a database: a fake store
records the SQL and answers the few SELECTs the jobs make."""

import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

import pytest
from cryptography.fernet import InvalidToken
from fastapi import HTTPException

from app.ai_providers import INTERRUPTED_MESSAGE, UNDECRYPTABLE_API_KEY_MESSAGE
from app.auth import set_current_actor
from app.routers import index_coverage_analysis, query_analysis
from app.users import Actor

TARGET_ID = uuid.UUID("8b0f4c1e-1111-4222-8333-944455556666")
ANALYSIS_ID = uuid.UUID("2c9d7f00-aaaa-4bbb-8ccc-dddddddddddd")


class FakeStore:
    """store_conn() stand-in. `answer(sql, params)` returns the row
    fetchone() gives for that statement (None by default)."""

    def __init__(self, answer=lambda sql, params: None, rowcount=0):
        self.answer = answer
        self.rowcount = rowcount
        self.executed: list[tuple[str, tuple]] = []
        self._last = None

    def __call__(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return self

    def execute(self, sql, params=()):
        self.executed.append((" ".join(sql.split()), tuple(params)))
        self._last = self.answer(" ".join(sql.split()), params)

    def fetchone(self):
        return self._last

    def commit(self):
        pass

    def updates(self):
        return [(sql, params) for sql, params in self.executed if sql.startswith("UPDATE")]


def _pending_query_row_then(settings_row, later_status="pending"):
    def answer(sql, _params):
        if sql.startswith("SELECT target_id, original_query"):
            return (TARGET_ID, "SELECT 1", False, "pending")
        if sql.startswith("SELECT provider"):
            return settings_row
        if sql.startswith("SELECT status FROM query_analyses"):
            return (later_status,)
        return None

    return answer


@contextmanager
def _fake_target(*_args, **_kwargs):
    yield object()


# --- Query analysis: never stuck ------------------------------------------------


def test_undecryptable_api_key_becomes_the_error(monkeypatch):
    store = FakeStore(_pending_query_row_then(("gemini", None, "gemini-2.5-flash", "stale-token")))
    monkeypatch.setattr(query_analysis, "store_conn", store)

    def bad_decrypt(_token):
        raise InvalidToken

    monkeypatch.setattr(query_analysis, "decrypt", bad_decrypt)

    query_analysis._run_analysis(ANALYSIS_ID)

    [(sql, params)] = store.updates()
    assert "status = %s" in sql and "AND status = 'pending'" in sql
    assert params[0] == "error" and params[1] == UNDECRYPTABLE_API_KEY_MESSAGE


def test_unexpected_exception_is_recorded_not_swallowed(monkeypatch):
    store = FakeStore(_pending_query_row_then(("local", "http://ollama:11434/v1/chat/completions", "m", None)))
    monkeypatch.setattr(query_analysis, "store_conn", store)

    def boom(_query):
        raise RuntimeError("boom")

    monkeypatch.setattr(query_analysis, "ensure_read_only", boom)

    query_analysis._run_analysis(ANALYSIS_ID)

    [(_sql, params)] = store.updates()
    assert params[:2] == ("error", "Unexpected error: boom")


def test_missing_ai_settings_row_is_an_error_not_a_crash(monkeypatch):
    store = FakeStore(_pending_query_row_then(None))
    monkeypatch.setattr(query_analysis, "store_conn", store)

    query_analysis._run_analysis(ANALYSIS_ID)

    [(_sql, params)] = store.updates()
    assert params[0] == "error" and "Settings → AI" in params[1]


def test_store_outage_while_recording_the_failure_does_not_raise(monkeypatch):
    def broken_store():
        raise ConnectionError("store down")

    monkeypatch.setattr(query_analysis, "store_conn", broken_store)

    query_analysis._run_analysis(ANALYSIS_ID)  # logged, never raised


def test_already_stopped_row_is_left_alone(monkeypatch):
    def answer(sql, _params):
        if sql.startswith("SELECT target_id, original_query"):
            return (TARGET_ID, "SELECT 1", False, "cancelled")
        return None

    store = FakeStore(answer)
    monkeypatch.setattr(query_analysis, "store_conn", store)

    query_analysis._run_analysis(ANALYSIS_ID)

    assert store.updates() == []
    assert len(store.executed) == 1


def test_stopped_during_explain_never_calls_the_ai(monkeypatch):
    store = FakeStore(
        _pending_query_row_then(("local", "http://ollama:11434/v1/chat/completions", "m", None), "cancelled")
    )
    monkeypatch.setattr(query_analysis, "store_conn", store)
    monkeypatch.setattr(query_analysis, "connect_to_target", _fake_target)
    monkeypatch.setattr(query_analysis, "run_explain_analyze", lambda _conn, _query: "Seq Scan")

    def must_not_call(*_args):
        raise AssertionError("the AI must not be called for a stopped analysis")

    monkeypatch.setattr(query_analysis, "call_ai", must_not_call)

    query_analysis._run_analysis(ANALYSIS_ID)

    assert store.updates() == []


def test_finished_analysis_only_overwrites_a_pending_row(monkeypatch):
    store = FakeStore(_pending_query_row_then(("local", "http://ollama:11434/v1/chat/completions", "m", None)))
    monkeypatch.setattr(query_analysis, "store_conn", store)
    monkeypatch.setattr(query_analysis, "connect_to_target", _fake_target)
    monkeypatch.setattr(query_analysis, "run_explain_analyze", lambda _conn, _query: "Seq Scan")
    monkeypatch.setattr(query_analysis, "call_ai", lambda *_args: "## What's wrong\nNothing.")

    query_analysis._run_analysis(ANALYSIS_ID)

    [(sql, _params)] = store.updates()
    assert "status = 'done'" in sql and "AND status = 'pending'" in sql


# --- Query analysis: Stop ---------------------------------------------------------


def _row(status, error=None):
    created = datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc)
    return (ANALYSIS_ID, TARGET_ID, "SELECT 1", True, None, None, None, None, status, None, error, created, created)


@pytest.fixture
def as_alice():
    token = set_current_actor(Actor(username="alice", role="dba"))
    yield
    from app.auth import _current_actor

    _current_actor.reset(token)


def test_stop_marks_a_pending_analysis_cancelled(monkeypatch, as_alice):
    def answer(sql, params):
        if sql.startswith("UPDATE query_analyses SET status = 'cancelled'"):
            return _row("cancelled", params[0])
        return None

    store = FakeStore(answer)
    monkeypatch.setattr(query_analysis, "store_conn", store)

    out = query_analysis.cancel_query_analysis(TARGET_ID, ANALYSIS_ID)

    assert out.status == "cancelled"
    assert out.error == "Stopped by alice."
    [(sql, params)] = store.executed
    assert "status = 'pending'" in sql and params[1:] == (ANALYSIS_ID, TARGET_ID)


def test_stop_on_a_finished_analysis_is_409(monkeypatch, as_alice):
    def answer(sql, _params):
        return (1,) if sql.startswith("SELECT 1 FROM query_analyses") else None

    monkeypatch.setattr(query_analysis, "store_conn", FakeStore(answer))

    with pytest.raises(HTTPException) as exc:
        query_analysis.cancel_query_analysis(TARGET_ID, ANALYSIS_ID)
    assert exc.value.status_code == 409


def test_stop_on_an_unknown_analysis_is_404(monkeypatch, as_alice):
    monkeypatch.setattr(query_analysis, "store_conn", FakeStore())

    with pytest.raises(HTTPException) as exc:
        query_analysis.cancel_query_analysis(TARGET_ID, ANALYSIS_ID)
    assert exc.value.status_code == 404


def test_stop_route_is_registered_and_needs_dba():
    import app.main as main_module
    from app.auth import required_role

    assert main_module.query_analysis_router is query_analysis.router
    [route] = [
        r
        for r in query_analysis.router.routes
        if getattr(r, "path", "") == "/api/targets/{target_id}/query-analyses/{analysis_id}/cancel"
    ]
    assert route.methods == {"POST"}
    assert required_role(route.endpoint, "POST") == "dba"


# --- Startup sweep ------------------------------------------------------------------


@pytest.mark.parametrize("module, table", [(query_analysis, "query_analyses"), (index_coverage_analysis, "index_coverage_analyses")])
def test_startup_fails_analyses_left_pending_by_a_restart(monkeypatch, module, table):
    store = FakeStore(rowcount=2)
    monkeypatch.setattr(module, "store_conn", store)

    assert module.fail_interrupted_analyses() == 2

    [(sql, params)] = store.executed
    assert sql.startswith(f"UPDATE {table} SET status = 'error'") and sql.endswith("WHERE status = 'pending'")
    assert params == (INTERRUPTED_MESSAGE,)


# --- Index coverage analysis: same guards ---------------------------------------------


def _pending_coverage_row_then(settings_row):
    def answer(sql, _params):
        if sql.startswith("SELECT target_id, schema_name"):
            return (TARGET_ID, "public", "orders", "orders_idx")
        if sql.startswith("SELECT provider"):
            return settings_row
        return None

    return answer


def test_coverage_undecryptable_api_key_becomes_the_error(monkeypatch):
    store = FakeStore(_pending_coverage_row_then(("gemini", None, "gemini-2.5-flash", "stale-token")))
    monkeypatch.setattr(index_coverage_analysis, "store_conn", store)

    def bad_decrypt(_token):
        raise InvalidToken

    monkeypatch.setattr(index_coverage_analysis, "decrypt", bad_decrypt)

    index_coverage_analysis._run_covering_analysis(ANALYSIS_ID)

    [(_sql, params)] = store.updates()
    assert params[:2] == ("error", UNDECRYPTABLE_API_KEY_MESSAGE)


def test_coverage_unexpected_exception_is_recorded(monkeypatch):
    store = FakeStore(
        _pending_coverage_row_then(("local", "http://ollama:11434/v1/chat/completions", "m", None))
    )
    monkeypatch.setattr(index_coverage_analysis, "store_conn", store)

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

    # The target step has its own catch; break the step after it instead.
    index_row = ("public", "orders", "orders_idx", "btree", False, ["a", "b"], {"table_relname": "orders"})
    monkeypatch.setattr(index_coverage_analysis, "fetch_index_rows", lambda _cur: [index_row])
    monkeypatch.setattr(index_coverage_analysis, "queries_referencing_table", lambda *_a: [])
    monkeypatch.setattr(index_coverage_analysis, "build_identifier_map", lambda *_a: {})

    def boom(*_args):
        raise RuntimeError("boom")

    monkeypatch.setattr(index_coverage_analysis, "anonymize_text", boom)

    index_coverage_analysis._run_covering_analysis(ANALYSIS_ID)

    [(_sql, params)] = store.updates()
    assert params[:2] == ("error", "Unexpected error: boom")
