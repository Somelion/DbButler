"""Shared pg_stat_statements plumbing — used by the query-stats endpoint and
by the dashboard's findings check, so the enable-it message stays one string.
"""

from app.sql_ident import quote_ident

# Where the extension lives, whether that schema is the FIRST one on this
# session's search_path, and whether the role may use it. Managed PostgreSQL
# services (and careful DBAs) often install extensions into their own schema
# (CREATE EXTENSION pg_stat_statements SCHEMA extensions) — then the
# unqualified name every query here uses doesn't resolve.
#
# First, not just "on it" (security audit 2026-11-25, M3): with a path like
# "$user", public, extensions, a database user allowed to create objects in
# public (everyone, before PostgreSQL 15) could plant a public
# .pg_stat_statements view or function, and DbButler would run it with its
# own role on every collection cycle. Only pg_catalog (always searched
# first, and nobody can create objects there) comes before the extension's
# schema once it is first.
EXTENSION_LOCATION_QUERY = """
    SELECT n.nspname,
           coalesce(n.nspname = (current_schemas(false))[1], false),
           has_schema_privilege(n.oid, 'USAGE')
    FROM pg_extension e
    JOIN pg_namespace n ON n.oid = e.extnamespace
    WHERE e.extname = 'pg_stat_statements'
"""

# Puts a schema at the front of this session's search_path (before whatever
# it has; a later duplicate entry is harmless).
PREPEND_SEARCH_PATH_QUERY = """
    SELECT set_config(
        'search_path',
        CASE WHEN current_setting('search_path') = '' THEN quote_ident(%(schema)s)
             ELSE quote_ident(%(schema)s) || ', ' || current_setting('search_path') END,
        false
    )
"""

# total_time/mean_time were renamed to total_exec_time/mean_exec_time in
# PostgreSQL 13, when pg_stat_statements started tracking planning time
# separately from execution time — this app's stated minimum server
# version. A server older than this can still have the extension
# *installed*, just under the old column names TOP_QUERIES_QUERY doesn't
# use, so "installed" alone doesn't guarantee these queries will run —
# is_enabled below checks both, not just the extension.
MIN_SERVER_VERSION_NUM = 130000

NOT_INSTALLED_MESSAGE = (
    "The pg_stat_statements extension isn't enabled on this database. Add "
    "'pg_stat_statements' to shared_preload_libraries in postgresql.conf, restart "
    "PostgreSQL, then run: CREATE EXTENSION pg_stat_statements;"
)

NO_SCHEMA_ACCESS_MESSAGE = (
    "pg_stat_statements is installed in schema {schema}, but the role DbButler connects as may not "
    "use that schema. Run: GRANT USAGE ON SCHEMA {schema} TO <monitoring role>;"
)

TOO_OLD_MESSAGE = (
    "This database is running a PostgreSQL version older than 13, which PostgreDba's query "
    "statistics features don't support — pg_stat_statements renamed its timing columns in "
    "PostgreSQL 13. Upgrade the target to PostgreSQL 13 or newer to use this feature."
)

# Kept for existing importers — NOT_INSTALLED_MESSAGE is the more precise
# name now that there are two distinct reasons, but this alias avoids
# touching every call site that only ever showed the "not installed" case.
NOT_ENABLED_MESSAGE = NOT_INSTALLED_MESSAGE

TOP_QUERIES_QUERY = """
    SELECT pss.query, pss.calls, pss.total_exec_time, pss.mean_exec_time, pss.rows
    FROM pg_stat_statements pss
    JOIN pg_database d ON d.oid = pss.dbid
    WHERE d.datname = current_database()
    ORDER BY pss.total_exec_time DESC
    LIMIT %s
"""


# Sprint 13: the deeper columns. Which ones exist depends on the
# *extension* version, not the server's: an extension that was never
# ALTER EXTENSION ... UPDATEd after a server upgrade keeps its old column
# set. So the view's real columns are read (STATEMENTS_COLUMNS_QUERY) and
# every missing one becomes NULL, rather than gating on server_version_num.
# (output name, candidate source columns in order of preference). PG17
# renamed blk_read_time to shared_blk_read_time.
STATEMENTS_COLUMNS_QUERY = """
    SELECT a.attname
    FROM pg_attribute a
    WHERE a.attrelid = to_regclass('pg_stat_statements') AND a.attnum > 0 AND NOT a.attisdropped
"""

