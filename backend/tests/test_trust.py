"""Sprint 9 (Trust): the dead-row size floor, physical bloat, rollback DDL
for dropped indexes, and per-target read-only mode. Nothing here connects
to a database: fake cursors and a stubbed store stand in."""

import os
import uuid
from datetime import datetime, timezone

import psycopg
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import app.main as main_module
from app import applied_actions, read_only
from app.bloat_estimate import (
    Bloat,
    find_bloated_indexes,
    find_table_bloat,
    index_bloat_severity,
    table_bloat_severity,
)
from app.main import app
from app.routers import applied_actions as applied_actions_router
from app.severity import dead_rows_severity
from app.sql_ident import ALLOWED_APPLY_STATEMENT, ROLLBACK_ALLOWED_STATEMENT, concurrent_rollback_ddl

MB = 1024 * 1024
TARGET_ID = uuid.UUID("8b0f4c1e-1111-4222-8333-944455556666")


# --- Dead rows floor ----------------------------------------------------------


def test_tiny_table_full_of_dead_rows_stays_healthy():
    # 15 of 20 rows dead: 75%, but nothing worth a red tile.
    assert dead_rows_severity(75.0, 15, 16 * 1024) == "healthy"


def test_small_table_with_many_dead_rows_stays_healthy():
    assert dead_rows_severity(99.0, 50_000, 2 * MB) == "healthy"


def test_large_table_keeps_the_percentage_thresholds():
    assert dead_rows_severity(15.0, 200_000, 500 * MB) == "attention"
    assert dead_rows_severity(60.0, 200_000, 500 * MB) == "critical"
    assert dead_rows_severity(5.0, 200_000, 500 * MB) == "healthy"


def test_unknown_size_falls_back_to_the_row_floor():
    assert dead_rows_severity(60.0, 5_000, None) == "critical"
    assert dead_rows_severity(60.0, 500, None) == "healthy"


# --- Physical bloat ------------------------------------------------------------


def test_job_lock_pattern_is_bloat_even_with_no_dead_rows():
    # A handful of live rows in a 40 MB file: the ShedLock pattern.
    bloat = Bloat(real_bytes=40 * MB, bloat_bytes=39 * MB, bloat_pct=97.5, method="estimate")
    assert table_bloat_severity(bloat) == "attention"
    [finding] = find_table_bloat("public", "job_locks", bloat, "bloat")
    assert finding["id"] == "table-bloat-public-job_locks"
    assert "39.0 MB" in finding["summary"]
    action = finding["suggested_action"]
    assert "pg_repack" in action and "VACUUM FULL" in action and "ACCESS EXCLUSIVE" in action
    assert action.startswith("VACUUM won't help")


def test_bloat_on_a_small_table_is_ignored():
    bloat = Bloat(real_bytes=2 * MB, bloat_bytes=int(1.9 * MB), bloat_pct=95.0, method="estimate")
    assert table_bloat_severity(bloat) == "healthy"
    assert find_table_bloat("public", "tiny", bloat, "bloat") == []


def test_critical_bloat_needs_both_share_and_size():
    assert table_bloat_severity(Bloat(10 * 1024 * MB, 7 * 1024 * MB, 70.0, "estimate")) == "critical"
    assert table_bloat_severity(Bloat(200 * MB, 140 * MB, 70.0, "estimate")) == "attention"
    assert table_bloat_severity(None) == "unknown"


def test_index_bloat_finding_suggests_a_reindex_apply_can_run():
    rows = [("public", "orders", 'Orders "idx"', 100 * MB, 60 * MB, 60.0)]
    [finding] = find_bloated_indexes(rows)
    assert finding["recommended_ddl"] == 'REINDEX INDEX CONCURRENTLY public."Orders ""idx""";'
    assert ALLOWED_APPLY_STATEMENT.match(finding["recommended_ddl"])
    # Only the CONCURRENTLY form: a plain REINDEX blocks writes.
    assert not ALLOWED_APPLY_STATEMENT.match('REINDEX INDEX public."Orders ""idx""";')
    assert not ALLOWED_APPLY_STATEMENT.match("REINDEX TABLE CONCURRENTLY public.orders;")
    assert index_bloat_severity(100 * MB, 30 * MB, 30.0) == "healthy"


# --- Rollback DDL --------------------------------------------------------------


@pytest.mark.parametrize(
    ("definition", "expected"),
    [
        (
            "CREATE INDEX orders_note_idx ON public.orders USING btree (note)",
            "CREATE INDEX CONCURRENTLY orders_note_idx ON public.orders USING btree (note);",
        ),
        (
            "CREATE UNIQUE INDEX u ON s.t USING btree (a) WHERE (a > 0)",
            "CREATE UNIQUE INDEX CONCURRENTLY u ON s.t USING btree (a) WHERE (a > 0);",
        ),
        ("ALTER TABLE t ADD COLUMN x int", None),
        (None, None),
    ],
)
def test_concurrent_rollback_ddl(definition, expected):
    result = concurrent_rollback_ddl(definition)
    assert result == expected
    if result:
        assert ROLLBACK_ALLOWED_STATEMENT.match(result)


