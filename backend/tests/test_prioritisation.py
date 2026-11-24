"""Sprint 11 (Prioritisation): the impact score, the Top 5, snooze and
maintenance-window rules, and the weekly report's Top 5 section."""

from datetime import datetime, timedelta, timezone

import pytest

from app import alerting
from app.health_report import render_report_html, report_summary_lines
from app.priority import (
    CONFIDENCE_ESTIMATE,
    CONFIDENCE_HEURISTIC,
    CONFIDENCE_UNDECIDED,
    CONFIDENCE_YOUNG_STATS,
    bytes_points,
    detail_tokens,
    rank,
    reason_text,
    risk_class,
    score_finding,
    top_findings,
)
from app.routers.finding_states import build_priority_items, is_snoozed, snooze_error
from app.routers.maintenance_windows import is_active, window_error
from app.schemas import Finding, IndexFinding
from app.units import format_bytes

NOW = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
GIB = 1024**3


def finding(id_, severity="attention", detail="", **extra):
    return {
        "id": id_,
        "category": extra.pop("category", "index advisor"),
        "severity": severity,
        "title": extra.pop("title", id_),
        "summary": "s",
        "detail": detail,
        "suggested_action": "a",
        **extra,
    }


def wraparound(severity="attention"):
    return finding("wraparound-public-orders", severity, "xid_age=1200000000", category="wraparound")


def table_bloat(nbytes=5 * GIB):
    return finding(
        "table-bloat-public-events",
        detail=f"real_bytes={nbytes * 2} bloat_bytes={nbytes} bloat_pct=50.0 method=estimate",
        category="bloat",
    )


def low_cardinality():
    return finding("low-cardinality-index-public-orders_status_idx", detail="column=status n_distinct=3 reltuples=900000")


def unused_index(nbytes, stats_age_days=120.0):
    return finding(
        "unused-index-public-orders_old_idx",
        detail=f"idx_scan=0 index_bytes={nbytes} stats_age_days={stats_age_days}",
        recommended_ddl="DROP INDEX CONCURRENTLY public.orders_old_idx;",
        drop_context={"index_bytes": nbytes, "stats_age_days": stats_age_days, "table_writes": 10, "rollback_ddl": None},
    )


# --- Scoring -----------------------------------------------------------------


def test_detail_tokens_read_key_value_numbers():
    assert detail_tokens("idx_scan=0 index_bytes=8192 bloat_pct=12.5 method=estimate") == {
        "idx_scan": 0.0,
        "index_bytes": 8192.0,
        "bloat_pct": 12.5,
    }
    assert detail_tokens(None) == {}


def test_risk_classes_by_finding_id():
    assert risk_class("fsync-disabled") == "durability"
    assert risk_class("wal-archiving-failures") == "durability"
    assert risk_class("wraparound-public-orders") == "availability"
    assert risk_class("mxid-wraparound-database") == "availability"
    assert risk_class("public-grant-public-orders") == "security"
    assert risk_class("varchar255-public-orders-name") == "hygiene"
    assert risk_class("table-bloat-public-orders") == "performance"


def test_bytes_points_grow_ten_per_tenfold_and_are_capped():
    assert bytes_points(None) == 0
    assert bytes_points(512 * 1024) == 0
    assert bytes_points(100 * 1024 * 1024) == pytest.approx(20.0)
    assert bytes_points(GIB) == pytest.approx(30.1, abs=0.1)
    assert bytes_points(10_000 * GIB) == 40.0


def test_the_sprint_example_bloat_and_wraparound_outrank_a_low_cardinality_index():
    ordered = rank([low_cardinality(), table_bloat(), wraparound()])
    assert [f["id"] for f in ordered][-1] == "low-cardinality-index-public-orders_status_idx"
    assert score_finding(wraparound()).score > score_finding(low_cardinality()).score
    assert score_finding(table_bloat()).score > score_finding(low_cardinality()).score


def test_durability_risk_tops_everything():
    fsync = finding("fsync-disabled", "critical", "fsync=off", category="configuration advisor")
    priority = score_finding(fsync)
    assert priority.score == 100.0
    assert priority.effort == "quick"
    assert rank([table_bloat(50 * GIB), unused_index(20 * GIB), fsync])[0]["id"] == "fsync-disabled"


