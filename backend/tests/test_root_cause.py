"""Sprint 12 (Root cause): what holds back VACUUM is named in the dead-rows
findings, tables are classified by workload and judged accordingly,
autovacuum saturation/throttling, per-table autovacuum suggestions, session
timeout suggestions from the lock history, and the root blocker of a lock
chain."""

from datetime import datetime, timedelta, timezone

from app.autovacuum_pressure import (
    AutovacuumSettings,
    Sample,
    effective_cost_delay,
    effective_cost_limit,
    find_autovacuum_pressure,
)
from app.bloat_estimate import Bloat
from app.routers import table_health
from app.routers.dashboard import blocked_sessions_finding, dead_rows_finding
from app.session_policy import find_session_policy_findings, is_enabled, parse_setconfig, read_history
from app.table_health_advisor import (
    ColumnDetail,
    find_append_only_candidate,
    find_autovacuum_tuning,
    find_dead_tuple_finding,
)
from app.time_machine import blocked_behind, main_root_blocker
from app.workload_class import classify_table
from app.workload_extract import Table
from app.workload_graph import StatRow, fold_table_stats
from app.xmin_horizon import build_xmin_horizon_status, vacuum_blocker_note, vacuum_blockers

NOW = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
MB = 1024 * 1024

# XMIN_HOLDERS_QUERY rows: kind, holder, database, owner, state, detail_type,
# xmin_age, held_seconds, application.
IDLE_SESSION = ("backend", "4242", "demo", "app", "idle in transaction", "client backend", 900, 600, "report-export")
YOUNG_SESSION = ("backend", "77", "demo", "web", "active", "client backend", 3, 20, "checkout-api")
PREPARED = ("prepared", "demo_forgotten_2pc", "demo", "demo", None, None, 5000, 3 * 86400, None)


# --- Workload classes -----------------------------------------------------------


def test_workload_classes():
    assert classify_table(1_000, 100_000, 0, 99_000) == "queue"
    assert classify_table(5, 0, 50_000, 0) == "queue"  # a ShedLock-style lock table
    assert classify_table(1_000_000, 1_000_000, 100, 0) == "append_only"
    assert classify_table(10_000, 1_000, 50_000, 0) == "hot_update"
    assert classify_table(100_000, 30_000, 20_000, 10_000) == "mixed"
    assert classify_table(100_000, 10, 5, 0) == "quiet"
    assert classify_table(None, None, None, None) == "quiet"


def test_workload_map_classifies_from_the_window():
    orders = Table("public", "jobs")

    def stat(at, ins, dele):
        return StatRow(at, 50 * MB, 500, 20_000, 0, 0, 0, ins, 0, dele, 0)

    folded, _span = fold_table_stats(
        {orders: stat(NOW, 150_000, 149_000)}, {orders: stat(NOW - timedelta(hours=6), 50_000, 49_500)}, {}
    )
    assert folded[orders]["workload_class"] == "queue"
    single, _ = fold_table_stats({orders: stat(NOW, 1, 1)}, {}, {})
    assert single[orders]["workload_class"] is None


# --- What holds back VACUUM ---------------------------------------------------------


def test_an_old_idle_session_is_named_with_pid_application_and_age():
    blockers = vacuum_blockers([IDLE_SESSION, YOUNG_SESSION])
    assert [b["holder"] for b in blockers] == ["4242"]
    summary, action, detail = vacuum_blocker_note(blockers)
    assert "session 4242 (application report-export, user app, idle in transaction, open for 10 min)" in summary
    assert "The next vacuum won't be able to remove them" in summary
    assert "SELECT pg_terminate_backend(4242);" in action
    assert detail == "blocked_by=backend:4242"


def test_a_young_session_counts_when_the_last_vacuum_ran_into_it():
    blockers = vacuum_blockers([YOUNG_SESSION], seconds_since_vacuum=5)
    assert blockers[0]["during_last_vacuum"]
    assert "The last vacuum on this table couldn't remove them" in vacuum_blocker_note(blockers)[0]
    assert vacuum_blockers([YOUNG_SESSION], seconds_since_vacuum=3600) == []


def test_oldest_holder_first_and_prepared_transactions_always_count():
    blockers = vacuum_blockers([IDLE_SESSION, PREPARED])
    assert [b["kind"] for b in blockers] == ["prepared", "backend"]
    summary, action, _detail = vacuum_blocker_note(blockers)
    assert "prepared transaction 'demo_forgotten_2pc'" in summary and "session 4242" in summary
    assert action.startswith("First end what holds the horizon: ROLLBACK PREPARED 'demo_forgotten_2pc';")
    assert vacuum_blocker_note([]) is None