class FakeTargetCursor:
    def __init__(self, definition_row, fail_drop=False):
        self.definition_row = definition_row
        self.fail_drop = fail_drop
        self.executed = []
        self._result = None

    def execute(self, sql, params=None):
        self.executed.append(sql.strip().split()[0])
        if sql.strip().startswith("DROP"):
            if self.fail_drop:
                raise psycopg.errors.LockNotAvailable("lock timeout")
            return
        self._result = self.definition_row

    def fetchone(self):
        return self._result


@pytest.fixture
def recorded(monkeypatch):
    events = []
    monkeypatch.setattr(applied_actions, "_record_pending", lambda *args: events.append(("pending", args)) or "a1")
    monkeypatch.setattr(applied_actions, "_set_status", lambda action_id, status, error=None: events.append((status, error)))
    return events


def test_drop_saves_the_definition_before_dropping(recorded):
    cur = FakeTargetCursor(("orders", "CREATE INDEX old_idx ON public.orders USING btree (note)", 8192))
    table = applied_actions.drop_index_with_rollback(
        cur, TARGET_ID, "public", "old_idx", "DROP INDEX CONCURRENTLY public.old_idx", "unused-index-public-old_idx"
    )
    assert table == "orders"
    assert cur.executed == ["SELECT", "DROP"]
    (kind, args), (status, _error) = recorded
    assert kind == "pending" and status == "applied"
    assert "CREATE INDEX CONCURRENTLY old_idx ON public.orders USING btree (note);" in args


def test_failed_drop_is_recorded_as_failed(recorded):
    cur = FakeTargetCursor(("orders", "CREATE INDEX old_idx ON public.orders USING btree (note)", 8192), fail_drop=True)
    with pytest.raises(psycopg.Error):
        applied_actions.drop_index_with_rollback(cur, TARGET_ID, "public", "old_idx", "DROP INDEX CONCURRENTLY public.old_idx")
    assert [event[0] for event in recorded] == ["pending", "failed"]


def test_store_failure_means_nothing_is_dropped(monkeypatch):
    def broken(*_args):
        raise psycopg.OperationalError("store down")

    monkeypatch.setattr(applied_actions, "_record_pending", broken)
    cur = FakeTargetCursor(("orders", "CREATE INDEX old_idx ON public.orders USING btree (note)", 8192))
    with pytest.raises(psycopg.OperationalError):
        applied_actions.drop_index_with_rollback(cur, TARGET_ID, "public", "old_idx", "DROP INDEX CONCURRENTLY public.old_idx")
    assert "DROP" not in cur.executed


class FakeStore:
    def __init__(self, row):
        self.row = row

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return self

    def execute(self, *_args):
        pass

    def fetchone(self):
        return self.row

    def commit(self):
        pass


def _action_row(rollback_ddl, status="applied"):
    now = datetime(2026, 11, 24, tzinfo=timezone.utc)
    return (
        uuid.uuid4(), "drop_index", "public", "orders", "old_idx", "DROP INDEX CONCURRENTLY public.old_idx",
        rollback_ddl, 8192, None, status, None, now, None, "alice", True, "The index is gone.", None,
    )


def test_undo_refuses_anything_but_create_index_concurrently(monkeypatch):
    monkeypatch.setattr(applied_actions_router, "ensure_writable", lambda *_args: None)
    monkeypatch.setattr(applied_actions_router, "store_conn", lambda: FakeStore(_action_row("DROP TABLE orders;")))
    with pytest.raises(HTTPException) as refused:
        applied_actions_router.undo_applied_action(TARGET_ID, uuid.uuid4())
    assert refused.value.status_code == 400


def test_undo_refuses_an_already_undone_change(monkeypatch):
    row = _action_row("CREATE INDEX CONCURRENTLY old_idx ON public.orders (note);", status="undone")
    monkeypatch.setattr(applied_actions_router, "ensure_writable", lambda *_args: None)
    monkeypatch.setattr(applied_actions_router, "store_conn", lambda: FakeStore(row))
    with pytest.raises(HTTPException) as refused:
        applied_actions_router.undo_applied_action(TARGET_ID, uuid.uuid4())
    assert refused.value.status_code == 409


# --- Read-only mode -------------------------------------------------------------

client = TestClient(app)
AUTH = {"Authorization": f"Bearer {os.environ['AUTH_TOKEN']}"}
TABLE = {"schema_name": "public", "table_name": "orders"}
SOME_ID = "11111111-2222-4333-8444-555555555555"

