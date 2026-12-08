"""Sprint 16 (Team and fleet): local users and roles, the audit log, the
safe-action pipeline, the fleet page and config diff, and the assistant's
pure helpers. Nothing here needs a database."""

import os
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient

import app.main as main_module
from app import auth, safe_actions, users
from app.assistant import annotate_answer, index_suggestions, question_window
from app.auth import SESSION_COOKIE, current_actor, required_role, set_current_actor
from app.fleet import SettingRow, diff_extensions, diff_settings, eol_status, fleet_health, format_setting, pg_major
from app.logging_setup import audit
from app.main import app
from app.users import Actor

client = TestClient(app)
TOKEN = {"Authorization": f"Bearer {os.environ['AUTH_TOKEN']}"}
TARGET_ID = uuid.UUID("11111111-2222-4333-8444-555555555555")
MIGRATIONS = Path(__file__).resolve().parents[1] / "app" / "db" / "migrations"


# --- Passwords and sessions -----------------------------------------------------


def test_password_hash_round_trip_and_format():
    stored = users.hash_password("correct horse battery", n=2**10)
    assert stored.startswith("scrypt$1024$8$1$")
    assert users.verify_password("correct horse battery", stored)
    assert not users.verify_password("correct horse batterY", stored)
    assert users.hash_password("same", n=2**10) != users.hash_password("same", n=2**10)  # salted


def test_verify_password_survives_garbage_and_unknown_users():
    assert not users.verify_password("x", "md5$abc")
    assert not users.verify_password("x", "scrypt$not$a$hash")
    assert not users.verify_password("x", None)  # unknown user: same work, always False


@pytest.mark.parametrize(
    ("password", "ok"),
    [("short", False), ("aaaaaaaaaaaaaaa", False), ("alice-the-admin", False), ("a long passphrase", True)],
)
def test_password_rules(password, ok):
    assert (users.password_problem(password, "alice-the-admin") is None) is ok


def test_login_lockout_after_repeated_failures():
    name = f"guess-{uuid.uuid4()}"
    for _ in range(users.MAX_FAILED_LOGINS - 1):
        users.record_login_failure(name, now=100.0)
    assert users.login_locked_for(name, now=100.0) == 0
    users.record_login_failure(name, now=100.0)
    assert users.login_locked_for(name, now=101.0) == users.LOCKOUT_SECONDS - 1
    assert users.login_locked_for(name, now=100.0 + users.LOCKOUT_SECONDS + 1) == 0
    users.clear_login_failures(name)
    assert users.login_locked_for(name, now=100.0) == 0


def test_session_idle_and_absolute_expiry():
    now = datetime(2026, 11, 25, 12, tzinfo=timezone.utc)
    later = now + timedelta(hours=8)
    assert users.session_is_live(now - timedelta(minutes=5), later, now)
    assert not users.session_is_live(now - timedelta(minutes=users.settings.session_idle_minutes), later, now)
    assert not users.session_is_live(now, now, now)


class FakeUserStore:
    """Enough of the store for bootstrap_admin: a users count and an insert."""

    def __init__(self, existing=0):
        self.existing = existing
        self.inserted = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return self

    def commit(self):
        pass

    def execute(self, sql, params=None):
        self.sql = sql
        if sql.lstrip().startswith("INSERT"):
            self.inserted.append(params)

    def fetchone(self):
        if self.sql.lstrip().startswith("SELECT count"):
            return (self.existing,)
        username, display_name, role, password_hash, must_change = self.inserted[-1]
        now = datetime(2026, 11, 25, tzinfo=timezone.utc)
        return (uuid.uuid4(), username, display_name, role, False, must_change, now, now, None)


def test_default_admin_is_admin_admin_and_may_keep_it(monkeypatch):
    store = FakeUserStore()
    monkeypatch.setattr(users, "store_conn", lambda: store)
    monkeypatch.setattr(users.settings, "admin_username", "")
    monkeypatch.setattr(users.settings, "admin_password", "")
    users.bootstrap_admin()
    ((username, _display, role, password_hash, must_change),) = store.inserted
    assert (username, role, must_change) == ("admin", "admin", False)
    assert users.verify_password("admin", password_hash)


