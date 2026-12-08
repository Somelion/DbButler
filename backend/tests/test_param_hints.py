"""Parameter hints for normalized queries (app/param_hints.py): which column
each $N belongs to, its type, and example values from pg_stats as SQL
literals. The target is a fake cursor answering the catalog lookups."""

import psycopg
import pytest

from app import param_hints
from app.param_hints import (
    build_hints,
    find_param_uses,
    parse_single_statement,
    to_literal,
    type_default,
)

ORDERS_OID, CUSTOMERS_OID = 1001, 1002
TABLES = {'"orders"': (ORDERS_OID, "public", "orders"), '"customers"': (CUSTOMERS_OID, "public", "customers")}
COLUMNS = {
    (ORDERS_OID, "status"): "text",
    (ORDERS_OID, "customer_id"): "bigint",
    (ORDERS_OID, "created_at"): "timestamp with time zone",
    (CUSTOMERS_OID, "id"): "bigint",
    (CUSTOMERS_OID, "email"): "character varying(255)",
}
STATS = {
    "status": (["paid", "pending", "it's"], None),
    "customer_id": (None, ["1", "500", "1000"]),
    "created_at": (None, None),
    "id": (["7"], ["1", "50", "99"]),
}


class FakeConnection:
    def __init__(self):
        self.rollbacks = 0

    def rollback(self):
        self.rollbacks += 1


class FakeCursor:
    def __init__(self, types=("text", "bigint"), prepare_fails=False):
        self.types = list(types)
        self.prepare_fails = prepare_fails
        self.connection = FakeConnection()
        self.executed = []
        self._one = None
        self._all = []

    def execute(self, sql, params=None):
        self.executed.append(sql.strip().split()[0])
        self._one, self._all = None, []
        if sql.startswith("PREPARE"):
            if self.prepare_fails:
                raise psycopg.errors.IndeterminateDatatype("could not determine data type of parameter $1")
        elif "pg_prepared_statements" in sql:
            self._one = (self.types,)
        elif "to_regclass" in sql:
            self._one = TABLES.get(params[0])
        elif "pg_attribute" in sql:
            oids, name = params
            self._all = [(oid, name, COLUMNS[(oid, name)]) for oid in oids if (oid, name) in COLUMNS]
        elif "pg_stats" in sql:
            self._one = STATS.get(params[2])

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._all


def uses_of(query):
    _cleaned, statement = parse_single_statement(query)
    return find_param_uses(statement)


def test_placeholders_map_to_their_columns():
    uses = uses_of(
        "SELECT * FROM orders o JOIN customers c ON c.id = o.customer_id "
        "WHERE o.status = $1 AND $2 < o.created_at AND c.id IN ($3, $4) AND c.email LIKE $5 "
        "AND o.customer_id = ANY($6) AND o.created_at BETWEEN $7 AND $8 LIMIT $9 OFFSET $10"
    )
    assert uses[1].column == ("o", "status") and uses[1].context == "compare"
    assert uses[2].column == ("o", "created_at")
    assert uses[3].context == uses[4].context == "in"
    assert uses[5].context == "like"
    assert uses[6].context == "any"
    assert uses[7].context == uses[8].context == "between"
    assert uses[9].context == "limit" and uses[10].context == "offset"


def test_insert_and_update_targets():
    uses = uses_of("INSERT INTO orders (status, customer_id) VALUES ($1, $2)")
    assert uses[1].column == ("status",) and uses[1].relation == (None, "orders")
    uses = uses_of("UPDATE orders SET status = $1 WHERE customer_id = $2::bigint")
    assert uses[1].context == "set" and uses[2].column == ("customer_id",)


@pytest.mark.parametrize(
    "query",
    ["", "SELECT 1; DROP TABLE orders", "DROP TABLE orders", "CREATE INDEX i ON t (a)", "SELEC 1"],
)
def test_only_one_plain_statement_is_accepted(query):
    with pytest.raises(ValueError):
        parse_single_statement(query)


@pytest.mark.parametrize(
    ("value", "type_name", "literal"),
    [
        ("42", "bigint", "42"),
        ("abc", "integer", None),
        ("1.5", "numeric(10,2)", "1.5"),
        ("t", "boolean", "true"),
        ("it's", "text", "'it''s'"),
        ("a@b.c", "character varying(255)", "'a@b.c'"),
        ("2026-01-01 00:00:00+00", "timestamp with time zone", "'2026-01-01 00:00:00+00'::timestamp with time zone"),
    ],
)
def test_literals(value, type_name, literal):
    assert to_literal(value, type_name) == literal


def test_type_defaults():
    assert type_default("integer") == "1"
    assert type_default("timestamp with time zone") == "now()"
    assert type_default("bigint[]") == "ARRAY[1]::bigint[]"
    assert type_default("tsvector") is None


def test_build_hints_uses_statistics_then_type_defaults():
    cur = FakeCursor(types=("text", "bigint", "timestamp with time zone", "bigint"))
    hints, note = build_hints(
        cur,
        "SELECT * FROM orders WHERE status = $1 AND customer_id = $2 AND created_at > $3 LIMIT $4",
    )
    assert note is None
    by_number = {hint.number: hint for hint in hints}
    assert by_number[1].column == "public.orders.status"
    assert by_number[1].samples == ["'paid'", "'pending'", "'it''s'"] and by_number[1].source == "statistics"
    # No common values: the histogram's spread.
    assert by_number[2].samples == ["1", "500", "1000"] and by_number[2].suggested == "1"
    # No statistics at all: a neutral value for the type.
    assert by_number[3].suggested == "now()" and by_number[3].source == "type"
    assert by_number[4].suggested == "10" and by_number[4].source == "limit"
    assert "DEALLOCATE" in cur.executed


def test_any_gets_an_array_literal():
    cur = FakeCursor(types=("bigint[]",))
    (hint,) = build_hints(cur, "SELECT * FROM customers WHERE id = ANY($1)")[0]
    assert hint.samples == ["ARRAY[7, 1, 50]::bigint[]"]


def test_types_fall_back_to_the_column_when_prepare_fails():
    cur = FakeCursor(prepare_fails=True)
    hints, note = build_hints(cur, "SELECT * FROM orders WHERE customer_id = $1")
    assert note and cur.connection.rollbacks == 1
    assert hints[0].type == "bigint" and hints[0].samples


def test_ambiguous_unqualified_column_is_left_alone():
    # An unqualified column both joined tables have can't be pinned to one.
    param_hints_columns = dict(COLUMNS)
    param_hints_columns[(ORDERS_OID, "id")] = "bigint"
    cur = FakeCursor(types=("bigint",))
    original = COLUMNS.copy()
    COLUMNS.update(param_hints_columns)
    try:
        hints, _ = build_hints(cur, "SELECT * FROM orders JOIN customers ON true WHERE id = $1")
    finally:
        COLUMNS.clear()
        COLUMNS.update(original)
    assert hints[0].column is None and hints[0].suggested == "1"


def test_a_query_without_placeholders_has_no_hints():
    assert build_hints(FakeCursor(), "SELECT 1") == ([], None)
    assert param_hints.PREPARED_NAME == "dbbutler_param_hints"
