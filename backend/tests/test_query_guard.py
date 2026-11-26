import pytest

from app.query_guard import ensure_read_only, run_explain_analyze


@pytest.mark.parametrize(
    "query",
    [
        "SELECT 1",
        "select * from t where id = 1;",
        "-- comment\nSELECT 1",
        "WITH x AS (SELECT 1) SELECT * FROM x",
        "SELECT ';' AS semicolon_in_a_literal",
        "SELECT 'pg_terminate_backend(1)' AS just_text",
        "SELECT '$1' AS not_a_placeholder",
        'SELECT 1 AS "odd;name"',
    ],
)
def test_accepts_single_read_only_statements(query):
    assert ensure_read_only(query)


@pytest.mark.parametrize(
    "query",
    [
        "DELETE FROM t",
        "UPDATE t SET a = 1",
        "SELECT 1; DROP TABLE t",
        "SELECT 1; DELETE FROM t;",
        "SELECT 1 /* ; */ ; DROP TABLE t",
        "SELECT pg_terminate_backend(123)",
        "SELECT PG_CANCEL_BACKEND (123)",
        "SELECT * FROM dblink('host=x', 'DELETE FROM t') AS r(a int)",
        "SELECT set_config('default_transaction_read_only', 'off', false)",
        "SELECT lo_export(1, '/tmp/x')",
        "SELECT * FROM t WHERE id = $1",
        "",
    ],
)
def test_rejects_writes_multiple_statements_side_effects_and_placeholders(query):
    with pytest.raises(ValueError):
        ensure_read_only(query)


def test_strips_trailing_semicolon():
    assert ensure_read_only("SELECT 1 ;  ") == "SELECT 1"


# --- Security audit 2026-11-25, H2: the guard works on the parse tree --------
# Each group below is one class of input the guard covers. The last group
# pins down what it deliberately does NOT cover, so a change in coverage
# shows up here.


@pytest.mark.parametrize(
    "query",
    [
        # Ordinary queries as Query Intelligence hands them over (placeholders filled).
        "SELECT o.id, c.name FROM orders o JOIN customers c ON c.id = o.customer_id WHERE o.total > 100",
        "SELECT count(*) FROM t GROUP BY a HAVING count(*) > 1 ORDER BY 1 LIMIT 10",
        "SELECT * FROM t WHERE id IN (SELECT id FROM u) UNION ALL SELECT * FROM v",
        "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r WHERE n < 5) SELECT * FROM r",
        "SELECT lower(name), now(), extract(epoch FROM created_at), coalesce(a, b) FROM t",
        "SELECT row_number() OVER (PARTITION BY a ORDER BY b) FROM t",
        'SELECT "Name" FROM "Mixed Case"."Table"',
        # A blocked name that is only a column, table, alias or text isn't a call.
        "SELECT pg_terminate_backend FROM t",
        'SELECT 1 AS "pg_terminate_backend"',
        "SELECT * FROM dblink_log",
        "SELECT 'query_to_xml(''select 1'', true, true, '''')' AS just_text",
        # Similar-looking but harmless names: the match is on the whole name.
        "SELECT pg_stat_get_live_tuples('t'::regclass)",
        "SELECT pg_size_pretty(pg_relation_size('t'))",
        "SELECT pg_backend_pid(), pg_lsn('0/0')",
        # The plain-SELECT forms PostgreSQL parses as a SelectStmt too.
        "VALUES (1), (2)",
        "TABLE t",
        "(SELECT 1)",
    ],
)
def test_accepts_read_only_queries(query):
    assert ensure_read_only(query)


