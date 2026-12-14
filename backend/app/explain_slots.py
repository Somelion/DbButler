"""How many EXPLAIN ANALYZE runs DbButler has going against one database at
a time, and stopping a run that is still going.

EXPLAIN ANALYZE really executes the query, for up to
EXPLAIN_ANALYZE_STATEMENT_TIMEOUT_MS, so a handful started at once is real
load on a production database. Every path that runs one — POST …/explain,
EXPLAIN History runs and the AI Query Analysis — takes a slot from here
first, and is refused (HTTP 429) when the database already has
`explain_max_active` of them going (Settings → Thresholds → Limits,
app/thresholds.py; default 2).

The background paths take the slot in the request, so the user is told
straight away, and hand it to their task, which releases it when the
EXPLAIN is over. A running EXPLAIN's target connection is registered under
the run's id, so a stop can cancel the statement on the server
(request_stop) instead of waiting for it to finish.

In-process state, which is enough because the backend runs a single worker
process — the same assumption the startup clean-up of pending runs makes
(fail_interrupted_explain_runs)."""

import logging
import threading
import uuid

import psycopg

from app import thresholds

logger = logging.getLogger(__name__)

_lock = threading.Lock()
# target_id -> EXPLAINs holding a slot on it right now.
_active: dict[uuid.UUID, int] = {}
# run id -> the target connection its EXPLAIN is running on.
_connections: dict[uuid.UUID, object] = {}
# Runs asked to stop before their connection was registered.
_stopped: set[uuid.UUID] = set()


class ExplainLimitReached(Exception):
    """The database already has as many EXPLAIN ANALYZE runs as allowed."""

    def __init__(self, limit: int):
        self.limit = limit
        super().__init__(
            f"{limit} EXPLAIN ANALYZE run(s) are already going on this database, which is the limit. "
            "Wait for one to finish, or stop one under Queries → EXPLAIN History."
        )


class Slot:
    """One EXPLAIN's place on a target. release() is safe to call more than
    once, so a task can release early and again in its finally."""

    def __init__(self, target_id: uuid.UUID):
        self.target_id = target_id
        self._released = False

    def release(self) -> None:
        with _lock:
            if self._released:
                return
            self._released = True
            remaining = _active.get(self.target_id, 0) - 1
            if remaining > 0:
                _active[self.target_id] = remaining
            else:
                _active.pop(self.target_id, None)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()
        return False


def limit() -> int:
    return int(thresholds.get("explain_max_active"))


def acquire(target_id: uuid.UUID) -> Slot:
    """A slot on this target, or ExplainLimitReached."""
    allowed = limit()
    with _lock:
        if _active.get(target_id, 0) >= allowed:
            raise ExplainLimitReached(allowed)
        _active[target_id] = _active.get(target_id, 0) + 1
    return Slot(target_id)


def active_count(target_id: uuid.UUID) -> int:
    with _lock:
        return _active.get(target_id, 0)


def register_connection(run_id: uuid.UUID, conn) -> bool:
    """Called once the run's target connection is open, before the EXPLAIN.
    False when the run was stopped meanwhile: don't start it."""
    with _lock:
        if run_id in _stopped:
            return False
        _connections[run_id] = conn
        return True


def unregister(run_id: uuid.UUID) -> None:
    """The run is over (any outcome)."""
    with _lock:
        _connections.pop(run_id, None)
        _stopped.discard(run_id)


def request_stop(run_id: uuid.UUID) -> bool:
    """Stops the run's EXPLAIN: cancels the statement on the server when it
    is running, or keeps it from starting when it isn't yet. True when a
    running statement was sent a cancel."""
    with _lock:
        conn = _connections.get(run_id)
        if conn is None:
            _stopped.add(run_id)
            return False
    try:
        conn.cancel_safe()
    except psycopg.Error as exc:
        # The statement still ends at its statement_timeout.
        logger.warning("Could not cancel the EXPLAIN of run %s on the target: %s", run_id, exc)
        return False
    return True
