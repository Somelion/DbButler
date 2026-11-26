"""Shared read-only guard for any code path that runs EXPLAIN ANALYZE (which
actually executes the query) against a target — routers/explain.py and the AI
Query Analysis background task (routers/query_analysis.py).

Two layers, since neither alone is enough:

1. ensure_read_only() below parses the query with PostgreSQL's own parser
   (pglast, libpg_query) and rejects anything that isn't a single plain
   SELECT, or that anywhere in its tree contains a data-modifying statement
   (`WITH d AS (DELETE ... RETURNING *) SELECT ...`), SELECT ... INTO,
   FOR UPDATE/SHARE, an unfilled $N placeholder, or a call to a function
   that acts outside the query (signals other sessions, touches files, runs
   SQL text over this or another connection, changes settings).

   It works on the parse tree, not the text (security audit 2026-11-25, H2):
   a quoted or schema-qualified name — `"pg_terminate_backend"(pid)`,
   `pg_catalog."dblink_exec"(...)` — is the same function call to the
   parser, and SQL hidden in a string literal is caught by blocking the
   functions that would execute it (query_to_xml, ts_stat, dblink, ...).
2. run_explain_analyze() runs the EXPLAIN inside a READ ONLY transaction that
   is always rolled back, so PostgreSQL itself refuses any write layer 1
   missed (nextval(), a volatile function that writes) — "cannot execute
   DELETE in a read-only transaction."

What neither layer can see: a user-defined function or operator whose body
calls a blocked function, or a SECURITY DEFINER function. Only running the
EXPLAIN as a role without those privileges closes that (the audit's layer 2);
until then, connect DbButler as a least-privilege monitoring role (see
docs/HARDENING.md), never a superuser."""

import re

from pglast import ast, parse_sql
from pglast.parser import ParseError

# Functions that act outside the current transaction (signal or kill other
# sessions, touch files, run SQL text over this or another connection,
# change server or session state) — a READ ONLY transaction doesn't stop
# any of these. Matched against the function's own name (the last part of a
# qualified name), case-insensitively, as a whole name.
SIDE_EFFECT_FUNCTIONS = re.compile(
    r"pg_terminate_backend|pg_cancel_backend|pg_reload_conf|pg_rotate_logfile|pg_promote|"
    r"pg_log_backend_memory_contexts|pg_wal_replay_\w+|pg_logical_emit_message|"
    r"pg_switch_wal|pg_create_restore_point|pg_backup_start|pg_backup_stop|pg_start_backup|pg_stop_backup|"
    r"pg_create_physical_replication_slot|pg_create_logical_replication_slot|pg_drop_replication_slot|"
    r"pg_copy_\w+_replication_slot|pg_replication_slot_advance|pg_replication_origin_\w+|"
    r"pg_stat_reset\w*|pg_stat_statements_reset|"
    r"pg_advisory_\w*lock\w*|pg_try_advisory_\w*lock\w*|"
    r"pg_read_file|pg_read_binary_file|pg_stat_file|pg_ls_\w+|pg_file_\w+|"
    r"lo_\w+|"
    # Run SQL given as text: what's inside the string literal is never
    # checked, so the function itself isn't allowed.
    r"dblink\w*|query_to_xml\w*|cursor_to_xml\w*|ts_stat|ts_rewrite|"
    r"set_config|pg_sleep\w*",
    re.IGNORECASE,
)

# Anywhere in the tree, these make the statement more than a read.
_WRITING_NODES = (ast.InsertStmt, ast.UpdateStmt, ast.DeleteStmt, ast.MergeStmt)

READ_ONLY_QUERY_REFUSAL = (
    "Only read-only SELECT (or WITH ... SELECT) queries can be run here. EXPLAIN "
    "ANALYZE actually executes the query, so anything that writes data is refused "
    "rather than run against your database."
)


def _walk(node):
    """Every ast.Node in the tree under `node` (itself included)."""
    pending = [node]
    while pending:
        current = pending.pop()
        if isinstance(current, tuple):
            pending.extend(current)
        elif isinstance(current, ast.Node):
            yield current
            pending.extend(getattr(current, member) for member in current)


def _function_name(call: ast.FuncCall) -> str:
    """The called function's own name, without its schema."""
    last = call.funcname[-1] if call.funcname else None
    return last.sval if isinstance(last, ast.String) else ""


def ensure_read_only(query: str) -> str:
    """Strips a trailing semicolon and raises ValueError if the query isn't
    a single read-only SELECT/WITH statement, calls a side-effecting
    function, or still has an unfilled $N placeholder. Returns the cleaned
    query string on success."""
    cleaned = query.strip().rstrip(";").rstrip()
    if not cleaned:
        raise ValueError("Query is empty.")

    try:
        statements = parse_sql(cleaned)
    except ParseError as exc:
        raise ValueError(f"PostgreSQL's parser doesn't accept this query: {exc}") from exc
    if len(statements) != 1:
        raise ValueError("Only a single statement can be run here — remove everything after the first semicolon.")
    statement = statements[0].stmt
    if not isinstance(statement, ast.SelectStmt):
        raise ValueError(READ_ONLY_QUERY_REFUSAL)

    placeholder = None
    for node in _walk(statement):
        if isinstance(node, _WRITING_NODES):
            raise ValueError(READ_ONLY_QUERY_REFUSAL)
        if isinstance(node, ast.IntoClause):
            raise ValueError("SELECT ... INTO creates a table, so it isn't run here.")
        if isinstance(node, ast.LockingClause):
            raise ValueError("FOR UPDATE / FOR SHARE locks rows, so it isn't run here.")
        if isinstance(node, ast.FuncCall):
            name = _function_name(node)
            if SIDE_EFFECT_FUNCTIONS.fullmatch(name):
                raise ValueError(
                    f"This query calls {name}(), which acts outside the query itself "
                    "(other sessions, files, or server state), so it isn't run here."
                )
        if isinstance(node, ast.ParamRef) and placeholder is None:
            placeholder = node.number

    # pg_stat_statements normalizes literal values into $1/$2/... — that's
    # the query text every caller here starts from (Query Intelligence is
    # the only source of an analyzable query). Left unfilled, Postgres
    # treats "$1" as an extended-query-protocol bind parameter and fails
    # with a cryptic "there is no parameter $1"; the UI fills these in
    # before submitting (ExplainView.jsx/QueryAnalysisModal.jsx +
    # queryParams.js), but this catches it clearly if one ever slips through.
    if placeholder is not None:
        raise ValueError(
            f"This query still has an unfilled parameter placeholder (${placeholder}). "
            "Fill in a value for every placeholder before running it."
        )
    return cleaned


def run_explain_analyze(conn, query: str) -> str:
    """Runs EXPLAIN (ANALYZE, BUFFERS) for an already ensure_read_only()-
    checked query on a non-autocommit target connection and returns the
    plan text. The transaction is READ ONLY and is always rolled back —
    including on success, since psycopg's `with connect()` would otherwise
    commit on a clean exit."""
    conn.read_only = True
    try:
        with conn.cursor() as cur:
            cur.execute(f"EXPLAIN (ANALYZE, BUFFERS, FORMAT TEXT) {query}")
            return "\n".join(row[0] for row in cur.fetchall())
    finally:
        conn.rollback()
        conn.read_only = None