def test_admin_from_env_wins_and_nothing_happens_once_users_exist(monkeypatch):
    store = FakeUserStore()
    monkeypatch.setattr(users, "store_conn", lambda: store)
    monkeypatch.setattr(users.settings, "admin_username", "ops")
    monkeypatch.setattr(users.settings, "admin_password", "a long passphrase")
    users.bootstrap_admin()
    assert [(p[0], p[4]) for p in store.inserted] == [("ops", False)]

    # A refused env password never leaves an install nobody can log in to.
    refused = FakeUserStore()
    monkeypatch.setattr(users, "store_conn", lambda: refused)
    monkeypatch.setattr(users.settings, "admin_password", "short")
    users.bootstrap_admin()
    assert [p[0] for p in refused.inserted] == ["admin"]

    existing = FakeUserStore(existing=1)
    monkeypatch.setattr(users, "store_conn", lambda: existing)
    users.bootstrap_admin()
    assert existing.inserted == []


# --- Roles ----------------------------------------------------------------------

VIEWER = Actor(username="vera", role="viewer", user_id=uuid.uuid4())
DBA = Actor(username="dan", role="dba", user_id=uuid.uuid4())
ADMIN = Actor(username="ada", role="admin", user_id=uuid.uuid4())
COOKIE = {"Cookie": f"{SESSION_COOKIE}=abc", auth.CSRF_HEADER: "1"}


def _as(monkeypatch, actor):
    monkeypatch.setattr(auth, "actor_for_session", lambda _token: actor)


def all_routes():
    """Every route object. FastAPI 0.16x keeps an included router as one
    private entry in app.routes, so the routes are read from the routers
    main.py includes (each already carries its prefix), plus the app's own."""
    routers = [value for name, value in vars(main_module).items() if name.endswith("_router")]
    return [*app.router.routes, *(route for router in routers for route in router.routes)]


def _routes():
    for route in all_routes():
        path = getattr(route, "path", "")
        if not path.startswith("/api/") or path.startswith("/api/auth/") or path in ("/api/mcp", "/api/version"):
            continue
        for method in getattr(route, "methods", set()) - {"HEAD", "OPTIONS"}:
            yield method, path, route


ADMIN_ONLY = {
    ("POST", "/api/targets"),
    ("PATCH", "/api/targets/{target_id}"),
    ("DELETE", "/api/targets/{target_id}"),
    ("POST", "/api/targets/test"),
    ("POST", "/api/targets/schemas"),
    ("POST", "/api/targets/{target_id}/test"),
    ("PUT", "/api/ai/settings"),
    ("PUT", "/api/alerts/settings"),
    ("POST", "/api/alerts/test"),
    ("PUT", "/api/thresholds"),
    ("PUT", "/api/scheduler/jobs/{job_name}"),
    ("POST", "/api/targets/{target_id}/pgbouncer/test"),
    ("POST", "/api/targets/{target_id}/pgbouncer"),
    ("POST", "/api/targets/{target_id}/pgbouncer/retest"),
    ("DELETE", "/api/targets/{target_id}/pgbouncer"),
    ("POST", "/api/targets/{target_id}/host-source/test"),
    ("PUT", "/api/targets/{target_id}/host-source"),
    ("DELETE", "/api/targets/{target_id}/host-source"),
    ("POST", "/api/targets/{target_id}/log-source/test"),
    ("PUT", "/api/targets/{target_id}/log-source"),
    ("DELETE", "/api/targets/{target_id}/log-source"),
    ("POST", "/api/targets/{target_id}/backup-source/test"),
    ("PUT", "/api/targets/{target_id}/backup-source"),
    ("DELETE", "/api/targets/{target_id}/backup-source"),
    ("GET", "/api/users"),
    ("POST", "/api/users"),
    ("PATCH", "/api/users/{user_id}"),
    ("POST", "/api/users/{user_id}/reset-password"),
}
# The only non-GET routes a viewer may call: they read, or change only what
# that person sees (UX3: putting off a warning for themselves).
VIEWER_POSTS = {
    ("POST", "/api/migration-lint"),
    ("POST", "/api/targets/{target_id}/what-if"),
    ("PUT", "/api/targets/{target_id}/notices/{notice}/snooze"),
    ("DELETE", "/api/targets/{target_id}/notices/{notice}/snooze"),
    # UX4: each user's own Dashboard layout.
    ("PUT", "/api/dashboard-settings"),
}