def test_dashboard_dead_rows_finding_names_the_blocker():
    vacuumed = NOW - timedelta(seconds=30)
    finding = dead_rows_finding("public", "orders", 20_000, 9_000, 31.0, "attention", [IDLE_SESSION], vacuumed, None, NOW)
    assert "session 4242 (application report-export" in finding["summary"]
    assert "The last vacuum on this table couldn't remove them" in finding["summary"]
    assert "pg_terminate_backend(4242)" in finding["suggested_action"]
    plain = dead_rows_finding("public", "orders", 20_000, 9_000, 31.0, "attention", [], None, None, NOW)
    assert plain["suggested_action"].startswith("Run VACUUM on this table.")


def test_table_health_dead_rows_finding_carries_the_note():
    note = vacuum_blocker_note(vacuum_blockers([IDLE_SESSION]))
    (finding,) = find_dead_tuple_finding("public", "orders", 31.0, "attention", blocker_note=note)
    assert "session 4242" in finding["summary"]
    assert finding["suggested_action"] == note[1]
    assert finding["detail"].endswith("blocked_by=backend:4242")


def test_vacuum_horizon_finding_shows_the_application():
    an_hour_open = IDLE_SESSION[:7] + (3600, "report-export")
    _category, findings = build_xmin_horizon_status([an_hour_open])
    assert "Session 4242 (application report-export, app, idle in transaction)" in findings[0]["summary"]


# --- Table Health judged by workload class -------------------------------------------


class FakeTargetCursor:
    """Answers _analyze_table's target queries by what they ask for."""

    def __init__(self, heap_bytes, holders=(), reloptions=None):
        self.heap_bytes = heap_bytes
        self.holders = list(holders)
        self.reloptions = reloptions
        self.result = None

    def execute(self, sql, params=None):
        if "pg_relation_size" in sql:
            self.result = [(self.heap_bytes,)]
        elif "pg_total_relation_size" in sql:
            self.result = [(0,)]
        elif "pg_prepared_xacts" in sql:
            self.result = self.holders
        elif "FROM pg_attribute" in sql:
            self.result = []
        elif "SELECT reloptions" in sql:
            self.result = [(self.reloptions,)]
        elif "current_setting('autovacuum')" in sql:
            self.result = [(True, 0.2, 0.1, 50)]
        elif "pg_stat_progress_vacuum" in sql:
            self.result = []
        else:
            raise AssertionError(f"unexpected query: {sql[:60]}")

    def fetchone(self):
        return self.result[0] if self.result else None

    def fetchall(self):
        return self.result


def table_row(name, live, dead, ins, upd, dele):
    return (
        "public", name, live, dead, NOW - timedelta(hours=1), None, NOW, None, 1000, 40 * MB, 99.0,
        1, 0, upd, 0, False, 0, ins, dele,
    )


def analyze(monkeypatch, row, holders=()):
    monkeypatch.setattr(table_health, "_fetch_dead_pct_history", lambda *args: [])
    bloat = Bloat(real_bytes=40 * MB, bloat_bytes=30 * MB, bloat_pct=75.0, method="estimate")
    findings, detail = table_health._analyze_table(
        FakeTargetCursor(40 * MB, holders), row, "t1", bloat_map={("public", row[1]): bloat}
    )
    return {f["id"]: f for f in findings}, detail


def test_a_queue_table_raises_bloat_but_no_dead_row_finding(monkeypatch):
    findings, detail = analyze(monkeypatch, table_row("jobs", 2_000, 98_000, 300_000, 0, 298_000))
    assert detail["workload_class"] == "queue"
    assert "table-health-dead-tuples-public-jobs" not in findings
    assert "This is a queue or lock table" in findings["table-bloat-public-jobs"]["summary"]
    tune = findings["table-health-autovacuum-tune-public-jobs"]
    assert tune["severity"] == "attention"
    assert "autovacuum_vacuum_scale_factor = 0" in tune["recommended_ddl"]
    assert table_health._build_table_health_row(table_row("jobs", 2_000, 98_000, 300_000, 0, 298_000), {}).dead_pct_severity == "healthy"


