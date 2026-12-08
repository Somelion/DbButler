"""Hints for the $1/$2/… placeholders of a normalized query
(pg_stat_statements stores queries without their values).

For each placeholder:
- its type, as PostgreSQL resolves it: the query is PREPAREd (parsed and
  typed, never executed) and the types read from pg_prepared_statements;
- the column it is compared with or written to, found on the parse tree
  (PostgreSQL's own parser, pglast): `col = $1`, `$1 < t.col`,
  `col IN ($1, $2)`, `col = ANY($1)`, `col BETWEEN $1 AND $2`,
  `col LIKE $1`, INSERT … VALUES, UPDATE … SET col = $1, LIMIT/OFFSET;
- example values for that column from PostgreSQL's own statistics
  (pg_stats: the most common values, else the histogram bounds), written
  as SQL literals ready for the EXPLAIN form; or, without statistics, a
  neutral example for the type.

The examples are real values from the database, so they are only read
when someone asks, are never stored, logged or audited, and the UI says
where they come from. pg_stats only shows columns the connecting role may
read.
"""

from dataclasses import dataclass, field

import psycopg
from pglast import ast, parse_sql
from pglast.enums.parsenodes import A_Expr_Kind
from pglast.parser import ParseError

PREPARED_NAME = "dbbutler_param_hints"
MAX_SAMPLES = 5
# A value longer than this is a document or blob, not an example to type in.
MAX_SAMPLE_LENGTH = 200

_ALLOWED_STATEMENTS = (ast.SelectStmt, ast.InsertStmt, ast.UpdateStmt, ast.DeleteStmt)

_INTEGER_TYPES = {"smallint", "integer", "bigint", "oid"}
_DECIMAL_TYPES = {"numeric", "real", "double precision", "decimal"}
_TEXT_TYPES = {"text", "character varying", "character", "name", "citext", "bpchar", "varchar"}

# A neutral value per type, for a placeholder without statistics to draw
# from. SQL expressions, ready to paste.
_TYPE_DEFAULTS = {
    "smallint": "1",
    "integer": "1",
    "bigint": "1",
    "oid": "1",
    "numeric": "1.0",
    "real": "1.0",
    "double precision": "1.0",
    "boolean": "true",
    "text": "'example'",
    "character varying": "'example'",
    "character": "'x'",
    "citext": "'example'",
    "date": "current_date",
    "timestamp without time zone": "localtimestamp",
    "timestamp with time zone": "now()",
    "time without time zone": "localtime",
    "time with time zone": "current_time",
    "interval": "interval '1 day'",
    "uuid": "'00000000-0000-0000-0000-000000000000'::uuid",
    "json": "'{}'::json",
    "jsonb": "'{}'::jsonb",
    "bytea": "'\\x00'::bytea",
    "inet": "'127.0.0.1'::inet",
}


@dataclass
class ParamUse:
    """Where a placeholder appears: context is compare | in | any | like |
    between | insert | set | limit | offset."""

    context: str
    column: tuple[str, ...] | None = None  # a ColumnRef's name parts
    relation: tuple[str | None, str] | None = None  # set for insert/set: (schema, table)


@dataclass
class ResolvedColumn:
    schema: str
    table: str
    column: str
    type: str


@dataclass
class ParamHint:
    number: int
    type: str | None = None
    column: str | None = None
    context: str | None = None
    samples: list[str] = field(default_factory=list)
    suggested: str | None = None
    source: str | None = None  # "statistics" | "type" | "limit"


# --- Parsing ---------------------------------------------------------------------


def parse_single_statement(query: str):
    """The one statement in `query` (a trailing semicolon is fine), or
    ValueError. Only SELECT/INSERT/UPDATE/DELETE: nothing else is PREPAREd."""
    cleaned = query.strip().rstrip(";").rstrip()
    if not cleaned:
        raise ValueError("Query is empty.")
    try:
        statements = parse_sql(cleaned)
    except ParseError as exc:
        raise ValueError(f"PostgreSQL's parser doesn't accept this query: {exc}") from exc
    if len(statements) != 1:
        raise ValueError("Only a single statement can be looked at — remove everything after the first semicolon.")
    statement = statements[0].stmt
    if not isinstance(statement, _ALLOWED_STATEMENTS):
        raise ValueError("Only SELECT, INSERT, UPDATE and DELETE statements have parameter hints.")
    return cleaned, statement