def test_every_route_has_the_intended_role():
    routes = list(_routes())
    assert len(routes) > 100
    seen_admin, wrong = set(), []
    for method, path, route in routes:
        role = required_role(route.endpoint, method)
        if (method, path) in ADMIN_ONLY:
            expected = "admin"
            seen_admin.add((method, path))
        elif method == "GET" or (method, path) in VIEWER_POSTS:
            expected = "viewer"
        else:
            expected = "dba"  # every other write and every AI run
        if role != expected:
            wrong.append((method, path, role))
    assert wrong == []
    assert ADMIN_ONLY - seen_admin == set()


def test_viewer_gets_403_on_every_write_and_ai_route(monkeypatch):
    _as(monkeypatch, VIEWER)
    checked = 0
    for method, path, _route in _routes():
        if method == "GET" or (method, path) in VIEWER_POSTS:
            continue
        checked += 1
        url = path.replace("{target_id}", str(TARGET_ID)).replace("{user_id}", str(TARGET_ID))
        url = url.replace("{job_name}", "collection_cycle").replace("{pid}", "1")
        url = url.replace("{tracked_id}", str(TARGET_ID)).replace("{action_id}", str(TARGET_ID))
        url = url.replace("{finding_id}", "f").replace("{window_id}", str(TARGET_ID))
        response = client.request(method, url, headers=COOKIE, json={})
        assert response.status_code == 403, (method, path, response.text)
    assert checked > 50


def test_dba_can_write_but_not_change_settings(monkeypatch):
    _as(monkeypatch, DBA)
    response = client.put("/api/ai/settings", headers=COOKIE, json={})
    assert response.status_code == 403
    assert "admin" in response.json()["detail"]
    assert client.get("/api/auth/check", headers=COOKIE).json()["role"] == "dba"


def test_cookie_writes_need_the_request_header(monkeypatch):
    _as(monkeypatch, ADMIN)
    response = client.post(f"/api/targets/{TARGET_ID}/activity/1/cancel", headers={"Cookie": f"{SESSION_COOKIE}=abc"})
    assert response.status_code == 403
    assert response.json()["detail"] == "Missing request header."


def test_ended_session_is_a_401(monkeypatch):
    _as(monkeypatch, None)
    assert client.get("/api/auth/check", headers=COOKIE).status_code == 401
    assert client.get("/api/auth/check").status_code == 401


def test_must_change_password_blocks_everything_else(monkeypatch):
    _as(monkeypatch, Actor(username="new", role="admin", user_id=uuid.uuid4(), must_change_password=True))
    response = client.get("/api/auth/check", headers=COOKIE)
    assert response.status_code == 403
    assert "password" in response.json()["detail"]


def test_api_token_acts_as_admin():
    assert client.get("/api/auth/check", headers=TOKEN).json()["role"] == "admin"


def test_login_routes_need_the_request_header():
    assert client.post("/api/auth/login", json={"username": "a", "password": "b"}).status_code == 403
    assert client.post("/api/auth/logout").status_code == 403


# --- Audit log -------------------------------------------------------------------