WRITE_ENDPOINTS = [
    (f"/api/targets/{TARGET_ID}/activity/123/cancel", None),
    (f"/api/targets/{TARGET_ID}/activity/123/terminate", None),
    (f"/api/targets/{TARGET_ID}/maintenance/analyze", TABLE),
    (f"/api/targets/{TARGET_ID}/maintenance/vacuum", TABLE),
    (f"/api/targets/{TARGET_ID}/maintenance/reset-table-stats", TABLE),
    (f"/api/targets/{TARGET_ID}/maintenance/reset-query-stats", None),
    (f"/api/targets/{TARGET_ID}/maintenance/analyze-schema", {"schema_name": "public"}),
    (f"/api/targets/{TARGET_ID}/maintenance/vacuum-schema", {"schema_name": "public"}),
    (f"/api/targets/{TARGET_ID}/index-advisor/apply", {"finding_id": "unused-index-public-old_idx"}),
    (f"/api/targets/{TARGET_ID}/index-advisor/apply-jobs", {"finding_id": "unused-index-public-old_idx"}),
    (f"/api/targets/{TARGET_ID}/index-testing/{SOME_ID}/drop", None),
    (f"/api/targets/{TARGET_ID}/table-health/apply", {**TABLE, "finding_id": "x"}),
    (f"/api/targets/{TARGET_ID}/applied-actions/{SOME_ID}/undo", None),
]


@pytest.mark.parametrize(("path", "body"), WRITE_ENDPOINTS)
def test_read_only_target_refuses_every_write(monkeypatch, path, body):
    monkeypatch.setattr(read_only, "is_read_only", lambda _target_id: True)
    response = client.post(path, headers=AUTH, json=body)
    assert response.status_code == 403, response.text
    assert "read-only" in response.json()["detail"]


def test_every_write_route_is_in_the_read_only_list():
    """A new POST route that changes the target must be added to
    WRITE_ENDPOINTS (and call ensure_writable); a new read-style POST goes
    in the known list below."""
    known_non_writes = {
        "/api/targets", "/api/targets/test", "/api/targets/schemas", "/api/targets/{target_id}/test",
        "/api/targets/{target_id}/advisor/archive", "/api/targets/{target_id}/explain",
        # Only PREPAREs the query (never runs it), in a rolled-back READ ONLY transaction.
        "/api/targets/{target_id}/param-hints",
        # EXPLAIN in the background: the same read-only guard as …/explain.
        "/api/targets/{target_id}/explain-runs",
        "/api/targets/{target_id}/hardware-profile", "/api/targets/{target_id}/index-coverage-analyses",
        "/api/targets/{target_id}/pgbouncer/test", "/api/targets/{target_id}/pgbouncer",
        "/api/targets/{target_id}/pgbouncer/retest", "/api/targets/{target_id}/anonymize-preview",
        "/api/targets/{target_id}/query-analyses", "/api/targets/{target_id}/reports",
        "/api/targets/{target_id}/table-health/deep-scan", "/api/targets/{target_id}/timeline/explain",
        "/api/targets/{target_id}/what-if", "/api/targets/{target_id}/migration-lint",
        # Sprint 14/15: where host metrics, logs and backup status come from
        # (DbButler's own setup), and a log upload (read into the store).
        "/api/targets/{target_id}/host-source/test", "/api/targets/{target_id}/log-source/test",
        "/api/targets/{target_id}/backup-source/test", "/api/targets/{target_id}/server-logs/upload",
        # Sprint 11: snooze/acknowledge in bulk and maintenance windows live in
        # the store only.
        "/api/targets/{target_id}/finding-states/bulk", "/api/targets/{target_id}/maintenance-windows",
        # Sprint 16: previews read the catalog only; the assistant is an AI run.
        "/api/targets/{target_id}/index-advisor/preview", "/api/targets/{target_id}/table-health/preview",
        "/api/targets/{target_id}/assistant",
        # Stopping an AI analysis or an EXPLAIN run updates its row in the
        # store and cancels DbButler's own read-only EXPLAIN on the target.
        "/api/targets/{target_id}/query-analyses/{analysis_id}/cancel",
        "/api/targets/{target_id}/explain-runs/{run_id}/stop",
    }
    covered = {path.replace(str(TARGET_ID), "{target_id}") for path, _body in WRITE_ENDPOINTS}
    covered = {p.replace("/123/", "/{pid}/").replace(SOME_ID, "{id}") for p in covered}
    # FastAPI 0.16x keeps an included router as one private entry in
    # app.routes: read the routes from the routers main.py includes.
    routers = [value for name, value in vars(main_module).items() if name.endswith("_router")]
    routes = [route for router in routers for route in router.routes]
    assert len(routes) > 100
    for route in routes:
        path = getattr(route, "path", "")
        if "POST" not in getattr(route, "methods", set()) or not path.startswith("/api/targets"):
            continue
        normalised = path.replace("{tracked_id}", "{id}").replace("{action_id}", "{id}")
        assert normalised in covered or path in known_non_writes, f"{path}: add it to WRITE_ENDPOINTS or known_non_writes"