def _walk(node):
    pending = [node]
    while pending:
        current = pending.pop()
        if isinstance(current, tuple):
            pending.extend(current)
        elif isinstance(current, ast.Node):
            yield current
            pending.extend(getattr(current, member) for member in current)


def _unwrap(node):
    """A placeholder or column behind a cast ($1::int)."""
    while isinstance(node, ast.TypeCast):
        node = node.arg
    return node


def _param_number(node) -> int | None:
    node = _unwrap(node)
    return node.number if isinstance(node, ast.ParamRef) else None


def _column_parts(node) -> tuple[str, ...] | None:
    node = _unwrap(node)
    if not isinstance(node, ast.ColumnRef):
        return None
    parts = tuple(part.sval for part in node.fields if isinstance(part, ast.String))
    return parts if parts and len(parts) == len(node.fields) else None


def _kind_name(expr: ast.A_Expr) -> str:
    kind = expr.kind
    return kind.name if isinstance(kind, A_Expr_Kind) else str(kind)


def placeholder_numbers(statement) -> list[int]:
    return sorted({node.number for node in _walk(statement) if isinstance(node, ast.ParamRef)})


def relations(statement) -> dict[str, tuple[str | None, str]]:
    """Every table the statement names, by the name a column would use for
    it (its alias, else its own name) -> (schema or None, table)."""
    found = {}
    for node in _walk(statement):
        if isinstance(node, ast.RangeVar) and node.relname:
            key = node.alias.aliasname if node.alias else node.relname
            found.setdefault(key, (node.schemaname, node.relname))
    return found


def _relation_of(range_var) -> tuple[str | None, str] | None:
    return (range_var.schemaname, range_var.relname) if isinstance(range_var, ast.RangeVar) else None


def find_param_uses(statement) -> dict[int, ParamUse]:
    """The first place each placeholder is used in a way that names a
    column (or LIMIT/OFFSET)."""
    uses: dict[int, ParamUse] = {}

    def add(number, use):
        if number is not None and number not in uses:
            uses[number] = use

    for node in _walk(statement):
        if isinstance(node, ast.A_Expr):
            kind = _kind_name(node)
            left_col = _column_parts(node.lexpr)
            right_col = None if isinstance(node.rexpr, tuple) else _column_parts(node.rexpr)
            if kind == "AEXPR_IN" and left_col and isinstance(node.rexpr, tuple):
                for item in node.rexpr:
                    add(_param_number(item), ParamUse("in", left_col))
            elif kind in ("AEXPR_BETWEEN", "AEXPR_NOT_BETWEEN", "AEXPR_BETWEEN_SYM", "AEXPR_NOT_BETWEEN_SYM"):
                if left_col and isinstance(node.rexpr, tuple):
                    for item in node.rexpr:
                        add(_param_number(item), ParamUse("between", left_col))
            elif kind in ("AEXPR_OP_ANY", "AEXPR_OP_ALL") and left_col:
                add(_param_number(node.rexpr), ParamUse("any", left_col))
            elif kind in ("AEXPR_LIKE", "AEXPR_ILIKE", "AEXPR_SIMILAR") and left_col:
                add(_param_number(node.rexpr), ParamUse("like", left_col))
            elif kind in ("AEXPR_OP", "AEXPR_DISTINCT", "AEXPR_NOT_DISTINCT"):
                if left_col:
                    add(_param_number(node.rexpr), ParamUse("compare", left_col))
                if right_col:
                    add(_param_number(node.lexpr), ParamUse("compare", right_col))
        elif isinstance(node, ast.SelectStmt):
            add(_param_number(node.limitCount), ParamUse("limit"))
            add(_param_number(node.limitOffset), ParamUse("offset"))
        elif isinstance(node, ast.InsertStmt):
            relation = _relation_of(node.relation)
            columns = [target.name for target in (node.cols or ())]
            values = node.selectStmt.valuesLists if isinstance(node.selectStmt, ast.SelectStmt) else None
            for row in values or ():
                for position, item in enumerate(row):
                    if position < len(columns):
                        add(_param_number(item), ParamUse("insert", (columns[position],), relation))
            conflict = node.onConflictClause
            for target in (conflict.targetList if conflict is not None and conflict.targetList else ()):
                add(_param_number(target.val), ParamUse("set", (target.name,), relation))
        elif isinstance(node, ast.UpdateStmt):
            relation = _relation_of(node.relation)
            for target in node.targetList or ():
                add(_param_number(target.val), ParamUse("set", (target.name,), relation))
    return uses