def test_audit_rows_carry_the_acting_user(audit_rows):
    token = set_current_actor(DBA)
    try:
        audit("apply index finding", TARGET_ID, "unused-index-x", applied_action_id=TARGET_ID)
        audit("undo change", TARGET_ID, error="refused: connection is in read-only mode")
        audit("terminate session", str(TARGET_ID), "pid 1", RuntimeError("no such session"))
    finally:
        auth._current_actor.reset(token)
    assert [(r["username"], r["actor_kind"], r["result"]) for r in audit_rows] == [
        ("dan", "user", "ok"),
        ("dan", "user", "refused"),
        ("dan", "user", "failed"),
    ]
    assert audit_rows[0]["applied_action_id"] == TARGET_ID
    assert audit_rows[2]["error"] == "no such session"


def test_audit_outside_a_request_is_the_system(audit_rows):
    assert current_actor() is None
    audit("weekly report", None)
    assert audit_rows[-1]["username"] == "system"


def test_audit_never_fails_the_action(monkeypatch):
    from app import logging_setup

    def broken(_row):
        raise psycopg.OperationalError("store down")

    monkeypatch.setattr(logging_setup, "write_audit_row", broken)
    audit("cancel query", TARGET_ID, "pid 1")  # no exception


# --- Safe-action pipeline -----------------------------------------------------------


class FakeCursor:
    """Answers the catalog lookups safe_actions makes, by query."""

    def __init__(self, answers=None, fail_on=None):
        self.answers = answers or {}
        self.fail_on = fail_on
        self.executed = []
        self._row = None

    def execute(self, sql, params=None):
        self.executed.append(" ".join(sql.split())[:40])
        if self.fail_on and sql.strip().startswith(self.fail_on):
            raise psycopg.errors.LockNotAvailable("lock timeout")
        self._row = None
        for marker, row in self.answers.items():
            if marker in sql:
                self._row = row(params) if callable(row) else row
                return

    def fetchone(self):
        return self._row


def test_plan_create_index_saves_a_drop_as_rollback():
    cur = FakeCursor({"to_regclass": ("public",)})
    (step,) = safe_actions.plan_statements(cur, ["CREATE INDEX CONCURRENTLY idx_o ON orders (customer_id)"])
    assert step.kind == "create_index"
    assert (step.schema_name, step.table_name, step.object_name) == ("public", "orders", "idx_o")
    assert step.rollback == "DROP INDEX CONCURRENTLY public.idx_o;"


def test_plan_drop_index_saves_the_definition():
    cur = FakeCursor({"pg_get_indexdef": ("orders", "CREATE INDEX old_idx ON public.orders USING btree (note)", 8192)})
    (step,) = safe_actions.plan_statements(cur, ["DROP INDEX CONCURRENTLY public.old_idx;"])
    assert step.rollback == "CREATE INDEX CONCURRENTLY old_idx ON public.orders USING btree (note);"
    assert step.object_bytes == 8192


def test_plan_drop_of_a_missing_index_is_refused():
    with pytest.raises(safe_actions.ActionPlanError):
        safe_actions.plan_statements(FakeCursor(), ["DROP INDEX CONCURRENTLY public.gone;"])


def test_plan_statistics_target_rollback_reads_the_current_value():
    cur = FakeCursor({"attstattarget": (None,)})  # NULL = default on PostgreSQL 17
    steps = safe_actions.plan_statements(
        cur, ["ALTER TABLE public.orders ALTER COLUMN status SET STATISTICS 500", "ANALYZE public.orders"]
    )
    assert steps[0].rollback == "ALTER TABLE public.orders ALTER COLUMN status SET STATISTICS -1;"
    assert steps[1].kind == "analyze" and steps[1].rollback is None


def test_plan_storage_parameters_restore_or_reset():
    cur = FakeCursor({"reloptions": (["fillfactor=90"],)})
    (step,) = safe_actions.plan_statements(
        cur, ["ALTER TABLE public.jobs SET (fillfactor = 70, autovacuum_vacuum_scale_factor = 0.02);"]
    )
    assert step.rollback == "ALTER TABLE public.jobs SET (fillfactor = 90), RESET (autovacuum_vacuum_scale_factor);"


REINDEX_ANSWERS = {
    "server_version_num": (170002,),
    "pg_get_indexdef": ("orders", "CREATE INDEX orders_note_idx ON public.orders USING btree (note)", 80 * 1024 * 1024),
}


