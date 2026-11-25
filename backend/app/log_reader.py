"""Reading new server log bytes from a log source (Sprint 15) — a log
directory mounted read-only into the backend, or the server's own current
log file over SQL (pg_read_binary_file). Parsing is app/server_logs.py's.

Each read continues from a cursor (file, byte offset) and returns only
complete records, at most MAX_READ_BYTES per call, so a large backlog is
worked off over several cycles. When the server has moved on to a new file
(rotation), the rest of the old one is read first.

A first read (no cursor yet) starts INITIAL_TAIL_BYTES before the end of
the newest file rather than at the start of history: the Time Machine is
about what happens from now on, and an old log can be uploaded instead.
"""

import os
from dataclasses import dataclass
from datetime import timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from psycopg.types.json import Jsonb

from app.server_logs import LogEvent, complete_prefix_length

MAX_READ_BYTES = 8 * 1024 * 1024
INITIAL_TAIL_BYTES = 2 * 1024 * 1024
FILE_SUFFIXES = {"csvlog": ".csv", "jsonlog": ".json"}


class LogSourceError(Exception):
    """The source can't be read. The message is shown to the user."""


@dataclass
class LogChunk:
    file: str | None
    data: bytes  # complete records only
    next_file: str | None
    next_offset: int | None


def _skip_partial_first_record(data: bytes) -> bytes:
    """Starting mid-file lands inside a record: drop up to the first
    newline. (A csvlog record with a newline inside a quoted message may
    still yield one unreadable fragment, which the parser counts and
    skips.)"""
    newline = data.find(b"\n")
    return data[newline + 1 :] if newline >= 0 else b""


# --- Mounted directory ------------------------------------------------------------------


def resolve_log_directory(path: str, root: str) -> str:
    """The real path of `path`, which must be a directory inside `root`
    (SERVER_LOG_ROOT). Raises LogSourceError otherwise — the backend must
    never become a reader for arbitrary files."""
    if not path or not os.path.isabs(path):
        raise LogSourceError(f"The log directory must be an absolute path under {root}, e.g. {root}/db1.")
    real_root = os.path.realpath(root)
    real = os.path.realpath(path)
    if os.path.commonpath([real, real_root]) != real_root:
        raise LogSourceError(f"The log directory must be inside {root} (mounted read-only into the backend).")
    if not os.path.isdir(real):
        raise LogSourceError(f"{path} isn't a directory the backend can see. Is it mounted under {root}?")
    return real


def list_log_files(directory: str, fmt: str) -> list[str]:
    """Log files of this format, oldest first (by modification time, then
    name — PostgreSQL's default log_filename sorts by time as well).
    Symlinks pointing outside the directory are skipped."""
    suffix = FILE_SUFFIXES[fmt]
    files = []
    try:
        names = os.listdir(directory)
    except OSError as exc:
        raise LogSourceError(f"Can't list {directory}: {exc.strerror or exc}") from exc
    for name in names:
        if not name.endswith(suffix):
            continue
        full = os.path.join(directory, name)
        real = os.path.realpath(full)
        if os.path.dirname(real) != directory or not os.path.isfile(real):
            continue
        try:
            files.append((os.path.getmtime(real), name))
        except OSError:
            continue
    return [name for _mtime, name in sorted(files)]


def _read_file(path: str, offset: int, limit: int) -> bytes:
    try:
        with open(path, "rb") as handle:
            handle.seek(offset)
            return handle.read(limit)
    except OSError as exc:
        raise LogSourceError(f"Can't read {os.path.basename(path)}: {exc.strerror or exc}") from exc


def read_directory(directory: str, fmt: str, cursor_file: str | None, cursor_offset: int | None) -> LogChunk:
    files = list_log_files(directory, fmt)
    if not files:
        raise LogSourceError(f"No {FILE_SUFFIXES[fmt]} log files in {directory} — is log_destination {fmt}?")

    if cursor_file is None or cursor_file not in files:
        if cursor_file is not None:
            # The cursor's file was removed (rotated away): continue with the
            # first file newer than it by name, else the newest.
            newer = [name for name in files if name > cursor_file]
            name, offset, fresh = (newer[0], 0, False) if newer else (files[-1], 0, False)
        else:
            name = files[-1]
            size = os.path.getsize(os.path.join(directory, name))
            offset, fresh = max(0, size - INITIAL_TAIL_BYTES), True
    else:
        name, offset, fresh = cursor_file, cursor_offset or 0, False

    path = os.path.join(directory, name)
    size = os.path.getsize(path)
    if offset > size:  # truncated in place (log_truncate_on_rotation)
        offset = 0
    raw = _read_file(path, offset, MAX_READ_BYTES)
    skipped = 0
    if fresh and offset > 0:
        trimmed = _skip_partial_first_record(raw)
        skipped = len(raw) - len(trimmed)
        raw = trimmed
    complete = complete_prefix_length(raw, fmt)
    next_offset = offset + skipped + complete

    # Finished this file and a newer one exists: move on next cycle. A
    # trailing half record in a file the server has left (a crash mid-write)
    # will never complete, so it doesn't hold the reader back either.
    later = files[files.index(name) + 1 :]
    if later and (next_offset >= size or (complete == 0 and len(raw) < MAX_READ_BYTES)):
        return LogChunk(file=name, data=raw[:complete], next_file=later[0], next_offset=0)
    if complete == 0 and len(raw) >= MAX_READ_BYTES:
        raise LogSourceError(f"{name} has a record larger than {MAX_READ_BYTES // 1024**2} MB; it can't be read.")
    return LogChunk(file=name, data=raw[:complete], next_file=name, next_offset=next_offset)