OPTIONAL_COLUMNS: list[tuple[str, tuple[str, ...]]] = [
    ("stddev_exec_ms", ("stddev_exec_time",)),
    ("min_exec_ms", ("min_exec_time",)),
    ("max_exec_ms", ("max_exec_time",)),
    ("total_plan_ms", ("total_plan_time",)),
    ("shared_blks_hit", ("shared_blks_hit",)),
    ("shared_blks_read", ("shared_blks_read",)),
    ("local_blks_hit", ("local_blks_hit",)),
    ("local_blks_read", ("local_blks_read",)),
    ("temp_blks_read", ("temp_blks_read",)),
    ("temp_blks_written", ("temp_blks_written",)),
    ("wal_bytes", ("wal_bytes",)),
    ("blk_read_ms", ("shared_blk_read_time", "blk_read_time")),
]


def available_columns(cur) -> set[str]:
    """The pg_stat_statements view's column names. Only meaningful after
    is_enabled(cur) returned True (it puts the extension's schema on the
    search_path)."""
    cur.execute(STATEMENTS_COLUMNS_QUERY)
    return {row[0] for row in cur.fetchall()}


def optional_column_sql(columns: set[str], prefix: str = "pss.") -> dict[str, str | None]:
    """output name -> the source expression ("pss.wal_bytes"), or None when
    this extension version doesn't have it."""
    resolved: dict[str, str | None] = {}
    for name, candidates in OPTIONAL_COLUMNS:
        source = next((c for c in candidates if c in columns), None)
        resolved[name] = f"{prefix}{source}" if source else None
    return resolved


def build_top_queries_sql(columns: set[str]) -> str:
    """TOP_QUERIES_QUERY plus queryid, the deeper columns (NULL where the
    extension doesn't have them) and each statement's share of the
    database's total execution time. The window sum runs before LIMIT, so
    the share is of every statement in this database, not just the top N.
    Takes one %s: the limit."""
    optional = optional_column_sql(columns)
    extra = ",\n           ".join(
        f"{source if source else 'NULL'}::float8 AS {name}" for name, source in optional.items()
    )
    return f"""
    SELECT pss.queryid, pss.query, pss.calls, pss.total_exec_time, pss.mean_exec_time, pss.rows,
           {extra},
           100.0 * pss.total_exec_time / nullif(sum(pss.total_exec_time) OVER (), 0) AS db_time_pct
    FROM pg_stat_statements pss
    JOIN pg_database d ON d.oid = pss.dbid
    WHERE d.datname = current_database()
    ORDER BY pss.total_exec_time DESC
    LIMIT %s
"""


TOP_QUERY_COLUMN_NAMES = ["queryid", "query", "calls", "total_exec_ms", "mean_exec_ms", "rows"] + [
    name for name, _ in OPTIONAL_COLUMNS
] + ["db_time_pct"]


def build_query_detail_sql(columns: set[str]) -> str:
    """Every pg_stat_statements row of one queryid in this database, summed
    into one (one row per role and top-level flag otherwise). The sum of
    squares is rebuilt from each row's population stddev and mean so the
    combined stddev is exact: sumsq = (stddev² + mean²) × calls. Takes
    %(queryid)s."""
    optional = optional_column_sql(columns)

    def summed(name: str) -> str:
        source = optional[name]
        return f"sum({source})::float8" if source else "NULL::float8"

    stddev = optional["stddev_exec_ms"]
    sumsq = (
        f"sum((power({stddev}, 2) + power(pss.mean_exec_time, 2)) * pss.calls)::float8"
        if stddev
        else "NULL::float8"
    )
    min_exec = f"min({optional['min_exec_ms']})::float8" if optional["min_exec_ms"] else "NULL::float8"
    max_exec = f"max({optional['max_exec_ms']})::float8" if optional["max_exec_ms"] else "NULL::float8"
    return f"""
    SELECT (array_agg(pss.query ORDER BY pss.total_exec_time DESC))[1],
           sum(pss.calls)::bigint, sum(pss.total_exec_time)::float8, sum(pss.rows)::bigint,
           {sumsq}, {min_exec}, {max_exec}, {summed('total_plan_ms')},
           {summed('shared_blks_hit')}, {summed('shared_blks_read')},
           {summed('local_blks_hit')}, {summed('local_blks_read')},
           {summed('temp_blks_read')}, {summed('temp_blks_written')},
           {summed('wal_bytes')}, {summed('blk_read_ms')},
           (SELECT sum(o.total_exec_time) FROM pg_stat_statements o
              JOIN pg_database od ON od.oid = o.dbid WHERE od.datname = current_database())::float8
    FROM pg_stat_statements pss
    JOIN pg_database d ON d.oid = pss.dbid
    WHERE d.datname = current_database() AND pss.queryid = %(queryid)s
    HAVING count(*) > 0
"""