# --- Literals --------------------------------------------------------------------


def _base_type(type_name: str) -> str:
    return type_name.split("(")[0].strip()


def quote_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def to_literal(value: str, type_name: str) -> str | None:
    """A value from pg_stats (its text form) as a SQL literal of the type;
    None when it doesn't fit (a "number" that isn't one)."""
    base = _base_type(type_name)
    if base in _INTEGER_TYPES:
        return value if value.lstrip("-").isdigit() else None
    if base in _DECIMAL_TYPES:
        try:
            float(value)
        except ValueError:
            return None
        return value
    if base == "boolean":
        return {"t": "true", "f": "false", "true": "true", "false": "false"}.get(value.lower())
    if base in _TEXT_TYPES:
        return quote_literal(value)
    return f"{quote_literal(value)}::{base}"


def array_literal(elements: list[str], element_type: str) -> str:
    return f"ARRAY[{', '.join(elements)}]::{_base_type(element_type)}[]"


def type_default(type_name: str | None) -> str | None:
    if not type_name:
        return None
    if type_name.endswith("[]"):
        element = type_default(type_name[:-2])
        return array_literal([element], type_name[:-2]) if element else None
    return _TYPE_DEFAULTS.get(_base_type(type_name))


# --- Reading the target ----------------------------------------------------------

RESOLVE_RELATION_SQL = """
    SELECT c.oid, n.nspname, c.relname
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.oid = to_regclass(%s)
"""

COLUMN_SQL = """
    SELECT a.attrelid, a.attname, format_type(a.atttypid, a.atttypmod)
    FROM pg_attribute a
    WHERE a.attrelid = ANY(%s) AND a.attname = %s AND a.attnum > 0 AND NOT a.attisdropped
"""

# The text form of an anyarray read as text[] works for every scalar type.
STATS_SQL = """
    SELECT (most_common_vals::text)::text[], (histogram_bounds::text)::text[]
    FROM pg_stats
    WHERE schemaname = %s AND tablename = %s AND attname = %s
    ORDER BY inherited DESC
    LIMIT 1
"""


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def prepared_types(cur, query: str) -> list[str] | None:
    """The placeholder types PostgreSQL resolves for `query`, by position,
    or None when it can't (e.g. "could not determine data type of
    parameter $2"). The statement is only prepared, never executed, and
    deallocated again."""
    try:
        cur.execute(f"PREPARE {PREPARED_NAME} AS {query}")
    except psycopg.Error:
        cur.connection.rollback()
        return None
    cur.execute("SELECT parameter_types::text[] FROM pg_prepared_statements WHERE name = %s", (PREPARED_NAME,))
    row = cur.fetchone()
    cur.execute(f"DEALLOCATE {PREPARED_NAME}")
    return list(row[0]) if row and row[0] is not None else None


def resolve_relations(cur, named: dict[str, tuple[str | None, str]]) -> dict[str, tuple[int, str, str]]:
    """alias -> (oid, schema, table) for the names that are real tables
    (a CTE's name resolves to nothing and is left out)."""
    resolved = {}
    for alias, (schema, table) in named.items():
        qualified = f"{_quote_ident(schema)}.{_quote_ident(table)}" if schema else _quote_ident(table)
        cur.execute(RESOLVE_RELATION_SQL, (qualified,))
        row = cur.fetchone()
        if row is not None:
            resolved[alias] = row
    return resolved


