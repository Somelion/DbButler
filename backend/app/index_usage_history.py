"""Index usage as DbButler observed it over time (Sprint 13).

pg_stat_user_indexes.idx_scan is cumulative since the last statistics reset,
so after pg_stat_reset() every index looks freshly unused and the
unused-index check (app/index_analysis.py::find_unused_indexes) has to start
counting from zero again. The table metrics job stores the per-day idx_scan
delta of every index (index_usage_snapshots, migration 012), and this module
turns that history back into "no scans for N days" that carries across
resets.

Pure functions only; the store reads and writes live in app/scheduler.py
(writing) and routers/index_advisor.py (reading).
"""

from datetime import date
from typing import NamedTuple

# Readings further apart than this break the observation: DbButler wasn't
# watching (backend stopped, target unreachable, table metrics job off), so
# scans could have happened and then been wiped by a reset in between.
MAX_GAP_DAYS = 3

# How long the per-day rows are kept. Comfortably longer than the 90 days the
# unused-index confidence (app/priority.py) looks for.
INDEX_USAGE_RETENTION_DAYS = 180


def scan_delta(previous_idx_scan: int | None, current_idx_scan: int) -> int:
    """Scans to add to today's row for one reading.

    - first sighting: 0. Its lifetime count isn't "today", and nothing says
      when those scans happened, so observation starts now;
    - the counter went backwards: statistics were reset, so the scans since
      the reset (the whole current value) are new;
    - otherwise the plain difference."""
    if previous_idx_scan is None:
        return 0
    if current_idx_scan < previous_idx_scan:
        return current_idx_scan
    return current_idx_scan - previous_idx_scan


class Observation(NamedTuple):
    # Days since the last scan DbButler saw, or since observation began when
    # it never saw one.
    quiet_days: int
    # Length of the continuous observation that quiet_days is measured in.
    observed_days: int
    # True when no scan was seen in the whole observed period.
    never_scanned: bool


def observe(days: list[tuple[date, int]], today: date, max_gap_days: int = MAX_GAP_DAYS) -> Observation | None:
    """days: (day, scans) for one index, any order. Returns how long the
    index has gone without a scan, measured only inside the most recent
    unbroken run of readings (gaps of at most max_gap_days). None when there
    is no recent reading at all: an index DbButler hasn't looked at lately
    can't be vouched for."""
    if not days:
        return None
    ordered = sorted(days)
    if (today - ordered[-1][0]).days > max_gap_days:
        return None

    run_start = ordered[-1][0]
    for previous, following in zip(reversed(ordered[:-1]), reversed(ordered[1:]), strict=True):
        if (following[0] - previous[0]).days > max_gap_days:
            break
        run_start = previous[0]

    last_scan_day = None
    for day, scans in reversed(ordered):
        if day < run_start:
            break
        if scans > 0:
            last_scan_day = day
            break

    observed_days = (today - run_start).days
    if last_scan_day is None:
        return Observation(quiet_days=observed_days, observed_days=observed_days, never_scanned=True)
    return Observation(quiet_days=(today - last_scan_day).days, observed_days=observed_days, never_scanned=False)


def group_rows(rows) -> dict[tuple[str, str], list[tuple[date, int]]]:
    """(schema, index, day, scans) rows -> {(schema, index): [(day, scans)]}."""
    grouped: dict[tuple[str, str], list[tuple[date, int]]] = {}
    for schema, index_name, day, scans in rows:
        grouped.setdefault((schema, index_name), []).append((day, scans))
    return grouped


def observations(rows, today: date) -> dict[tuple[str, str], Observation]:
    """Store rows -> {(schema, index): Observation}, leaving out indexes
    without a usable observation."""
    result = {}
    for key, days in group_rows(rows).items():
        observation = observe(days, today)
        if observation is not None:
            result[key] = observation
    return result
