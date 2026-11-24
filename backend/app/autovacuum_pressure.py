"""Is autovacuum keeping up? (Sprint 12)

Two causes a DBA checks when tables wait for vacuum:

- saturation: every one of autovacuum_max_workers is busy, sample after
  sample, so tables queue for a free worker;
- throttling: the workers spend much of their time asleep in VacuumDelay,
  because autovacuum_vacuum_cost_limit (shared by all workers) is used up.

The collector (app/collectors) stores two metrics every collection cycle:
autovacuum_workers_busy and autovacuum_workers_delayed (workers waiting on
VacuumDelay, PostgreSQL 14+; always 0 before). This module judges the last
half hour of them. Pure functions; the SQL lives in routers/dashboard.py.
"""

from dataclasses import dataclass

WINDOW_MINUTES = 30
# At least this many samples, spanning at least this long, before judging.
MIN_SAMPLES = 10
MIN_SPAN_MINUTES = 15
# Saturated: all workers busy in at least this share of the samples.
SATURATED_SHARE = 0.8
# Throttled: of the busy workers, at least this share asleep on average.
THROTTLED_SHARE = 0.5
# What to suggest for the shared cost budget (PostgreSQL's default is 200,
# from vacuum_cost_limit, which SSD-era servers can far exceed).
SUGGESTED_COST_LIMIT = 2000

BUSY_METRIC = "autovacuum_workers_busy"
DELAYED_METRIC = "autovacuum_workers_delayed"


@dataclass(frozen=True)
class Sample:
    minutes_ago: float
    busy: int
    delayed: int


@dataclass(frozen=True)
class AutovacuumSettings:
    max_workers: int
    cost_limit: int  # effective: autovacuum_vacuum_cost_limit, or vacuum_cost_limit when -1
    cost_delay_ms: float  # effective autovacuum_vacuum_cost_delay


def effective_cost_limit(autovacuum_cost_limit: int, vacuum_cost_limit: int) -> int:
    return vacuum_cost_limit if autovacuum_cost_limit < 0 else autovacuum_cost_limit


def effective_cost_delay(autovacuum_cost_delay_ms: float, vacuum_cost_delay_ms: float) -> float:
    return vacuum_cost_delay_ms if autovacuum_cost_delay_ms < 0 else autovacuum_cost_delay_ms


def _enough(samples: list[Sample]) -> bool:
    if len(samples) < MIN_SAMPLES:
        return False
    span = max(s.minutes_ago for s in samples) - min(s.minutes_ago for s in samples)
    return span >= MIN_SPAN_MINUTES


def saturation_share(samples: list[Sample], max_workers: int) -> float | None:
    if not _enough(samples) or max_workers <= 0:
        return None
    return sum(1 for s in samples if s.busy >= max_workers) / len(samples)


def throttled_share(samples: list[Sample]) -> float | None:
    busy = [s for s in samples if s.busy > 0]
    if not _enough(samples) or len(busy) < MIN_SAMPLES:
        return None
    return sum(min(s.delayed, s.busy) / s.busy for s in busy) / len(busy)


def find_autovacuum_pressure(samples: list[Sample], settings: AutovacuumSettings) -> list[dict]:
    """Dashboard findings (category "autovacuum") for a saturated or a
    throttled autovacuum over the last WINDOW_MINUTES."""
    findings = []
    saturated = saturation_share(samples, settings.max_workers)
    throttled = throttled_share(samples)
    raise_limit = settings.cost_delay_ms > 0 and settings.cost_limit < SUGGESTED_COST_LIMIT
    # Dashboard findings carry no DDL block, so the statement is in the text.
    limit_ddl = f"ALTER SYSTEM SET autovacuum_vacuum_cost_limit = {SUGGESTED_COST_LIMIT}; SELECT pg_reload_conf();"

    if saturated is not None and saturated >= SATURATED_SHARE:
        budget = (
            f" The {settings.max_workers} workers share one cost budget (autovacuum_vacuum_cost_limit = "
            f"{settings.cost_limit}), so more workers alone make each one slower: raise the budget first."
            if raise_limit
            else ""
        )
        findings.append(
            {
                "id": "autovacuum-saturated",
                "category": "autovacuum",
                "severity": "attention",
                "title": f"All {settings.max_workers} autovacuum workers have been busy for the last half hour",
                "summary": (
                    f"In {saturated * 100:.0f}% of the samples over the last {WINDOW_MINUTES} minutes every "
                    "autovacuum worker was busy, so tables that need a vacuum wait in line and their dead rows "
                    f"keep growing.{budget}"
                ),
                "detail": (
                    f"saturated_share={saturated:.2f} autovacuum_max_workers={settings.max_workers} "
                    f"cost_limit={settings.cost_limit} cost_delay_ms={settings.cost_delay_ms:g} samples={len(samples)}"
                ),
                "suggested_action": (
                    "Check Table Health for the tables keeping the workers busy (a huge table being vacuumed for "
                    "hours, a wraparound vacuum). "
                    + (f"Raise the shared budget first ({limit_ddl}), then " if raise_limit else "")
                    + "consider raising autovacuum_max_workers (needs a restart)."
                ),
            }
        )

    if throttled is not None and throttled >= THROTTLED_SHARE and raise_limit:
        findings.append(
            {
                "id": "autovacuum-throttled",
                "category": "autovacuum",
                "severity": "attention",
                "title": "Autovacuum is mostly asleep: its cost limit is throttling it",
                "summary": (
                    f"Over the last {WINDOW_MINUTES} minutes the autovacuum workers spent about "
                    f"{throttled * 100:.0f}% of their time in VacuumDelay, pausing "
                    f"{settings.cost_delay_ms:g} ms each time their shared budget of {settings.cost_limit} was "
                    "used up. Vacuums take far longer than the disks need."
                ),
                "detail": (
                    f"throttled_share={throttled:.2f} cost_limit={settings.cost_limit} "
                    f"cost_delay_ms={settings.cost_delay_ms:g} samples={len(samples)}"
                ),
                "suggested_action": (
                    f"Raise autovacuum_vacuum_cost_limit: {limit_ddl} It takes effect on reload, and running "
                    "workers pick it up. Watch disk latency afterwards; lower it again if other queries suffer."
                ),
            }
        )
    return findings
