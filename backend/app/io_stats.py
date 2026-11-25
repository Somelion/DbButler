"""Postgres I/O, WAL and checkpoint counters (Sprint 14), turned into
per-second rates between two readings for the Trends "I/O" panel and the
I/O-bound finding.

What is read, by server version:

- pg_stat_io (PostgreSQL 16+): bytes read and written per backend type
  (client backend, checkpointer, background writer, autovacuum worker, ...).
  PostgreSQL 18 reports bytes directly (read_bytes/write_bytes/extend_bytes)
  and dropped op_bytes; 16 and 17 report operations times op_bytes. The
  columns are taken from the view itself, as for pg_stat_statements. WAL
  rows (object 'wal', PostgreSQL 18) are left out: WAL has its own series.
  Before 16 there's no per-backend breakdown; the current database's
  blocks read (pg_stat_database) stand in as one "all backends" read series.
- WAL bytes: the current WAL position (pg_current_wal_lsn), on any
  version — nothing on a standby, which writes no WAL of its own.
- Checkpoints: pg_stat_checkpointer (17+) or pg_stat_bgwriter: checkpoints
  done and buffers the checkpointer wrote.
- Read wait: the current database's blk_read_time, the time spent waiting
  on data file reads. Only counted with track_io_timing on.

Every counter is cumulative since the last statistics reset; a counter
that went backwards gives no rate for that interval.
"""

from dataclasses import dataclass, field

IO_COLUMNS_QUERY = """
    SELECT attname FROM pg_attribute
    WHERE attrelid = to_regclass('pg_catalog.pg_stat_io') AND attnum > 0 AND NOT attisdropped
"""

SERVER_INFO_QUERY = """
    SELECT current_setting('server_version_num')::int, current_setting('block_size')::int,
           current_setting('track_io_timing') = 'on', pg_is_in_recovery()
"""

WAL_POSITION_QUERY = """
    SELECT CASE WHEN pg_is_in_recovery() THEN NULL
                ELSE pg_wal_lsn_diff(pg_current_wal_lsn(), '0/0')::float8 END
"""

CHECKPOINTER_QUERY = "SELECT (num_timed + num_requested)::float8, buffers_written::float8 FROM pg_stat_checkpointer"
CHECKPOINTER_QUERY_LEGACY = (
    "SELECT (checkpoints_timed + checkpoints_req)::float8, buffers_checkpoint::float8 FROM pg_stat_bgwriter"
)

DATABASE_IO_QUERY = """
    SELECT blks_read::float8, blk_read_time::float8
    FROM pg_stat_database WHERE datname = current_database()
"""

ALL_BACKENDS = "all backends"


def build_io_query(columns: set[str]) -> str | None:
    """Bytes read and written per backend type from pg_stat_io, or None
    when the view doesn't exist (before PostgreSQL 16)."""
    if not columns:
        return None
    if "read_bytes" in columns:
        read = "read_bytes"
        write = "coalesce(write_bytes, 0) + coalesce(extend_bytes, 0)"
    else:
        read = "reads * op_bytes"
        write = "(coalesce(writes, 0) + coalesce(extends, 0)) * op_bytes"
    wal_filter = "WHERE object <> 'wal'" if "object" in columns else ""
    return f"""
        SELECT backend_type, coalesce(sum({read}), 0)::float8, coalesce(sum({write}), 0)::float8
        FROM pg_stat_io
        {wal_filter}
        GROUP BY backend_type
    """


def checkpointer_query(version_num: int) -> str:
    return CHECKPOINTER_QUERY if version_num >= 170000 else CHECKPOINTER_QUERY_LEGACY


@dataclass
class IoSample:
    at_epoch: float
    block_size: int = 8192
    track_io_timing: bool = False
    # backend type -> (bytes read, bytes written), cumulative
    by_backend: dict = field(default_factory=dict)
    wal_bytes: float | None = None
    checkpoints: float | None = None
    checkpoint_buffers: float | None = None
    read_time_ms: float | None = None