@pytest.mark.parametrize(
    "query",
    [
        # Quoting the name doesn't hide the call (the audit's bypass).
        'SELECT "pg_terminate_backend"(pid) FROM pg_stat_activity',
        'SELECT "pg_cancel_backend"(1)',
        # Schema-qualified, quoted or not.
        "SELECT pg_catalog.pg_terminate_backend(1)",
        'SELECT pg_catalog."pg_terminate_backend"(1)',
        "SELECT public.\"dblink_exec\"('host=x', 'DELETE FROM t')",
        # Unicode-escaped identifier: the parser decodes it to the same name.
        'SELECT U&"pg_terminate_backen\\0064"(1)',
        # Called from FROM, WHERE, a CTE, a subquery or a lateral join.
        "SELECT * FROM pg_terminate_backend(1)",
        "SELECT 1 FROM t WHERE pg_cancel_backend(t.pid)",
        "WITH k AS (SELECT pg_terminate_backend(pid) FROM pg_stat_activity) SELECT * FROM k",
        "SELECT (SELECT pg_reload_conf())",
        "SELECT * FROM t, LATERAL (SELECT pg_sleep(10)) s",
        "SELECT CASE WHEN true THEN set_config('a.b', 'c', false) END",
    ],
)
def test_rejects_side_effect_calls_however_written(query):
    with pytest.raises(ValueError, match="acts outside the query"):
        ensure_read_only(query)


@pytest.mark.parametrize(
    "query",
    [
        # SQL hidden in a string literal is never inspected, so the functions
        # that would execute it are refused themselves.
        "SELECT query_to_xml('select pg_terminate_backend(123)', true, true, '')",
        "SELECT query_to_xmlschema('select 1', true, true, '')",
        "SELECT query_to_xml_and_xmlschema('select 1', true, true, '')",
        "SELECT cursor_to_xml('c', 1, true, true, '')",
        "SELECT * FROM ts_stat('select pg_terminate_backend(1)')",
        "SELECT ts_rewrite('a'::tsquery, 'select 1')",
        "SELECT * FROM dblink('host=x', 'DELETE FROM t') AS r(a int)",
        "SELECT dblink_exec('host=x', 'DROP TABLE t')",
        "SELECT dblink_connect('c', 'host=x')",
    ],
)
def test_rejects_functions_that_run_sql_text(query):
    with pytest.raises(ValueError, match="acts outside the query"):
        ensure_read_only(query)


@pytest.mark.parametrize(
    "query",
    [
        "SELECT pg_read_file('/etc/passwd')",
        "SELECT pg_read_binary_file('postgresql.conf')",
        "SELECT pg_stat_file('postgresql.conf')",
        "SELECT * FROM pg_ls_dir('.')",
        "SELECT * FROM pg_ls_logdir()",
        "SELECT pg_file_write('x', 'y', false)",
        "SELECT lo_import('/etc/passwd')",
        "SELECT lo_export(1, '/tmp/x')",
        "SELECT lo_get(1)",
        "SELECT pg_switch_wal()",
        "SELECT pg_create_restore_point('x')",
        "SELECT pg_drop_replication_slot('s')",
        "SELECT pg_copy_logical_replication_slot('a', 'b')",
        "SELECT pg_replication_origin_drop('o')",
        "SELECT pg_wal_replay_pause()",
        "SELECT pg_logical_emit_message(false, 'p', 'm')",
        "SELECT pg_log_backend_memory_contexts(1)",
        "SELECT pg_stat_reset()",
        "SELECT pg_stat_statements_reset()",
        "SELECT pg_advisory_lock(1)",
        "SELECT pg_try_advisory_xact_lock_shared(1)",
        "SELECT pg_sleep_for('1 hour')",
        "SELECT PG_SLEEP(1)",
    ],
)
def test_rejects_file_wal_replication_and_session_functions(query):
    with pytest.raises(ValueError, match="acts outside the query"):
        ensure_read_only(query)


