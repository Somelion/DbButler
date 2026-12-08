"""Severity thresholds shared across the live health-check endpoints.

Kept in one place so a threshold only needs tuning once, and so new checks
(Epic 3/4) can reuse the same scale rather than inventing their own.

The thresholds an admin can change on the Settings screen are read through
app/thresholds.py at call time; the module constants below are their
defaults (and what the tests compare against).
"""

from app import thresholds
from app.thresholds import DEFAULTS

# "info" is a notice, not a problem (e.g. a check that couldn't run for lack
# of a privilege): it ranks with healthy, so it never turns a tile amber or
# reaches an alert.
SEVERITY_RANK = {"unknown": 0, "healthy": 1, "info": 1, "attention": 2, "critical": 3}


def worse(a: str, b: str) -> str:
    return a if SEVERITY_RANK[a] >= SEVERITY_RANK[b] else b


# Databank guidance: >5-10% dead tuples on a large table signals bloat; the
# mockup's own worked example treats 42% as "attention," not "critical," so
# the critical threshold sits well above that rather than at 10-20%.
DEAD_PCT_ATTENTION = DEFAULTS["dead_pct_attention"]
DEAD_PCT_CRITICAL = DEFAULTS["dead_pct_critical"]


def dead_pct_severity(pct: float) -> str:
    if pct >= thresholds.get("dead_pct_critical"):
        return "critical"
    if pct >= thresholds.get("dead_pct_attention"):
        return "attention"
    return "healthy"


# A percentage alone turns a 20-row table with 15 dead rows red (Sprint 9):
# on a table that small, dead rows cost nothing measurable and autovacuum
# gets to them in its own time. Both floors must be met before the dead-row
# percentage counts. Size is the table's total on-disk size when known; with
# no size (no background sample yet) only the row floor applies.
DEAD_ROWS_MIN_TUPLES = DEFAULTS["dead_rows_min_tuples"]
DEAD_ROWS_MIN_TABLE_BYTES = DEFAULTS["dead_rows_min_table_mb"] * 1024 * 1024


def dead_rows_min_tuples() -> int:
    return thresholds.get("dead_rows_min_tuples")


def dead_rows_min_table_bytes() -> int:
    return int(thresholds.get("dead_rows_min_table_mb") * 1024 * 1024)


def dead_rows_counts(dead_tuples: int | None, table_bytes: int | None) -> bool:
    """Whether a table is past both floors, so its dead-row share counts."""
    if (dead_tuples or 0) < dead_rows_min_tuples():
        return False
    return table_bytes is None or table_bytes >= dead_rows_min_table_bytes()


def dead_rows_severity(pct: float, dead_tuples: int | None, table_bytes: int | None) -> str:
    if not dead_rows_counts(dead_tuples, table_bytes):
        return "healthy"
    return dead_pct_severity(pct)


# XID wraparound: alert past 1 billion (of the 2.147 billion hard ceiling).
# Multixact IDs are also 32-bit counters with the same ceiling, so mxid ages
# use the same scale.
WRAPAROUND_ATTENTION = DEFAULTS["wraparound_attention_millions"] * 1_000_000
WRAPAROUND_CRITICAL = DEFAULTS["wraparound_critical_millions"] * 1_000_000
# The hard ceiling the Dashboard tile shows the age as a share of (2^31):
# PostgreSQL stops assigning new IDs shortly before it.
WRAPAROUND_LIMIT = 2**31


def wraparound_critical() -> int:
    return thresholds.get("wraparound_critical_millions") * 1_000_000


def wraparound_severity(xid_age: int | None) -> str:
    if xid_age is None:
        return "unknown"
    if xid_age >= wraparound_critical():
        return "critical"
    if xid_age >= thresholds.get("wraparound_attention_millions") * 1_000_000:
        return "attention"
    return "healthy"


def cache_hit_severity(pct: float | None) -> str:
    """Databank target: cache hit ratio should stay above 95%."""
    if pct is None:
        return "unknown"
    if pct >= thresholds.get("cache_hit_healthy_pct"):
        return "healthy"
    if pct >= thresholds.get("cache_hit_critical_pct"):
        return "attention"
    return "critical"


# Per-table cache hit % (Table Health) only means something once the table
# has read a real number of blocks from outside shared_buffers since the
# stats reset: a rarely-read table with 3 of 10 reads from disk is 70% and
# harmless (Sprint 10). Below this many heap block reads it stays neutral.
TABLE_CACHE_HIT_MIN_BLOCK_READS = DEFAULTS["table_cache_hit_min_block_reads"]


def table_cache_hit_severity(pct: float | None, heap_blocks_read: int | None) -> str:
    if heap_blocks_read is None or heap_blocks_read < thresholds.get("table_cache_hit_min_block_reads"):
        return "unknown"
    return cache_hit_severity(pct)