def _rate(prev: float | None, cur: float | None, seconds: float) -> float | None:
    if prev is None or cur is None or seconds <= 0 or cur < prev:
        return None
    return (cur - prev) / seconds


def io_metric_values(prev: IoSample | None, cur: IoSample) -> list[tuple[str, float, dict | None]]:
    """(metric_name, value, labels) rows for metric_points:

    io_read_bytes_per_second / io_write_bytes_per_second  {backend_type}
    wal_bytes_per_second
    checkpoint_write_bytes_per_second   buffers the checkpointer wrote
    checkpoints_per_hour
    io_read_wait_per_second             sessions waiting on reads (track_io_timing)

    A backend type that has never read or written anything gets no row, so
    the chart isn't cluttered with flat zero lines."""
    if prev is None:
        return []
    seconds = cur.at_epoch - prev.at_epoch
    if seconds <= 0:
        return []
    values: list[tuple[str, float, dict | None]] = []
    for backend_type, (read_bytes, write_bytes) in sorted(cur.by_backend.items()):
        if not read_bytes and not write_bytes:
            continue
        prev_read, prev_write = prev.by_backend.get(backend_type, (None, None))
        labels = {"backend_type": backend_type}
        read_rate = _rate(prev_read, read_bytes, seconds)
        write_rate = _rate(prev_write, write_bytes, seconds)
        if read_rate is not None:
            values.append(("io_read_bytes_per_second", round(read_rate, 1), labels))
        if write_rate is not None:
            values.append(("io_write_bytes_per_second", round(write_rate, 1), labels))
    wal = _rate(prev.wal_bytes, cur.wal_bytes, seconds)
    if wal is not None:
        values.append(("wal_bytes_per_second", round(wal, 1), None))
    buffers = _rate(prev.checkpoint_buffers, cur.checkpoint_buffers, seconds)
    if buffers is not None:
        values.append(("checkpoint_write_bytes_per_second", round(buffers * cur.block_size, 1), None))
    checkpoints = _rate(prev.checkpoints, cur.checkpoints, seconds)
    if checkpoints is not None:
        values.append(("checkpoints_per_hour", round(checkpoints * 3600, 2), None))
    if cur.track_io_timing:
        read_wait = _rate(prev.read_time_ms, cur.read_time_ms, seconds)
        if read_wait is not None:
            values.append(("io_read_wait_per_second", round(read_wait / 1000.0, 4), None))
    return values


def read_io_sample(cur, at_epoch: float) -> IoSample:
    """Reads one IoSample on an open target cursor (autocommit, so one
    failing read doesn't abort the rest — the caller records the error)."""
    cur.execute(SERVER_INFO_QUERY)
    version_num, block_size, track_io_timing, _in_recovery = cur.fetchone()
    sample = IoSample(at_epoch=at_epoch, block_size=block_size, track_io_timing=track_io_timing)

    cur.execute(IO_COLUMNS_QUERY)
    io_query = build_io_query({row[0] for row in cur.fetchall()})
    cur.execute(DATABASE_IO_QUERY)
    blocks_read, read_time_ms = cur.fetchone() or (None, None)
    sample.read_time_ms = read_time_ms
    if io_query is not None:
        cur.execute(io_query)
        sample.by_backend = {backend_type: (read, write) for backend_type, read, write in cur.fetchall()}
    elif blocks_read is not None:
        # Before PostgreSQL 16: this database's reads only, no writes per backend.
        sample.by_backend = {ALL_BACKENDS: (blocks_read * block_size, None)}

    cur.execute(WAL_POSITION_QUERY)
    sample.wal_bytes = cur.fetchone()[0]
    cur.execute(checkpointer_query(version_num))
    row = cur.fetchone()
    if row:
        sample.checkpoints, sample.checkpoint_buffers = row
    return sample