def test_an_ordinary_table_names_the_blocker_in_its_dead_row_finding(monkeypatch):
    findings, detail = analyze(monkeypatch, table_row("orders", 20_000, 15_000, 30_000, 20_000, 1_000), [IDLE_SESSION])
    assert detail["workload_class"] == "mixed"
    assert "session 4242 (application report-export" in findings["table-health-dead-tuples-public-orders"]["summary"]
    assert detail["autovacuum_trigger"] == 50 + int(0.2 * 20_000)


def test_autovacuum_tuning_leaves_existing_overrides_alone():
    (queue,) = find_autovacuum_tuning("public", "jobs", "queue", 100_000, 50 * MB, 0.2, {}, True)
    assert queue["recommended_ddl"] == (
        "ALTER TABLE public.jobs SET (autovacuum_vacuum_scale_factor = 0, autovacuum_vacuum_threshold = 20000, "
        "autovacuum_vacuum_cost_delay = 0);"
    )
    (partial,) = find_autovacuum_tuning(
        "public", "jobs", "queue", 100_000, 50 * MB, 0.2, {"autovacuum_vacuum_threshold": "5000"}, False
    )
    assert "autovacuum_vacuum_threshold" not in partial["recommended_ddl"]
    assert partial["severity"] == "unknown"
    (hot,) = find_autovacuum_tuning("public", "accounts", "hot_update", 500_000, 2 * 1024**3, 0.2, {}, False)
    assert "autovacuum_vacuum_scale_factor = 0.05" in hot["recommended_ddl"]
    assert find_autovacuum_tuning("public", "accounts", "hot_update", 500_000, None, 0.05, {}, False) == []
    assert find_autovacuum_tuning("public", "log", "append_only", 500_000, None, 0.2, {}, False) == []


def column(name, data_type, correlation):
    return ColumnDetail(name, data_type, 8, 0.0, -1.0, None, False, "plain", correlation)


def test_append_only_table_gets_a_brin_suggestion_on_its_ordered_column():
    columns = [column("id", "bigint", 0.99), column("created_at", "timestamp with time zone", 0.98), column("v", "text", 0.1)]
    (finding,) = find_append_only_candidate("public", "events", "append_only", 5 * 1024**3, columns)
    assert finding["recommended_ddl"] == (
        "CREATE INDEX CONCURRENTLY events_created_at_brin ON public.events USING brin (created_at);"
    )
    (no_order,) = find_append_only_candidate("public", "events", "append_only", 5 * 1024**3, [column("v", "text", 0.1)])
    assert no_order["recommended_ddl"] is None
    assert find_append_only_candidate("public", "events", "append_only", 100 * MB, columns) == []
    assert find_append_only_candidate("public", "events", "mixed", 5 * 1024**3, columns) == []


# --- Autovacuum saturation and throttling ------------------------------------------------


def samples(busy, delayed, count=20):
    return [Sample(minutes_ago=29 - i * 1.5, busy=busy, delayed=delayed) for i in range(count)]


SETTINGS = AutovacuumSettings(max_workers=3, cost_limit=200, cost_delay_ms=2.0)


def test_all_workers_busy_for_half_an_hour_is_saturation():
    findings = {f["id"]: f for f in find_autovacuum_pressure(samples(3, 0), SETTINGS)}
    assert "autovacuum-saturated" in findings
    assert "ALTER SYSTEM SET autovacuum_vacuum_cost_limit = 2000" in findings["autovacuum-saturated"]["suggested_action"]
    assert "autovacuum-throttled" not in findings


def test_workers_mostly_asleep_in_vacuum_delay_is_throttling():
    ids = [f["id"] for f in find_autovacuum_pressure(samples(2, 2), SETTINGS)]
    assert ids == ["autovacuum-throttled"]
    unthrottled = AutovacuumSettings(max_workers=3, cost_limit=200, cost_delay_ms=0)
    assert find_autovacuum_pressure(samples(2, 2), unthrottled) == []


def test_too_little_history_says_nothing():
    assert find_autovacuum_pressure(samples(3, 3, count=5), SETTINGS) == []
    short = [Sample(minutes_ago=5 - i * 0.25, busy=3, delayed=3) for i in range(20)]
    assert find_autovacuum_pressure(short, SETTINGS) == []


def test_effective_cost_settings_follow_the_vacuum_defaults():
    assert effective_cost_limit(-1, 200) == 200 and effective_cost_limit(1000, 200) == 1000
    assert effective_cost_delay(-1, 0) == 0 and effective_cost_delay(2, 0) == 2


# --- Root blocker of a lock chain ------------------------------------------------------------


