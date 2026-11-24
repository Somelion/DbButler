"""Workload pattern of a table (Sprint 12), from its write counters.

A DBA reads a table's inserts, updates and deletes before judging its
dead-row percentage: 60% dead is an emergency on an orders table and a
normal Tuesday on a job queue. The class changes which findings are raised
and what they advise (app/table_health_advisor.py, routers/dashboard.py):

  queue        rows go in and come out again (a job/outbox queue), or a few
               rows are updated over and over (a ShedLock-style lock table).
               Dead rows are its normal state: no dead-% finding, but
               physical bloat still counts, and autovacuum should trigger on
               an absolute row count rather than a percentage.
  append_only  almost only inserts (logs, events, measurements). Suggests
               BRIN on the insertion-ordered column and time partitioning.
  hot_update   mostly updates of existing rows. HOT updates (fillfactor)
               and a tighter autovacuum trigger matter most.
  mixed        a bit of everything.
  quiet        too few writes to say.

The counters are cumulative since the last statistics reset (Table Health)
or the growth over a window (Workload Map). Pure functions only.
"""

QUEUE = "queue"
APPEND_ONLY = "append_only"
HOT_UPDATE = "hot_update"
MIXED = "mixed"
QUIET = "quiet"

CLASSES = (QUEUE, APPEND_ONLY, HOT_UPDATE, MIXED, QUIET)

# Fewer writes than this since the reset: no pattern worth naming.
MIN_WRITES = 1_000
# Queue: deleted at least this share of what was inserted, and pushed at
# least this many times its current row count through the table.
QUEUE_DELETE_RATIO = 0.8
QUEUE_TURNOVER = 2.0
# Lock table: updated at least this many times its row count, and small.
LOCK_TABLE_UPDATES_PER_ROW = 100
LOCK_TABLE_MAX_ROWS = 10_000
# Append-only: updates and deletes together at most this share of writes.
APPEND_ONLY_MAX_CHANGE_SHARE = 0.02
# Hot update: updates at least this share of writes, and at least one
# update per live row on average.
HOT_UPDATE_MIN_SHARE = 0.6


def classify_table(n_live_tup, n_tup_ins, n_tup_upd, n_tup_del) -> str:
    live = max(int(n_live_tup or 0), 0)
    ins = int(n_tup_ins or 0)
    upd = int(n_tup_upd or 0)
    dele = int(n_tup_del or 0)
    writes = ins + upd + dele
    if writes < MIN_WRITES:
        return QUIET
    rows = max(live, 1)
    if ins >= MIN_WRITES and dele >= QUEUE_DELETE_RATIO * ins and ins >= QUEUE_TURNOVER * rows:
        return QUEUE
    if live <= LOCK_TABLE_MAX_ROWS and upd >= LOCK_TABLE_UPDATES_PER_ROW * rows:
        return QUEUE
    if (upd + dele) <= APPEND_ONLY_MAX_CHANGE_SHARE * writes:
        return APPEND_ONLY
    if upd >= HOT_UPDATE_MIN_SHARE * writes and upd >= rows:
        return HOT_UPDATE
    return MIXED


def tolerates_dead_rows(workload_class: str | None) -> bool:
    """A queue or lock table lives with a high dead-row share: judge it by
    its physical size (bloat) instead."""
    return workload_class == QUEUE


CLASS_LABELS = {
    QUEUE: "queue / lock table",
    APPEND_ONLY: "append-only",
    HOT_UPDATE: "hot-update",
    MIXED: "mixed",
    QUIET: "quiet",
}

QUEUE_BLOAT_NOTE = (
    " This is a queue or lock table (rows are inserted and removed, or the same few rows updated, over and "
    "over), so dead rows are its normal state; what matters is that VACUUM runs often enough for the space "
    "to be reused and the file to stay small. Tune its autovacuum to trigger on a row count (see the "
    "suggestion for this table) before rebuilding it."
)