def resolve_column(cur, use: ParamUse, tables: dict[str, tuple[int, str, str]]) -> ResolvedColumn | None:
    if not use.column:
        return None
    parts = use.column
    name = parts[-1]
    if use.relation is not None:
        candidates = [t for t in tables.values() if (t[1], t[2]) == use.relation or t[2] == use.relation[1]]
        candidates = candidates[:1]
    elif len(parts) >= 2:
        qualifier = parts[-2]
        candidates = [tables[qualifier]] if qualifier in tables else [t for t in tables.values() if t[2] == qualifier]
    else:
        candidates = list(tables.values())
    if not candidates:
        return None
    by_oid = {oid: (schema, table) for oid, schema, table in candidates}
    cur.execute(COLUMN_SQL, (list(by_oid), name))
    rows = cur.fetchall()
    if len(rows) != 1:  # not found, or ambiguous between the tables
        return None
    oid, column, type_name = rows[0]
    schema, table = by_oid[oid]
    return ResolvedColumn(schema, table, column, type_name)


def column_samples(cur, column: ResolvedColumn) -> list[str]:
    """Up to MAX_SAMPLES values from the column's statistics, as text: the
    most common ones, topped up from the histogram's spread."""
    try:
        cur.execute(STATS_SQL, (column.schema, column.table, column.column))
        row = cur.fetchone()
    except psycopg.Error:
        cur.connection.rollback()
        return []
    if row is None:
        return []
    common, bounds = row[0] or [], row[1] or []
    values = [v for v in common if v is not None and len(v) <= MAX_SAMPLE_LENGTH][:MAX_SAMPLES]
    if len(values) < 3 and bounds:
        spread = [bounds[0], bounds[len(bounds) // 2], bounds[-1]]
        for value in spread:
            if value is not None and len(value) <= MAX_SAMPLE_LENGTH and value not in values:
                values.append(value)
    return values[:MAX_SAMPLES]


def build_hints(cur, query: str) -> tuple[list[ParamHint], str | None]:
    """cur: a connection to the target in a READ ONLY transaction. Returns
    the hints, and a note when the types couldn't be read."""
    cleaned, statement = parse_single_statement(query)
    numbers = placeholder_numbers(statement)
    if not numbers:
        return [], None
    uses = find_param_uses(statement)
    types = prepared_types(cur, cleaned)
    note = None
    if types is None:
        note = "PostgreSQL couldn't work out every parameter's type, so the types come from the columns only."
    tables = resolve_relations(cur, relations(statement))

    hints = []
    for number in numbers:
        hint = ParamHint(number=number)
        use = uses.get(number)
        if types is not None and number - 1 < len(types):
            hint.type = types[number - 1]
        if use is not None:
            hint.context = use.context
        if use is not None and use.context in ("limit", "offset"):
            hint.suggested = "10" if use.context == "limit" else "0"
            hint.source = "limit"
            hints.append(hint)
            continue

        column = resolve_column(cur, use, tables) if use is not None else None
        if column is not None:
            hint.column = f"{column.schema}.{column.table}.{column.column}"
            hint.type = hint.type or column.type
            element_type = column.type
            literals = [lit for lit in (to_literal(v, element_type) for v in column_samples(cur, column)) if lit]
            if literals:
                # col = ANY($1) takes an array: one array of a few values.
                if hint.type and hint.type.endswith("[]"):
                    hint.samples = [array_literal(literals[:3], element_type)]
                else:
                    hint.samples = literals
                hint.suggested = hint.samples[0]
                hint.source = "statistics"
        if hint.suggested is None:
            hint.suggested = type_default(hint.type)
            hint.source = "type" if hint.suggested else None
        hints.append(hint)
    return hints, note