def session(pid, blocked_by=(), state="active", app=None, user=None, query=None, state_seconds=10, **extra):
    return {
        "pid": pid,
        "blocked_by": list(blocked_by),
        "state": state,
        "application_name": app,
        "usename": user,
        "query": query,
        "state_seconds": state_seconds,
        **extra,
    }


def test_main_root_blocker_has_the_longest_chain():
    sessions = [
        session(10, app="billing-job"),
        session(11, [10]),
        session(12, [11]),
        session(20),
        session(21, [20]),
    ]
    assert blocked_behind(10, sessions) == 2
    root = main_root_blocker(sessions)
    assert root["pid"] == 10 and root["blocked"] == 2 and root["application_name"] == "billing-job"
    outside = main_root_blocker([session(5, [0])])
    assert outside == {"pid": 0, "blocked": 1}
    assert main_root_blocker([session(1)]) is None


def test_live_lock_finding_names_the_idle_root_and_masks_its_query():
    rows = [
        (10, "idle in transaction", 95, [], "billing-job", "app", "UPDATE orders SET total = 5 WHERE id = 1"),
        (11, "active", 40, [10], "checkout-api", "web", "UPDATE orders SET total = total WHERE id = 1"),
        (12, "active", 30, [11], "report-job", "web", "LOCK TABLE orders IN SHARE MODE"),
    ]
    finding = blocked_sessions_finding(rows, "critical")
    assert finding["id"] == "locks-blocked"
    assert "session 10 (application billing-job, user app, idle in transaction for 1m35s)" in finding["summary"]
    assert "with 2 session(s) waiting behind it" in finding["summary"]
    assert "total = 5" not in finding["summary"]  # literals masked: findings are stored
    assert "pg_terminate_backend(10)" in finding["suggested_action"]
    assert "root_blocker=10" in finding["detail"]


# --- Session timeout suggestions ----------------------------------------------------------------


def snapshot_with(idle_role="app", long_role="batch", ddl_role="migrator"):
    return [
        session(1, state="idle in transaction", user=idle_role, state_seconds=600),
        session(2, [1], user="web", wait_seconds=30),
        session(3, state="active", user=long_role, query_seconds=900),
        session(4, [3], state="active", user=ddl_role, wait_seconds=40),  # an ALTER waiting…
        session(5, [4], user="web", wait_seconds=35),  # …and a query queued behind it
    ]


def test_history_suggests_each_timeout_for_the_roles_involved():
    history = read_history([snapshot_with()], own_application="DbButler")
    findings = {f["id"]: f for f in find_session_policy_findings(history, 0, {}, {}, {})}
    assert findings["policy-idle-in-transaction-timeout"]["recommended_ddl"] == (
        "ALTER ROLE app SET idle_in_transaction_session_timeout = '5min';"
    )
    assert findings["policy-statement-timeout"]["recommended_ddl"] == "ALTER ROLE batch SET statement_timeout = '5min';"
    assert findings["policy-lock-timeout"]["recommended_ddl"] == "ALTER ROLE migrator SET lock_timeout = '5s';"
    assert "check postgresql.conf" not in findings["policy-lock-timeout"]["summary"]


def test_existing_settings_are_respected():
    history = read_history([snapshot_with()])
    role_settings = {"app": {"idle_in_transaction_session_timeout": "1min"}, "migrator": {"lock_timeout": "0"}}
    ids = {f["id"] for f in find_session_policy_findings(history, 0, role_settings, {"statement_timeout": "30s"}, None)}
    assert ids == {"policy-lock-timeout"}  # lock_timeout = 0 means no limit
    server = {"lock_timeout": "10s"}
    assert {f["id"] for f in find_session_policy_findings(history, 0, role_settings, {}, server)} == {
        "policy-statement-timeout"
    }


def test_idle_findings_without_a_role_suggest_a_server_wide_timeout():
    (finding,) = find_session_policy_findings(read_history([]), 3, {}, {}, None)
    assert finding["recommended_ddl"].startswith("ALTER SYSTEM SET idle_in_transaction_session_timeout = '10min';")
    assert "check postgresql.conf" in finding["summary"]
    assert find_session_policy_findings(read_history([]), 0, {}, {}, None) == []


def test_setting_helpers():
    assert parse_setconfig(["statement_timeout=5min", "search_path=a, b"]) == {
        "statement_timeout": "5min",
        "search_path": "a, b",
    }
    assert not is_enabled("0") and not is_enabled(None) and is_enabled("30s")