def checkpoint_severity(timed: int, requested: int) -> str:
    """A low timed/total ratio means checkpoints are mostly forced by write
    pressure rather than happening on schedule — a WAL-tuning signal."""
    total = timed + requested
    if total == 0:
        return "unknown"
    ratio = timed / total
    if ratio >= 0.8:
        return "healthy"
    if ratio >= 0.5:
        return "attention"
    return "critical"


# A session idle in a transaction holds locks and blocks vacuum on whatever
# it has touched, even though it isn't running a query right now.
IDLE_IN_TX_ATTENTION_SECONDS = DEFAULTS["idle_in_tx_attention_seconds"]
IDLE_IN_TX_CRITICAL_SECONDS = DEFAULTS["idle_in_tx_critical_seconds"]


def idle_in_tx_severity(seconds: int | None) -> str:
    if seconds is None:
        return "healthy"
    if seconds >= thresholds.get("idle_in_tx_critical_seconds"):
        return "critical"
    if seconds >= thresholds.get("idle_in_tx_attention_seconds"):
        return "attention"
    return "healthy"


# An actively-running query (not idle, not idle-in-transaction) held open
# this long is either a genuinely long-running batch job or a query stuck
# behind something else — distinct from idle-in-tx (a dangling open
# transaction with no query running at all), so it gets its own, more
# generous thresholds: a five-minute query isn't unusual the way a
# five-minute idle transaction is.
LONG_RUNNING_QUERY_ATTENTION_SECONDS = DEFAULTS["long_query_attention_seconds"]
LONG_RUNNING_QUERY_CRITICAL_SECONDS = DEFAULTS["long_query_critical_seconds"]


def long_running_query_severity(seconds: int | None) -> str:
    if seconds is None:
        return "healthy"
    if seconds >= thresholds.get("long_query_critical_seconds"):
        return "critical"
    if seconds >= thresholds.get("long_query_attention_seconds"):
        return "attention"
    return "healthy"


# Databank guidance (Connection Pooling.md): approaching max_connections risks
# outright connection refusals for new sessions, so the warning band starts
# well before the hard ceiling.
CONNECTION_POOL_ATTENTION_PCT = DEFAULTS["connections_attention_pct"]
CONNECTION_POOL_CRITICAL_PCT = DEFAULTS["connections_critical_pct"]


def connection_pool_severity(used_pct: float) -> str:
    if used_pct >= thresholds.get("connections_critical_pct"):
        return "critical"
    if used_pct >= thresholds.get("connections_attention_pct"):
        return "attention"
    return "healthy"


# The xmin horizon: the oldest snapshot or transaction still needed by a
# session, a prepared transaction or a replication slot. VACUUM can't remove
# a row version deleted after it, so a horizon held back for long is why
# "autovacuum runs but dead rows don't go away". Judged by both how long it's
# been held and how many transactions have run since; held_seconds is None
# for a replication slot, which has no start time.
XMIN_HORIZON_ATTENTION_SECONDS = 30 * 60
XMIN_HORIZON_CRITICAL_SECONDS = 4 * 3600
XMIN_HORIZON_ATTENTION_AGE = 10_000_000
XMIN_HORIZON_CRITICAL_AGE = 100_000_000


def xmin_horizon_severity(xmin_age: int | None, held_seconds: int | None) -> str:
    xmin_age = xmin_age or 0
    held_seconds = held_seconds or 0
    if xmin_age >= XMIN_HORIZON_CRITICAL_AGE or held_seconds >= XMIN_HORIZON_CRITICAL_SECONDS:
        return "critical"
    if xmin_age >= XMIN_HORIZON_ATTENTION_AGE or held_seconds >= XMIN_HORIZON_ATTENTION_SECONDS:
        return "attention"
    return "healthy"


# A tracked query's EXPLAIN plan changed shape (app/plan_fingerprint.py)
# between two captures — thresholds are on the ratio of post-change to
# pre-change mean latency (routers/plan_regressions.py), not an absolute ms
# value, since "slow" only means something relative to what this specific
# query normally costs.
PLAN_REGRESSION_ATTENTION_RATIO = 1.5
PLAN_REGRESSION_CRITICAL_RATIO = 3.0


def plan_regression_severity(ratio: float) -> str:
    if ratio >= PLAN_REGRESSION_CRITICAL_RATIO:
        return "critical"
    if ratio >= PLAN_REGRESSION_ATTENTION_RATIO:
        return "attention"
    return "healthy"


# A connected replica (physical standby or logical subscriber — Postgres
# exposes both identically in pg_stat_replication) falling behind means
# stale reads and a replica that's further from being a usable failover
# target the longer it persists. Same order of magnitude as idle-in-tx,
# since both are "how long has something been stuck" signals.
REPLICATION_LAG_ATTENTION_SECONDS = DEFAULTS["replication_lag_attention_seconds"]
REPLICATION_LAG_CRITICAL_SECONDS = DEFAULTS["replication_lag_critical_seconds"]


