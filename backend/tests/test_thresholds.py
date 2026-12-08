"""Severity thresholds an admin can change (app/thresholds.py,
routers/thresholds.py): defaults until changed, overrides honoured by
severity.py, validation, and only overrides stored."""

import pytest
from fastapi import BackgroundTasks, HTTPException

from app import severity, thresholds
from app.routers import thresholds as thresholds_router
from app.schemas import ThresholdsUpdate
from app.table_health_advisor import find_dead_tuple_growth_forecast

MB = 1024 * 1024


@pytest.fixture(autouse=True)
def clean_overrides(monkeypatch):
    monkeypatch.setattr(thresholds, "_overrides", {})
    monkeypatch.setattr(thresholds, "_loaded_at", None)


class FakeCursor:
    def __init__(self):
        self.executed = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.executed.append((" ".join(sql.split()), params))


class FakeConn:
    def __init__(self):
        self.cursor_obj = FakeCursor()
        self.committed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return self.cursor_obj

    def commit(self):
        self.committed = True


def test_defaults_match_the_built_in_constants():
    assert thresholds.get("dead_pct_attention") == severity.DEAD_PCT_ATTENTION == 10
    assert thresholds.get("dead_rows_min_tuples") == severity.DEAD_ROWS_MIN_TUPLES == 1_000
    assert severity.DEAD_ROWS_MIN_TABLE_BYTES == 10 * MB
    assert severity.WRAPAROUND_CRITICAL == 1_500_000_000
    assert set(thresholds.current()) == set(thresholds.BY_KEY)


def test_validate_accepts_the_defaults():
    assert thresholds.validate(dict(thresholds.DEFAULTS)) == []


def test_small_tables_are_healthy_whatever_their_dead_share():
    # 0 live rows and 4 dead ones: 100% dead, but nothing to worry about.
    assert severity.dead_rows_severity(100.0, 4, 16 * 1024) == "healthy"
    assert severity.dead_rows_counts(4, None) is False


def test_overrides_change_the_severity(monkeypatch):
    monkeypatch.setattr(thresholds, "_overrides", {"dead_rows_min_tuples": 2.0, "dead_rows_min_table_mb": 0.0})
    assert severity.dead_rows_severity(100.0, 4, 16 * 1024) == "critical"
    monkeypatch.setattr(thresholds, "_overrides", {"dead_pct_critical": 90.0})
    assert severity.dead_rows_severity(60.0, 200_000, 500 * MB) == "attention"
    monkeypatch.setattr(thresholds, "_overrides", {"idle_in_tx_attention_seconds": 10.0})
    assert severity.idle_in_tx_severity(30) == "attention"
    monkeypatch.setattr(thresholds, "_overrides", {"cache_hit_healthy_pct": 99.0})
    assert severity.cache_hit_severity(97.0) == "attention"
    monkeypatch.setattr(thresholds, "_overrides", {"wraparound_critical_millions": 1_200.0})
    assert severity.wraparound_severity(1_300_000_000) == "critical"


@pytest.mark.parametrize(
    "changes",
    [
        {"dead_pct_attention": 60},  # above the critical 50
        {"cache_hit_critical_pct": 97},  # critical must stay below healthy
        {"dead_pct_critical": 101},
        {"dead_rows_min_tuples": -1},
    ],
)
def test_validate_refuses_out_of_range_or_out_of_order(changes):
    assert thresholds.validate({**thresholds.DEFAULTS, **changes})


def test_update_saves_overrides_and_drops_defaults(monkeypatch):
    conn = FakeConn()
    monkeypatch.setattr(thresholds_router, "store_conn", lambda: conn)
    tasks = BackgroundTasks()
    out = thresholds_router.update_thresholds(
        ThresholdsUpdate(values={"dead_rows_min_tuples": 5_000, "dead_pct_attention": 10}), tasks
    )
    statements = [sql for sql, _params in conn.cursor_obj.executed]
    assert any(sql.startswith("INSERT INTO threshold_settings") for sql in statements)
    assert any(sql.startswith("DELETE FROM threshold_settings") for sql in statements)
    assert conn.committed
    values = {t.key: t.value for t in out.thresholds}
    assert values["dead_rows_min_tuples"] == 5_000
    assert thresholds.get("dead_rows_min_tuples") == 5_000
    # Findings are re-checked after the response.
    assert len(tasks.tasks) == 1


@pytest.mark.parametrize(
    "values", [{}, {"nope": 1}, {"dead_pct_attention": 70}]
)
def test_update_refuses_bad_input(monkeypatch, values):
    conn = FakeConn()
    monkeypatch.setattr(thresholds_router, "store_conn", lambda: conn)
    with pytest.raises(HTTPException) as refused:
        thresholds_router.update_thresholds(ThresholdsUpdate(values=values), BackgroundTasks())
    assert refused.value.status_code == 400
    assert not conn.committed


def test_no_dead_row_forecast_below_the_floors():
    history = [(f"2026-12-0{day}T00:00:00+00:00", 2.0 + day) for day in range(1, 8)]
    assert find_dead_tuple_growth_forecast("public", "tiny", 9.0, "healthy", history, counts=False) == []