def test_plan_reindex_has_nothing_to_undo():
    cur = FakeCursor(REINDEX_ANSWERS)
    (step,) = safe_actions.plan_statements(cur, ["REINDEX INDEX CONCURRENTLY public.orders_note_idx;"])
    assert step.kind == "reindex" and step.rollback is None
    assert (step.schema_name, step.table_name, step.object_name) == ("public", "orders", "orders_note_idx")
    preview = safe_actions.action_preview([step])
    assert preview.reversible
    assert any("orders_note_idx_ccnew" in note for note in preview.notes)


def test_plan_reindex_needs_postgres_12():
    cur = FakeCursor({**REINDEX_ANSWERS, "server_version_num": (110022,)})
    with pytest.raises(safe_actions.ActionPlanError, match="PostgreSQL 12"):
        safe_actions.plan_statements(cur, ["REINDEX INDEX CONCURRENTLY public.orders_note_idx;"])


def test_plan_reindex_of_a_missing_index_is_refused():
    cur = FakeCursor({"server_version_num": (170002,)})
    with pytest.raises(safe_actions.ActionPlanError):
        safe_actions.plan_statements(cur, ["REINDEX INDEX CONCURRENTLY public.gone;"])


def test_run_reindex_reports_the_new_size(recorded):
    cur = FakeCursor({**REINDEX_ANSWERS, "indisvalid": (True,)})
    steps = safe_actions.plan_statements(cur, ["REINDEX INDEX CONCURRENTLY public.orders_note_idx;"])
    (result,) = safe_actions.run_steps(cur, TARGET_ID, steps, "index-bloat-public-orders_note_idx")
    # Nothing to undo, so no applied_actions row (like ANALYZE).
    assert recorded == []
    assert result.verified is True and "rebuilt" in result.verify_message and "→" in result.verify_message


def test_plan_refuses_anything_else():
    with pytest.raises(safe_actions.ActionPlanError):
        safe_actions.plan_statements(FakeCursor(), ["DROP TABLE public.orders"])


@pytest.mark.parametrize(
    ("statement", "allowed"),
    [
        ("CREATE INDEX CONCURRENTLY i ON public.t (a);", True),
        ("DROP INDEX CONCURRENTLY public.i;", True),
        ("ALTER TABLE public.t ALTER COLUMN a SET STATISTICS -1;", True),
        ("ALTER TABLE public.t SET (fillfactor = 90), RESET (x);", True),
        ("ALTER TABLE public.t RESET (fillfactor);", True),
        ("DROP TABLE public.t;", False),
        ("ALTER TABLE public.t DROP COLUMN a;", False),
    ],
)
def test_rollback_statement_allow_list(statement, allowed):
    assert bool(safe_actions.ROLLBACK_STATEMENT.match(statement)) is allowed


@pytest.fixture
def recorded(monkeypatch):
    events = []
    monkeypatch.setattr(safe_actions, "_record_pending", lambda *args: events.append("pending") or uuid.uuid4())
    monkeypatch.setattr(safe_actions, "_finish", lambda _id, status, *_rest: events.append(status))
    return events


def test_run_saves_rollback_first_then_verifies(recorded):
    cur = FakeCursor({"indisvalid": (True,), "to_regclass": ("public",)})
    steps = safe_actions.plan_statements(cur, ["CREATE INDEX CONCURRENTLY idx_o ON orders (customer_id)"])
    (result,) = safe_actions.run_steps(cur, TARGET_ID, steps, "missing-index-x")
    assert recorded == ["pending", "applied"]
    assert result.verified is True
    created = next(i for i, sql in enumerate(cur.executed) if sql.startswith("CREATE INDEX"))
    assert "indisvalid" in cur.executed[created + 1]