def replication_lag_severity(lag_seconds: float | None) -> str:
    """None means pg_stat_replication.replay_lag hasn't been computed yet
    (right after connecting, or the replica isn't reporting feedback) —
    reported as unknown rather than guessed at."""
    if lag_seconds is None:
        return "unknown"
    if lag_seconds >= thresholds.get("replication_lag_critical_seconds"):
        return "critical"
    if lag_seconds >= thresholds.get("replication_lag_attention_seconds"):
        return "attention"
    return "healthy"


# An inactive replication slot retains WAL for whatever consumer used to
# read it regardless of size — but a slot inactive for a few seconds with
# negligible retained WAL (e.g. right after creation, before its consumer's
# first connection) isn't worth an alert yet. wal_status ('lost'/
# 'unreserved'/'extended'/'reserved', PostgreSQL 13+) is Postgres's own,
# more authoritative signal when available and always overrides the size
# floor below.
INACTIVE_SLOT_MIN_RETAINED_BYTES = 100 * 1024 * 1024


def replication_slot_severity(active: bool, wal_status: str | None, retained_bytes: int | None) -> str:
    """retained_bytes is None when the slot's restart_lsn is NULL — a slot
    that never reserved WAL, or one whose WAL was already removed
    (wal_status 'lost'), which is exactly when it matters most, so None
    must never crash the comparison below."""
    if active:
        return "healthy"
    if wal_status == "lost":
        return "critical"
    if wal_status == "unreserved":
        return "attention"
    if retained_bytes is not None and retained_bytes >= INACTIVE_SLOT_MIN_RETAINED_BYTES:
        return "attention"
    return "healthy"


def wal_archiving_severity(failed_count: int, last_archived_time, last_failed_time) -> str:
    """pg_stat_archiver.failed_count > 0 means WAL archiving has failed at
    least once since the last stats reset. Whether that's an active,
    ongoing problem or an old blip already recovered from depends on
    whether the most recent failure is more recent than the most recent
    success — comparing the two timestamps avoids needing a "how stale is
    too stale" heuristic that a quiet/idle database would false-positive on."""
    if failed_count <= 0:
        return "healthy"
    if last_archived_time is None or (last_failed_time is not None and last_failed_time > last_archived_time):
        return "critical"
    return "attention"


# max_wal_size is a soft target Postgres can and does exceed between
# checkpoints under normal load — only a WAL directory well past it signals
# something is actually preventing cleanup (failed archiving, a stalled or
# orphaned replication slot, a stuck replication connection).
WAL_DIR_SIZE_ATTENTION_RATIO = 2.0
WAL_DIR_SIZE_CRITICAL_RATIO = 5.0


def wal_dir_size_severity(wal_dir_bytes: int, max_wal_size_bytes: int) -> str:
    if max_wal_size_bytes <= 0:
        return "unknown"
    ratio = wal_dir_bytes / max_wal_size_bytes
    if ratio >= WAL_DIR_SIZE_CRITICAL_RATIO:
        return "critical"
    if ratio >= WAL_DIR_SIZE_ATTENTION_RATIO:
        return "attention"
    return "healthy"


# A client waiting at all for a pooled server connection (PgBouncer's own
# cl_waiting) means the pool is momentarily undersized for demand; a wait
# of any real duration compounds into the request-latency-cascade research
# calls out as the actual failure mode behind "connection exhaustion," not
# just a raw connection count.
POOLER_MAXWAIT_CRITICAL_SECONDS = 5


def pooler_severity(cl_waiting: int, maxwait_seconds: float) -> str:
    if cl_waiting <= 0:
        return "healthy"
    if maxwait_seconds >= POOLER_MAXWAIT_CRITICAL_SECONDS:
        return "critical"
    return "attention"


# How long since the least-recently-vacuumed table with live rows was last
# touched by autovacuum or a manual VACUUM, either counts. A table that's
# never been vacuumed at all (days_since_last_vacuum=None) is worse than any
# finite staleness — its own Table Health finding
# (table_health_advisor.py::find_never_vacuumed) already flags this per
# table; this is the same signal rolled up to a single Dashboard tile.
AUTOVACUUM_STALE_ATTENTION_DAYS = DEFAULTS["autovacuum_stale_attention_days"]
AUTOVACUUM_STALE_CRITICAL_DAYS = DEFAULTS["autovacuum_stale_critical_days"]


def autovacuum_staleness_severity(days_since_last_vacuum: float | None) -> str:
    if days_since_last_vacuum is None:
        return "critical"
    if days_since_last_vacuum >= thresholds.get("autovacuum_stale_critical_days"):
        return "critical"
    if days_since_last_vacuum >= thresholds.get("autovacuum_stale_attention_days"):
        return "attention"
    return "healthy"