# --- pg_read_binary_file ------------------------------------------------------------------

READ_PRIVILEGE_QUERY = """
    SELECT has_function_privilege('pg_catalog.pg_read_binary_file(text, bigint, bigint, boolean)', 'EXECUTE'),
           has_function_privilege('pg_catalog.pg_stat_file(text, boolean)', 'EXECUTE')
"""
CURRENT_LOGFILE_QUERY = "SELECT pg_current_logfile(%s)"
FILE_SIZE_QUERY = "SELECT size FROM pg_stat_file(%s, true)"
READ_QUERY = "SELECT pg_read_binary_file(%s, %s, %s, true)"


def check_sql_access(cur, fmt: str) -> str:
    """The server's current log file for this format, or LogSourceError
    saying what's missing. Privileges are checked first: a failed call
    would abort the caller's transaction."""
    cur.execute(READ_PRIVILEGE_QUERY)
    can_read, can_stat = cur.fetchone()
    if not (can_read and can_stat):
        raise LogSourceError(
            "The role DbButler connects as may not read server files. Grant it (as a superuser): "
            "GRANT EXECUTE ON FUNCTION pg_catalog.pg_read_binary_file(text, bigint, bigint, boolean) TO <role>; "
            "GRANT EXECUTE ON FUNCTION pg_catalog.pg_stat_file(text, boolean) TO <role>; "
            "and, when log_directory is outside the data directory, GRANT pg_read_server_files TO <role>;"
        )
    cur.execute(CURRENT_LOGFILE_QUERY, (fmt,))
    current = cur.fetchone()[0]
    if not current:
        raise LogSourceError(
            f"The server isn't writing a {fmt} log. Set logging_collector = on and add {fmt} to log_destination."
        )
    return current


def _sql_size(cur, path: str) -> int | None:
    cur.execute(FILE_SIZE_QUERY, (path,))
    row = cur.fetchone()
    return row[0] if row else None


def _sql_read(cur, path: str, offset: int, limit: int) -> bytes:
    cur.execute(READ_QUERY, (path, offset, limit))
    value = cur.fetchone()[0]
    return bytes(value) if value is not None else b""


def read_via_sql(cur, fmt: str, cursor_file: str | None, cursor_offset: int | None) -> LogChunk:
    current = check_sql_access(cur, fmt)
    if cursor_file is not None and cursor_file != current:
        # Rotated: finish the old file if it's still there, then move on.
        size = _sql_size(cur, cursor_file)
        offset = cursor_offset or 0
        if size is not None and offset < size:
            raw = _sql_read(cur, cursor_file, offset, MAX_READ_BYTES)
            complete = complete_prefix_length(raw, fmt)
            done = offset + complete >= size
            return LogChunk(
                file=cursor_file,
                data=raw[:complete],
                next_file=current if done else cursor_file,
                next_offset=0 if done else offset + complete,
            )
        cursor_file, cursor_offset = current, 0

    size = _sql_size(cur, current) or 0
    fresh = cursor_file is None
    offset = max(0, size - INITIAL_TAIL_BYTES) if fresh else (cursor_offset or 0)
    if offset > size:
        offset = 0
    raw = _sql_read(cur, current, offset, MAX_READ_BYTES)
    skipped = 0
    if fresh and offset > 0:
        trimmed = _skip_partial_first_record(raw)
        skipped = len(raw) - len(trimmed)
        raw = trimmed
    complete = complete_prefix_length(raw, fmt)
    return LogChunk(file=current, data=raw[:complete], next_file=current, next_offset=offset + skipped + complete)


# --- Time zone and storing ------------------------------------------------------------------


def zone_from_name(name: str | None) -> tuple[tzinfo, str]:
    """(zone, its name) for a log_timezone value or an IANA name typed by
    the user; UTC when it's empty or unknown here (no tz database)."""
    if name:
        if name.upper() in ("UTC", "GMT", "Z"):
            return timezone.utc, "UTC"
        try:
            return ZoneInfo(name), name
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return timezone.utc, "UTC"


def target_log_timezone(cur) -> tuple[tzinfo, str]:
    """The zone the server writes its log timestamps in."""
    cur.execute("SHOW log_timezone")
    return zone_from_name(cur.fetchone()[0])


INSERT_EVENT_SQL = """
    INSERT INTO log_events
        (target_id, occurred_at, kind, severity, pid, summary, detail, queryid, query_shape, source, fingerprint)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT (target_id, fingerprint) DO NOTHING
"""


def insert_events(cur, target_id, events: list[LogEvent], source: str) -> int:
    """Stores parsed (already masked) events; returns how many were new.
    Lines read before (a repeated upload) are skipped by fingerprint."""
    inserted = 0
    for event in events:
        cur.execute(
            INSERT_EVENT_SQL,
            (
                target_id,
                event.occurred_at,
                event.kind,
                event.severity,
                event.pid,
                event.summary,
                Jsonb(event.detail) if event.detail else None,
                event.queryid,
                event.query_shape,
                source,
                event.fingerprint,
            ),
        )
        inserted += cur.rowcount
    return inserted