def test_run_flags_an_invalid_index(recorded):
    cur = FakeCursor({"indisvalid": (False,), "to_regclass": ("public",)})
    steps = safe_actions.plan_statements(cur, ["CREATE INDEX CONCURRENTLY idx_o ON orders (customer_id)"])
    (result,) = safe_actions.run_steps(cur, TARGET_ID, steps, None)
    assert result.verified is False and "INVALID" in result.verify_message
    assert safe_actions.action_run_result([result]).ok is False


def test_failed_statement_stops_the_run(recorded):
    cur = FakeCursor({"pg_get_indexdef": ("t", "CREATE INDEX a ON public.t USING btree (x)", 1)}, fail_on="DROP")
    steps = safe_actions.plan_statements(cur, ["DROP INDEX CONCURRENTLY public.a", "DROP INDEX CONCURRENTLY public.b"])
    with pytest.raises(safe_actions.StepFailed) as failed:
        safe_actions.run_steps(cur, TARGET_ID, steps, None)
    assert failed.value.done == []
    assert recorded == ["pending", "failed"]


def test_store_failure_means_nothing_runs(monkeypatch):
    def broken(*_args):
        raise psycopg.OperationalError("store down")

    monkeypatch.setattr(safe_actions, "_record_pending", broken)
    cur = FakeCursor({"pg_get_indexdef": ("t", "CREATE INDEX a ON public.t USING btree (x)", 1)})
    steps = safe_actions.plan_statements(cur, ["DROP INDEX CONCURRENTLY public.a"])
    with pytest.raises(psycopg.OperationalError):
        safe_actions.run_steps(cur, TARGET_ID, steps, None)
    assert not any(sql.startswith("DROP") for sql in cur.executed)


def test_preview_lists_rollbacks_and_checks():
    cur = FakeCursor({"pg_get_indexdef": ("t", "CREATE INDEX a ON public.t USING btree (x)", 1)})
    preview = safe_actions.action_preview(safe_actions.plan_statements(cur, ["DROP INDEX CONCURRENTLY public.a"]))
    assert preview.reversible
    assert preview.steps[0].verify == "The index public.a is gone."
    assert preview.notes


# --- Fleet and config diff ----------------------------------------------------------

NOW = datetime(2026, 11, 25, 12, tzinfo=timezone.utc)


@pytest.mark.parametrize(("text", "major"), [("16.4", 16), ("17beta1", 17), ("9.6.24", 9), (None, None), ("", None)])
def test_pg_major(text, major):
    assert pg_major(text) == major


def test_eol_status():
    today = date(2026, 11, 25)
    assert eol_status(13, today) == ("2025-11-13", "eol")
    assert eol_status(15, today)[1] == "supported"
    assert eol_status(15, date(2027, 9, 1))[1] == "ending"
    assert eol_status(11, today) == (None, "eol")
    assert eol_status(None, today) == (None, "unknown")


def test_fleet_health():
    fresh = NOW - timedelta(minutes=1)
    base = {"active": True, "last_test_ok": True, "now": NOW}
    assert fleet_health(**base, last_beat_at=fresh, last_beat_status="ok", critical=0, attention=0) == ("healthy", True)
    assert fleet_health(**base, last_beat_at=fresh, last_beat_status="ok", critical=0, attention=2)[0] == "attention"
    assert fleet_health(**base, last_beat_at=fresh, last_beat_status="ok", critical=1, attention=0)[0] == "critical"
    assert fleet_health(**base, last_beat_at=fresh, last_beat_status="unreachable", critical=0, attention=0) == (
        "critical",
        False,
    )
    stale = NOW - timedelta(hours=2)
    assert fleet_health(**base, last_beat_at=stale, last_beat_status="ok", critical=0, attention=0) == ("unknown", None)
    paused = {**base, "active": False}
    assert fleet_health(**paused, last_beat_at=fresh, last_beat_status="ok", critical=1, attention=0)[0] == "unknown"


@pytest.mark.parametrize(
    ("setting", "unit", "shown"),
    [("16384", "8kB", "128MB"), ("4096", "kB", "4MB"), ("200", "ms", "200ms"), ("on", None, "on"), ("-1", "kB", "-1")],
)
def test_format_setting(setting, unit, shown):
    assert format_setting(setting, unit) == shown