@pytest.mark.parametrize(
    "query",
    [
        # Data-modifying CTEs start with WITH but write.
        "WITH d AS (DELETE FROM t RETURNING *) SELECT * FROM d",
        "WITH i AS (INSERT INTO t VALUES (1) RETURNING *) SELECT * FROM i",
        "WITH u AS (UPDATE t SET a = 1 RETURNING *) SELECT * FROM u",
        "WITH x AS (SELECT 1), d AS (DELETE FROM t RETURNING 1) SELECT * FROM x",
        # Other statement kinds.
        "INSERT INTO t SELECT 1",
        "MERGE INTO t USING u ON t.id = u.id WHEN MATCHED THEN DELETE",
        "EXPLAIN SELECT 1",
        "COPY t TO '/tmp/x'",
        "CALL p()",
        "DO $$ BEGIN PERFORM pg_terminate_backend(1); END $$",
        "SET default_transaction_read_only = off",
        "LOCK TABLE t",
    ],
)
def test_rejects_anything_but_a_plain_select(query):
    with pytest.raises(ValueError, match="Only read-only SELECT"):
        ensure_read_only(query)


def test_rejects_select_into():
    with pytest.raises(ValueError, match="INTO creates a table"):
        ensure_read_only("SELECT * INTO new_table FROM t")


@pytest.mark.parametrize(
    "query",
    ["SELECT * FROM t FOR UPDATE", "SELECT * FROM t FOR SHARE NOWAIT", "SELECT * FROM (SELECT * FROM t FOR UPDATE) s"],
)
def test_rejects_row_locking(query):
    with pytest.raises(ValueError, match="FOR UPDATE / FOR SHARE"):
        ensure_read_only(query)


@pytest.mark.parametrize(
    "query",
    [
        "SELECT 1; SELECT 2",
        "SELECT 1 /* ; */ ; DROP TABLE t",
        "SELECT 1; -- trailing\nDELETE FROM t",
    ],
)
def test_rejects_more_than_one_statement(query):
    with pytest.raises(ValueError, match="single statement"):
        ensure_read_only(query)


def test_reports_the_unfilled_placeholder_number():
    with pytest.raises(ValueError, match=r"\(\$2\)"):
        ensure_read_only("SELECT * FROM t WHERE a = 'x' AND b = $2")


def test_rejects_what_postgresql_cannot_parse():
    with pytest.raises(ValueError, match="parser doesn't accept"):
        ensure_read_only("SELEC 1")


@pytest.mark.parametrize(
    "query",
    [
        # A user-defined function or operator whose body calls a blocked
        # function: the call isn't in the query text, so a parser can't see
        # it. The READ ONLY transaction stops writes, but not signals or
        # file reads — closing this needs EXPLAIN to run as a role without
        # those privileges (audit H2, layer 2).
        "SELECT my_schema.kill_everyone()",
        "SELECT 1 ### 2",
    ],
)
def test_known_gap_calls_hidden_inside_user_defined_code(query):
    assert ensure_read_only(query)


class _FakeCursor:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql):
        self.conn.executed.append((sql, self.conn.read_only))

    def fetchall(self):
        return [("Seq Scan on t",), ("Execution Time: 1.0 ms",)]


class _FakeConn:
    def __init__(self):
        self.read_only = None
        self.executed = []
        self.rolled_back = False

    def cursor(self):
        return _FakeCursor(self)

    def rollback(self):
        self.rolled_back = True


def test_explain_runs_in_a_read_only_transaction_that_is_always_rolled_back():
    # A data-modifying CTE passes the text check (it starts with WITH) —
    # the READ ONLY transaction is what makes PostgreSQL refuse it.
    conn = _FakeConn()
    plan = run_explain_analyze(conn, "WITH d AS (DELETE FROM t RETURNING *) SELECT * FROM d")
    assert plan == "Seq Scan on t\nExecution Time: 1.0 ms"
    assert conn.executed[0][1] is True
    assert conn.executed[0][0].startswith("EXPLAIN (ANALYZE, BUFFERS, FORMAT TEXT) WITH d AS")
    assert conn.rolled_back
    assert conn.read_only is None