# The whole database's cumulative workload, for the DB time and query
# latency trend lines (scheduler.py::_collect_query_history and
# query_history_delta.py::workload_rates).
DATABASE_TOTALS_QUERY = """
    SELECT sum(pss.calls)::bigint, sum(pss.total_exec_time)::float8
    FROM pg_stat_statements pss
    JOIN pg_database d ON d.oid = pss.dbid
    WHERE d.datname = current_database()
"""


def combined_stddev(calls: int, total_ms: float, sumsq: float | None) -> float | None:
    """Population stddev of execution time over `calls` executions whose
    times sum to total_ms and whose squares sum to sumsq."""
    if sumsq is None or not calls:
        return None
    mean = total_ms / calls
    variance = sumsq / calls - mean * mean
    return max(variance, 0.0) ** 0.5


def _extension_location(cur) -> tuple[str, bool, bool] | None:
    """(schema, first on search_path, usable) or None when not installed."""
    cur.execute(EXTENSION_LOCATION_QUERY)
    return cur.fetchone()


def _extension_installed(cur) -> bool:
    return _extension_location(cur) is not None


def is_enabled(cur) -> bool:
    """True only when pg_stat_statements is installed AND the server is new
    enough (PostgreSQL 13+) for TOP_QUERIES_QUERY's column names to exist —
    without the version check, a pre-13 server with the extension installed
    still reads as "enabled" here, and the very next query fails with a raw
    "column pss.total_exec_time does not exist" instead of degrading
    gracefully. Callers that need to explain *why* this returned False
    should call installed_but_too_old(cur) or unavailable_message(cur) —
    the two reasons need completely different fixes (create the extension
    vs. upgrade Postgres).

    Unless the extension's schema is already the first on the session's
    search_path, it is put in front (for this session only), so the
    unqualified pg_stat_statements in every caller's SQL resolves — and
    resolves to the extension, never to a same-named object someone created
    in a schema earlier on the path (audit M3). Every caller runs this check
    before its first pg_stat_statements query on the same connection. A
    schema the role may not use reads as "not enabled" (unavailable_message
    says how to grant it)."""
    location = _extension_location(cur)
    if location is None:
        return False
    schema, first_on_search_path, usable = location
    if not usable:
        return False
    if not first_on_search_path:
        cur.execute(PREPEND_SEARCH_PATH_QUERY, {"schema": schema})
    cur.execute("SHOW server_version_num")
    return int(cur.fetchone()[0]) >= MIN_SERVER_VERSION_NUM


def reset_statistics(cur) -> None:
    """pg_stat_statements_reset(), called by its schema-qualified name: a
    function call also matches same-named overloads in other schemas, so
    the search_path alone doesn't settle which one runs (audit M3). Only
    after is_enabled(cur) returned True."""
    location = _extension_location(cur)
    if location is None:
        raise RuntimeError("pg_stat_statements isn't installed")
    cur.execute(f"SELECT {quote_ident(location[0])}.pg_stat_statements_reset()")


def installed_but_too_old(cur) -> bool:
    """Only meaningful right after is_enabled(cur) has returned False —
    distinguishes "extension not installed at all" from "installed, but the
    server is older than PostgreSQL 13"."""
    location = _extension_location(cur)
    return location is not None and location[2]


def installed_without_access(cur) -> str | None:
    """The extension's schema when it's installed but the role may not use
    that schema; None otherwise."""
    location = _extension_location(cur)
    return location[0] if location is not None and not location[2] else None


def unavailable_message(cur) -> str:
    """Convenience for callers that just want one user-facing string,
    already picking the right one for whichever reason applies. Only
    meaningful right after is_enabled(cur) has returned False."""
    location = _extension_location(cur)
    if location is None:
        return NOT_INSTALLED_MESSAGE
    schema, _on_search_path, usable = location
    if not usable:
        return NO_SCHEMA_ACCESS_MESSAGE.format(schema=schema)
    return TOO_OLD_MESSAGE