def _setting(name, value, source="configuration file", unit=None):
    return SettingRow(name, value, unit, source, "Resource Usage")


def test_diff_settings_lists_configured_differences_only():
    left = [
        _setting("shared_buffers", "16384", unit="8kB"),
        _setting("work_mem", "4096", unit="kB"),
        _setting("max_connections", "100", source="default"),
        _setting("data_directory", "/a"),
        _setting("primary_conninfo", "host=a password=secret"),
        _setting("search_path", "app", source="session"),
    ]
    right = [
        _setting("shared_buffers", "32768", unit="8kB"),
        _setting("work_mem", "4096", unit="kB"),
        _setting("max_connections", "100", source="default"),
        _setting("data_directory", "/b"),
        _setting("primary_conninfo", "host=b password=other"),
        _setting("search_path", "public", source="session"),
    ]
    rows, same = diff_settings(left, right)
    by_name = {row["name"]: row for row in rows}
    assert set(by_name) == {"shared_buffers", "primary_conninfo"}
    assert (by_name["shared_buffers"]["left"], by_name["shared_buffers"]["right"]) == ("128MB", "256MB")
    assert by_name["primary_conninfo"]["hidden"] and by_name["primary_conninfo"]["left"] == "(set)"
    assert "secret" not in str(rows)
    assert same == 1  # work_mem


def test_diff_extensions():
    assert diff_extensions({"pg_stat_statements": "1.10", "hypopg": "1.4"}, {"pg_stat_statements": "1.11"}) == [
        {"name": "hypopg", "left": "1.4", "right": None},
        {"name": "pg_stat_statements", "left": "1.10", "right": "1.11"},
    ]


# --- Assistant ----------------------------------------------------------------------


def test_question_window_reads_a_clock_time_in_the_users_zone():
    now = datetime(2026, 11, 25, 10, 0, tzinfo=timezone.utc)  # 12:00 in UTC+2
    window = question_window("why was it slow at 03:12?", now, tz_offset_minutes=120)
    assert window.start == datetime(2026, 11, 25, 0, 57, tzinfo=timezone.utc)
    assert window.end == datetime(2026, 11, 25, 1, 27, tzinfo=timezone.utc)


def test_question_window_time_still_ahead_means_yesterday():
    now = datetime(2026, 11, 25, 1, 0, tzinfo=timezone.utc)
    window = question_window("what happened at 23:30", now)
    assert window.start.date() == date(2026, 11, 24)


def test_question_window_last_hours_and_default():
    now = datetime(2026, 11, 25, 10, 0, tzinfo=timezone.utc)
    assert question_window("anything odd in the last 3 hours?", now).start == now - timedelta(hours=3)
    assert question_window("is it healthy?", now).start == now - timedelta(hours=1)
    assert question_window("the past day", now).start == now - timedelta(days=1)


def test_index_suggestions_and_annotation():
    answer = (
        "Add this:\nCREATE INDEX CONCURRENTLY ON public.orders (customer_id, created_at);\n"
        "and maybe CREATE INDEX ON orders ((lower(email)));\n"
        "CREATE INDEX CONCURRENTLY ON public.orders (customer_id, created_at);"
    )
    found = index_suggestions(answer)
    assert len(found) == 1
    assert (found[0].schema_name, found[0].table_name, found[0].columns) == ("public", "orders", ("customer_id", "created_at"))
    annotated = annotate_answer(answer, [(found[0], "no_gain", 1.0)])
    assert "-- HypoPG: no real gain" in annotated


# --- Migration ------------------------------------------------------------------------


def test_migration_015_is_additive():
    sql = (MIGRATIONS / "015_team_and_fleet.sql").read_text(encoding="utf-8").upper()
    for table in ("USERS", "USER_SESSIONS", "AUDIT_LOG"):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in sql
    assert "DROP " not in sql.replace("DROP INDEX", "")
    assert "ADD COLUMN IF NOT EXISTS APPLIED_BY" in sql
