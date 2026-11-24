"""Sprint 10 (Clarity): collector outages on the Time Machine, the
Autovacuum tile's "stalest table that needs vacuum", short counts for the
Wraparound tile, and heartbeats for targets skipped by connect backoff."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from app import scheduler
from app.routers.dashboard import find_stalest_waiting_table
from app.routers.timeline import _outage_marker
from app.target_backoff import TargetBackoff
from app.time_machine import Heartbeat, collector_outages, incident_facts
from app.units import format_count_short
from app.wraparound import share_of_limit

T0 = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)


def beats(*specs):
    """(seconds after T0, status) pairs at a 30-second cadence."""
    return [Heartbeat(T0 + timedelta(seconds=s), status, 30) for s, status in specs]


def steady(start_s, end_s, status="ok"):
    return [(s, status) for s in range(start_s, end_s + 1, 30)]


# --- Collector outages ----------------------------------------------------------


def test_steady_heartbeats_have_no_outage():
    hb = beats(*steady(0, 600))
    assert collector_outages(hb, T0, T0 + timedelta(seconds=600), T0 + timedelta(seconds=600)) == []


def test_a_gap_over_three_intervals_is_a_collector_outage():
    # backend stopped for 30 minutes
    hb = beats(*steady(0, 300), *steady(2100, 2400))
    outages = collector_outages(hb, T0, T0 + timedelta(seconds=2400), T0 + timedelta(seconds=2400))
    assert outages == [
        {"kind": "collector_down", "start": T0 + timedelta(seconds=300), "end": T0 + timedelta(seconds=2100)}
    ]


def test_a_short_hiccup_is_not_an_outage():
    hb = beats((0, "ok"), (30, "ok"), (110, "ok"), (140, "ok"))  # 80 s < 3 × 30 s
    assert collector_outages(hb, T0, T0 + timedelta(seconds=140), T0 + timedelta(seconds=140)) == []


def test_collector_down_right_now_runs_to_the_window_end():
    hb = beats(*steady(0, 300))
    now = T0 + timedelta(seconds=1200)
    outages = collector_outages(hb, T0, now, now)
    assert outages == [{"kind": "collector_down", "start": T0 + timedelta(seconds=300), "end": now}]


def test_an_outage_that_began_before_the_window_starts_at_its_left_edge():
    # the newest heartbeat before the window is passed in too
    hb = beats((-600, "ok"), *steady(300, 600))
    start = T0
    outages = collector_outages(hb, start, T0 + timedelta(seconds=600), T0 + timedelta(seconds=600))
    assert outages == [{"kind": "collector_down", "start": start, "end": T0 + timedelta(seconds=300)}]


def test_nothing_before_the_first_heartbeat_is_reported():
    # DbButler wasn't installed yet: no earlier heartbeat, no outage
    hb = beats(*steady(3600, 3900))
    assert collector_outages(hb, T0, T0 + timedelta(seconds=3900), T0 + timedelta(seconds=3900)) == []


def test_unreachable_heartbeats_are_a_database_outage_not_a_collector_one():
    hb = beats(*steady(0, 120), *steady(150, 600, "unreachable"), *steady(630, 900))
    outages = collector_outages(hb, T0, T0 + timedelta(seconds=900), T0 + timedelta(seconds=900))
    assert outages == [
        {"kind": "target_unreachable", "start": T0 + timedelta(seconds=150), "end": T0 + timedelta(seconds=630)}
    ]


def test_cadence_is_taken_from_each_heartbeat():
    # a 5-minute cadence: 10 minutes between beats is normal
    hb = [Heartbeat(T0 + timedelta(minutes=m), "ok", 300) for m in (0, 5, 10, 20)]
    assert collector_outages(hb, T0, T0 + timedelta(minutes=20), T0 + timedelta(minutes=20)) == []


def test_outage_marker_carries_its_end():
    marker = _outage_marker(
        {"kind": "collector_down", "start": T0, "end": T0 + timedelta(minutes=30)}
    )
    assert marker["kind"] == "collector_down"
    assert marker["until"] == T0 + timedelta(minutes=30)
    assert "30 min" in marker["detail"]


def test_ai_facts_say_an_outage_is_missing_data():
    facts = incident_facts(
        T0,
        T0 + timedelta(hours=1),
        [],
        [],
        [],
        [],
        [{"at": T0, "kind": "collector_down", "detail": {"until": T0 + timedelta(minutes=30)}}],
        {},
    )
    assert "missing data" in facts


# --- Heartbeats for skipped targets -------------------------------------------------


def test_targets_in_backoff_still_get_a_heartbeat(monkeypatch):
    targets = [(f"t{i}", "h", 5432, "db", "u", "pw", "prefer") for i in range(3)]

    @contextmanager
    def fake_store_conn():
        yield object()

    monkeypatch.setattr(scheduler, "store_conn", fake_store_conn)
    monkeypatch.setattr(scheduler, "_active_targets", lambda _conn: targets)
    backoff = TargetBackoff()
    backoff.record_failure("t1")
    monkeypatch.setattr(scheduler, "_backoff", backoff)

    ran, skipped = [], []
    scheduler._for_each_target(lambda row: ran.append(row[0]), on_skipped=lambda row: skipped.append(row[0]))
    assert sorted(ran) == ["t0", "t2"]
    assert skipped == ["t1"]


# --- Autovacuum tile ---------------------------------------------------------------


def table_row(name, live, dead, last_vacuum=None, last_autovacuum=None):
    return ("public", name, live, dead, last_vacuum, last_autovacuum)


def test_autovacuum_tile_ignores_static_tables_however_stale():
    now = T0
    rows = [
        table_row("lookup", 1000, 0, last_autovacuum=now - timedelta(days=300)),  # nothing to clean
        table_row("orders", 10_000, 5_000, last_autovacuum=now - timedelta(days=56)),  # past 50 + 0.2 × 10k
        table_row("events", 10_000, 4_000, last_autovacuum=now - timedelta(days=5)),
    ]
    worst, waiting, with_data = find_stalest_waiting_table(rows, now, 50, 0.2)
    assert with_data == 3
    assert waiting == 2
    assert worst[1] == "orders"
    assert round(worst[2]) == 56
    assert worst[3] == 5_000 and worst[4] == 2_050


def test_autovacuum_tile_is_clear_when_nothing_is_waiting():
    rows = [table_row("orders", 10_000, 100, last_autovacuum=T0 - timedelta(days=90))]
    worst, waiting, with_data = find_stalest_waiting_table(rows, T0, 50, 0.2)
    assert worst is None and waiting == 0 and with_data == 1


def test_autovacuum_tile_uses_the_newest_of_manual_and_auto_vacuum():
    rows = [
        table_row(
            "orders", 100, 500, last_vacuum=T0 - timedelta(days=2), last_autovacuum=T0 - timedelta(days=40)
        )
    ]
    worst, _waiting, _with_data = find_stalest_waiting_table(rows, T0, 50, 0.2)
    assert round(worst[2]) == 2


def test_never_vacuumed_waiting_table_is_the_stalest():
    rows = [
        table_row("a", 100, 500, last_autovacuum=T0 - timedelta(days=40)),
        table_row("b", 100, 500),
    ]
    worst, _waiting, _with_data = find_stalest_waiting_table(rows, T0, 50, 0.2)
    assert worst[1] == "b" and worst[2] is None


# --- Short counts ---------------------------------------------------------------------


def test_format_count_short():
    assert format_count_short(950) == "950"
    assert format_count_short(45_300) == "45 k"
    assert format_count_short(160_829_491) == "161 M"
    assert format_count_short(1_200_000_000) == "1.2 B"
    assert format_count_short(None) == "—"


def test_share_of_limit():
    assert share_of_limit(160_829_491) == "7% of limit"
    assert share_of_limit(1000) == "<1% of limit"