def test_bigger_waste_scores_higher():
    assert score_finding(unused_index(10 * GIB)).score > score_finding(unused_index(10 * 1024 * 1024)).score
    assert score_finding(unused_index(10 * GIB)).impact_bytes == 10 * GIB
    assert score_finding(table_bloat(GIB)).impact_bytes == GIB


def test_confidence_levels():
    assert score_finding(table_bloat()).confidence == CONFIDENCE_ESTIMATE
    assert score_finding(low_cardinality()).confidence == CONFIDENCE_HEURISTIC
    assert score_finding(finding("unused-index-x-y", "unknown")).confidence == CONFIDENCE_UNDECIDED
    assert score_finding(unused_index(GIB, stats_age_days=40)).confidence == CONFIDENCE_YOUNG_STATS
    assert score_finding(unused_index(GIB, stats_age_days=200)).confidence == 1.0


def test_effort_levels():
    assert score_finding(unused_index(GIB)).effort == "quick"
    assert score_finding(finding("missing-fk-index-x", recommended_ddl="CREATE INDEX CONCURRENTLY i ON t (a);")).effort == "quick"
    assert score_finding(finding("varchar255-public-t-c", category="schema lint")).effort == "project"
    assert score_finding(table_bloat()).effort == "moderate"


def test_db_time_share_adds_impact_when_the_finding_states_it():
    plain = score_finding(finding("disk-spill", category="schema lint"))
    heavy = score_finding(finding("disk-spill", detail="db_time_pct=25", category="schema lint"))
    assert heavy.db_time_pct == 25.0
    assert heavy.score > plain.score


def test_reason_text():
    assert reason_text(score_finding(wraparound()), format_bytes) == "risk of an outage · quick fix"
    assert reason_text(score_finding(table_bloat(GIB)), format_bytes) == "1.0 GB to reclaim · a few steps"


def test_models_carry_a_priority_and_ignore_one_sent_by_a_client():
    model = IndexFinding(**{**wraparound(), "priority": {"score": 1, "impact": 1, "confidence": 1, "effort": "x", "risk_class": "x"}})
    assert model.priority.score == score_finding(wraparound()).score
    assert model.priority.risk_class == "availability"
    dumped = Finding(**table_bloat()).model_dump(mode="json")
    assert dumped["priority"]["impact_bytes"] == 5 * GIB


def test_top_findings_only_lists_attention_and_critical():
    entries = [finding("unused-index-a", "unknown"), finding("installed-extensions-summary", "info"), wraparound(), table_bloat()]
    top = top_findings(entries, 5)
    assert [f["id"] for f in top] == ["wraparound-public-orders", "table-bloat-public-events"]
    assert len(top_findings(entries, 1)) == 1


# --- Top 5 from the store ------------------------------------------------------


def test_priority_items_skip_hidden_findings_and_count_them():
    rows = [
        ("wraparound-public-orders", "wraparound", wraparound(), NOW - timedelta(days=3)),
        ("table-bloat-public-events", "bloat", table_bloat(), NOW - timedelta(days=9)),
        (low_cardinality()["id"], "index advisor", low_cardinality(), NOW),
        ("unused-index-a", "index advisor", finding("unused-index-a", "unknown"), NOW),
    ]
    states = {"table-bloat-public-events": {"owner": "Mari", "acknowledged_at": NOW}}
    items, open_total, hidden_count = build_priority_items(rows, {"wraparound-public-orders"}, states, 5)
    assert [i.finding_id for i in items] == ["table-bloat-public-events", low_cardinality()["id"]]
    assert items[0].owner == "Mari"
    assert items[0].priority.impact_bytes == 5 * GIB
    assert open_total == 3  # the "unknown" one is not actionable
    assert hidden_count == 1


# --- Snooze -----------------------------------------------------------------------


def test_snooze_dates():
    assert snooze_error(None, NOW) is None
    assert snooze_error(NOW + timedelta(days=7), NOW) is None
    assert snooze_error(NOW - timedelta(minutes=1), NOW) == "The snooze date must be in the future."
    assert snooze_error(datetime(2027, 1, 1), NOW) == "The snooze date needs a time zone."


def test_a_snoozed_finding_comes_back_after_its_date():
    state = {"snoozed_until": NOW + timedelta(days=1)}
    assert is_snoozed(state, NOW)
    assert not is_snoozed(state, NOW + timedelta(days=1))
    assert not is_snoozed({"snoozed_until": None}, NOW)
    assert not is_snoozed(None, NOW)


# --- Maintenance windows -----------------------------------------------------------


def test_maintenance_window_validation():
    assert window_error(NOW, NOW + timedelta(hours=2), NOW) is None
    assert window_error(NOW, NOW, NOW) == "The window must end after it starts."
    assert window_error(NOW - timedelta(hours=3), NOW - timedelta(hours=1), NOW) == "The window has already ended."
    assert window_error(NOW, NOW + timedelta(days=8), NOW) == "A maintenance window can be at most 7 days long."
    assert window_error(datetime(2026, 12, 1), datetime(2026, 12, 2), NOW) == "Start and end need a time zone."


def test_maintenance_window_is_active_between_start_and_end():
    start, end = NOW, NOW + timedelta(hours=1)
    assert is_active(start, end, NOW)
    assert not is_active(start, end, NOW - timedelta(seconds=1))
    assert not is_active(start, end, end)


@pytest.fixture
def alert_spy(monkeypatch):
    sent = []
    monkeypatch.setattr(alerting, "_get_alert_settings", lambda: (True, "encrypted", "attention"))
    monkeypatch.setattr(alerting, "_decrypt_webhook_url", lambda _value: "https://hooks.slack.com/services/x")
    monkeypatch.setattr(alerting, "_post_webhook", lambda url, payload, target_id: sent.append(payload))
    return sent


def test_no_webhook_fires_during_a_maintenance_window(monkeypatch, alert_spy):
    monkeypatch.setattr(alerting, "in_maintenance_window", lambda _target_id: True)
    alerting.maybe_send_alert("t1", "db1/app", [wraparound()])
    assert alert_spy == []


def test_webhook_fires_outside_a_maintenance_window(monkeypatch, alert_spy):
    monkeypatch.setattr(alerting, "in_maintenance_window", lambda _target_id: False)
    alerting.maybe_send_alert("t1", "db1/app", [wraparound()])
    assert len(alert_spy) == 1


# --- Weekly report ---------------------------------------------------------------------


def report(top_priorities):
    findings = {
        "open_by_severity": {"critical": 0, "attention": 2},
        "open_total": 2,
        "open_by_category": [],
        "top_open": [
            {"finding_id": "f1", "category": "bloat", "severity": "attention", "title": "Bloat", "summary": "s",
             "suggested_action": "Repack", "first_seen_at": "2026-11-20T10:00:00+00:00"}
        ],
        "opened": 1,
        "resolved": 0,
        "new": [],
    }
    if top_priorities is not None:
        findings["top_priorities"] = top_priorities
    return {
        "target": {"id": "t1", "name": "Billing", "host": "db1", "port": 5432, "dbname": "billing", "pg_version": "16.4"},
        "period": {"start": "2026-11-17T07:00:00+00:00", "end": "2026-11-24T07:00:00+00:00"},
        "findings": findings,
        "metrics": [],
        "top_queries": [],
        "total_db_time_ms": 0.0,
        "plan_changes": 0,
        "plan_regressions": [],
        "lock_incidents": {"count": 0, "longest_wait_seconds": None, "max_blocked": 0, "top": []},
        "events": {"restarts": [], "stats_resets": [], "config_changes": []},
        "table_growth": [],
        "collector_health": [],
    }


TOP = [
    {"finding_id": "wraparound-public-orders", "category": "wraparound", "severity": "attention",
     "title": "Orders is approaching wraparound", "suggested_action": "Vacuum", "first_seen_at": None,
     "score": 60.0, "reason": "risk of an outage · quick fix"}
]


def test_report_opens_with_the_top_5_and_folds_the_full_list():
    page = render_report_html(report(TOP))
    assert "Top 5 this week" in page
    assert page.index("Top 5 this week") < page.index("All open findings (2)")
    assert "<details><summary><h2>All open findings (2)</h2></summary>" in page
    assert "risk of an outage · quick fix" in page
    assert report_summary_lines(report(TOP))[1] == "Do first: Orders is approaching wraparound (risk of an outage · quick fix)"


def test_reports_stored_before_sprint_11_render_as_before():
    page = render_report_html(report(None))
    assert "Top 5 this week" not in page
    assert "<details>" not in page
    assert "<h2>Open findings</h2>" in page
