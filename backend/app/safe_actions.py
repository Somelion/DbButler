"""One pipeline for every change DbButler makes to a monitored database
(Sprint 16, generalising Sprint 9's index DROP with Undo):

    preview SQL -> confirm -> run -> save rollback -> verify

- plan_statements() turns the statements an Apply would run into steps,
  each with the statement that reverses it (read from the target's catalog
  now, before anything changes) and what will be checked afterwards. The
  preview endpoints return exactly this, so what the confirm dialog shows
  is what runs.
- run_steps() saves each step's rollback to applied_actions *before* the
  statement runs (a change is never made without its way back), runs it,
  then checks the catalog to confirm the change is in place and records
  the result.
- Undo (routers/applied_actions.py) runs the saved rollback, which is
  checked against ROLLBACK_STATEMENT first.

Supported statements: CREATE/DROP INDEX CONCURRENTLY, ALTER TABLE … ALTER
COLUMN … SET STATISTICS n, ALTER TABLE … SET (storage parameters), and
ANALYZE and REINDEX INDEX CONCURRENTLY (nothing to undo: statistics, or the
same index rebuilt in place). VACUUM, cancel and terminate aren't changes that
can be reversed or verified; they keep their own confirm dialog and audit
line.
"""

import logging
import re
import uuid
from dataclasses import dataclass, field

import psycopg

from app.auth import current_actor
from app.db.store import store_conn
from app.logging_setup import first_line
from app.schemas import ActionPreview, ActionPreviewStep, ActionRunResult, ActionStepResult
from app.sql_ident import (
    QUALIFIED_NAME_PATTERN,
    concurrent_rollback_ddl,
    parse_qualified_name,
    quote_ident,
    quote_qualified,
)
from app.units import format_bytes

logger = logging.getLogger(__name__)

_QN = QUALIFIED_NAME_PATTERN
_IDENT = r'(?:"(?:[^"]|"")+"|[A-Za-z_][A-Za-z0-9_$]*)'

CREATE_INDEX = re.compile(
    rf"^\s*CREATE\s+(?:UNIQUE\s+)?INDEX\s+CONCURRENTLY\s+(?:IF\s+NOT\s+EXISTS\s+)?({_QN})\s+ON\s+(?:ONLY\s+)?({_QN})",
    re.IGNORECASE,
)
DROP_INDEX = re.compile(rf"^\s*DROP\s+INDEX\s+CONCURRENTLY\s+(?:IF\s+EXISTS\s+)?({_QN})\s*;?\s*$", re.IGNORECASE)
SET_STATISTICS = re.compile(
    rf"^\s*ALTER\s+TABLE\s+(?:ONLY\s+)?({_QN})\s+ALTER\s+COLUMN\s+({_IDENT})\s+SET\s+STATISTICS\s+(-?\d+)\s*;?\s*$",
    re.IGNORECASE,
)
SET_OPTIONS = re.compile(rf"^\s*ALTER\s+TABLE\s+(?:ONLY\s+)?({_QN})\s+SET\s*\((.+)\)\s*;?\s*$", re.IGNORECASE | re.DOTALL)
ANALYZE = re.compile(rf"^\s*ANALYZE\s+({_QN})\s*;?\s*$", re.IGNORECASE)
REINDEX = re.compile(rf"^\s*REINDEX\s+INDEX\s+CONCURRENTLY\s+({_QN})\s*;?\s*$", re.IGNORECASE)

# REINDEX … CONCURRENTLY exists from PostgreSQL 12.
REINDEX_CONCURRENTLY_MIN_VERSION = 120000

# What an Undo may run: the rollbacks plan_statements() writes, nothing else.
ROLLBACK_STATEMENT = re.compile(
    r"^\s*(CREATE\s+(UNIQUE\s+)?INDEX\s+CONCURRENTLY\s"
    r"|DROP\s+INDEX\s+CONCURRENTLY\s"
    r"|ALTER\s+TABLE\s+\S.*\s(SET\s+STATISTICS\s+-?\d+|SET\s*\(|RESET\s*\())",
    re.IGNORECASE | re.DOTALL,
)

# A storage parameter name and value as the advisors write them.
_OPTION = re.compile(r"^\s*([a-z_][a-z0-9_.]*)\s*=\s*([A-Za-z0-9_.+-]+)\s*$")

KIND_CREATE_INDEX = "create_index"
KIND_DROP_INDEX = "drop_index"
KIND_ALTER_TABLE = "alter_table"
KIND_ANALYZE = "analyze"
KIND_REINDEX = "reindex"
# Steps with nothing to undo, by design.
NO_ROLLBACK_KINDS = (KIND_ANALYZE, KIND_REINDEX)

INDEX_DEFINITION_SQL = """
    SELECT t.relname, pg_get_indexdef(c.oid), pg_relation_size(c.oid)
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    JOIN pg_index i ON i.indexrelid = c.oid
    JOIN pg_class t ON t.oid = i.indrelid
    WHERE n.nspname = %s AND c.relname = %s AND c.relkind IN ('i', 'I')
"""
INDEX_STATE_SQL = """
    SELECT i.indisvalid
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace JOIN pg_index i ON i.indexrelid = c.oid
    WHERE n.nspname = %s AND c.relname = %s
"""
TABLE_SCHEMA_SQL = """
    SELECT n.nspname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.oid = to_regclass(%s)
"""
RELOPTIONS_SQL = """
    SELECT c.reloptions FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = %s AND c.relname = %s
"""
ATTSTATTARGET_SQL = """
    SELECT a.attstattarget
    FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = %s AND c.relname = %s AND a.attname = %s AND NOT a.attisdropped
"""


class ActionPlanError(ValueError):
    """A statement the pipeline can't run (or can't make reversible)."""


@dataclass
class Step:
    statement: str
    kind: str
    schema_name: str
    table_name: str | None
    object_name: str
    rollback: str | None
    verify: str
    object_bytes: int | None = None
    # What verify() compares against, filled in by plan_statements().
    expect: dict = field(default_factory=dict)


@dataclass
class StepResult:
    statement: str
    applied_action_id: uuid.UUID | None
    verified: bool | None
    verify_message: str | None


def _split_name(text: str, default_schema: str | None = None) -> tuple[str | None, str]:
    parts = parse_qualified_name(text)
    return (parts[-2] if len(parts) > 1 else default_schema), parts[-1]


def _table_schema(cur, table_text: str) -> str:
    cur.execute(TABLE_SCHEMA_SQL, (table_text,))
    row = cur.fetchone()
    if row is None:
        raise ActionPlanError(f"Table {table_text} doesn't exist.")
    return row[0]


def parse_options(text: str) -> dict[str, str]:
    options = {}
    for part in text.split(","):
        match = _OPTION.match(part)
        if match is None:
            raise ActionPlanError(f"Can't read the storage parameter {part.strip()!r}.")
        options[match.group(1).lower()] = match.group(2)
    return options


def reloptions_dict(reloptions: list[str] | None) -> dict[str, str]:
    result = {}
    for item in reloptions or []:
        name, _, value = item.partition("=")
        result[name.lower()] = value
    return result


def options_rollback(table_sql: str, new: dict[str, str], current: dict[str, str]) -> str:
    """The ALTER TABLE that puts every option in `new` back the way it is
    in `current`: SET to the old value, or RESET when it had none."""
    restore = [f"{name} = {current[name]}" for name in new if name in current]
    reset = [name for name in new if name not in current]
    clauses = []
    if restore:
        clauses.append(f"SET ({', '.join(restore)})")
    if reset:
        clauses.append(f"RESET ({', '.join(reset)})")
    return f"ALTER TABLE {table_sql} {', '.join(clauses)};"


def plan_statements(cur, statements: list[str]) -> list[Step]:
    """cur: a connection to the target (read-only use here). Raises
    ActionPlanError for a statement outside the supported set."""
    steps = []
    for statement in statements:
        statement = statement.strip().rstrip(";").strip() + ";"
        if match := CREATE_INDEX.match(statement):
            table_schema, table = _split_name(match.group(2))
            table_schema = table_schema or _table_schema(cur, match.group(2))
            index_schema, index = _split_name(match.group(1), table_schema)
            steps.append(
                Step(
                    statement=statement,
                    kind=KIND_CREATE_INDEX,
                    schema_name=index_schema,
                    table_name=table,
                    object_name=index,
                    rollback=f"DROP INDEX CONCURRENTLY {quote_qualified(index_schema, index)};",
                    verify=f"The index {index_schema}.{index} exists and is valid.",
                )
            )
        elif match := DROP_INDEX.match(statement):
            # Generated DROP DDL is always schema-qualified; an unqualified
            # name would resolve through search_path, i.e. public.
            schema, index = _split_name(match.group(1), "public")
            cur.execute(INDEX_DEFINITION_SQL, (schema, index))
            row = cur.fetchone()
            if row is None:
                raise ActionPlanError(f"The index {schema}.{index} doesn't exist (any more).")
            table, definition, size = row
            rollback = concurrent_rollback_ddl(definition)
            if rollback is None:
                raise ActionPlanError(f"Can't build the statement that recreates {schema}.{index}, so it isn't dropped.")
            steps.append(
                Step(
                    statement=statement,
                    kind=KIND_DROP_INDEX,
                    schema_name=schema,
                    table_name=table,
                    object_name=index,
                    rollback=rollback,
                    verify=f"The index {schema}.{index} is gone.",
                    object_bytes=size,
                )
            )
        elif match := SET_STATISTICS.match(statement):
            schema, table = _split_name(match.group(1))
            schema = schema or _table_schema(cur, match.group(1))
            column = parse_qualified_name(match.group(2))[-1]
            cur.execute(ATTSTATTARGET_SQL, (schema, table, column))
            row = cur.fetchone()
            if row is None:
                raise ActionPlanError(f"Column {column} isn't on {schema}.{table}.")
            old = row[0] if row[0] is not None else -1  # NULL = default since PostgreSQL 17
            table_sql = quote_qualified(schema, table)
            steps.append(
                Step(
                    statement=statement,
                    kind=KIND_ALTER_TABLE,
                    schema_name=schema,
                    table_name=table,
                    object_name=table,
                    rollback=f"ALTER TABLE {table_sql} ALTER COLUMN {quote_ident(column)} SET STATISTICS {old};",
                    verify=f"The statistics target of {schema}.{table}.{column} is {int(match.group(3))}.",
                    expect={"column": column, "statistics": int(match.group(3))},
                )
            )
        elif match := SET_OPTIONS.match(statement):
            schema, table = _split_name(match.group(1))
            schema = schema or _table_schema(cur, match.group(1))
            new = parse_options(match.group(2))
            cur.execute(RELOPTIONS_SQL, (schema, table))
            row = cur.fetchone()
            if row is None:
                raise ActionPlanError(f"Table {schema}.{table} doesn't exist.")
            current = reloptions_dict(row[0])
            listed = ", ".join(f"{k}={v}" for k, v in new.items())
            steps.append(
                Step(
                    statement=statement,
                    kind=KIND_ALTER_TABLE,
                    schema_name=schema,
                    table_name=table,
                    object_name=table,
                    rollback=options_rollback(quote_qualified(schema, table), new, current),
                    verify=f"{schema}.{table} has {listed}.",
                    expect={"options": new},
                )
            )
        elif match := ANALYZE.match(statement):
            schema, table = _split_name(match.group(1), "public")
            steps.append(
                Step(
                    statement=statement,
                    kind=KIND_ANALYZE,
                    schema_name=schema,
                    table_name=table,
                    object_name=table,
                    rollback=None,
                    verify="Nothing to check: ANALYZE only refreshes statistics.",
                )
            )
        elif match := REINDEX.match(statement):
            # Generated REINDEX DDL is always schema-qualified, like DROP.
            schema, index = _split_name(match.group(1), "public")
            cur.execute("SELECT current_setting('server_version_num')::int")
            if cur.fetchone()[0] < REINDEX_CONCURRENTLY_MIN_VERSION:
                raise ActionPlanError(
                    "REINDEX … CONCURRENTLY needs PostgreSQL 12 or newer. On this server, build a copy with "
                    "CREATE INDEX CONCURRENTLY and drop the old index instead."
                )
            cur.execute(INDEX_DEFINITION_SQL, (schema, index))
            row = cur.fetchone()
            if row is None:
                raise ActionPlanError(f"The index {schema}.{index} doesn't exist (any more).")
            table, _definition, size = row
            steps.append(
                Step(
                    statement=statement,
                    kind=KIND_REINDEX,
                    schema_name=schema,
                    table_name=table,
                    object_name=index,
                    rollback=None,
                    verify=f"The index {schema}.{index} is valid after the rebuild, and its new size.",
                    object_bytes=size,
                )
            )
        else:
            raise ActionPlanError(
                "This change isn't one DbButler can run and undo from here (CREATE/DROP INDEX CONCURRENTLY, "
                "REINDEX INDEX CONCURRENTLY, ALTER TABLE … SET STATISTICS or SET (…), ANALYZE). Review it and run "
                "it yourself if it's what you want."
            )
    return steps


def verify_step(cur, step: Step) -> tuple[bool | None, str]:
    """Reads the target's catalog after the step ran."""
    if step.kind == KIND_CREATE_INDEX:
        cur.execute(INDEX_STATE_SQL, (step.schema_name, step.object_name))
        row = cur.fetchone()
        if row is None:
            return False, f"The index {step.schema_name}.{step.object_name} isn't there."
        if not row[0]:
            return False, (
                f"The index {step.schema_name}.{step.object_name} exists but is INVALID (the build didn't finish). "
                "Drop it and try again."
            )
        return True, f"The index {step.schema_name}.{step.object_name} exists and is valid."
    if step.kind == KIND_DROP_INDEX:
        cur.execute(INDEX_STATE_SQL, (step.schema_name, step.object_name))
        if cur.fetchone() is not None:
            return False, f"The index {step.schema_name}.{step.object_name} is still there."
        return True, f"The index {step.schema_name}.{step.object_name} is gone."
    if step.kind == KIND_REINDEX:
        cur.execute(INDEX_STATE_SQL, (step.schema_name, step.object_name))
        row = cur.fetchone()
        if row is None:
            return False, f"The index {step.schema_name}.{step.object_name} isn't there."
        if not row[0]:
            return False, f"The index {step.schema_name}.{step.object_name} is INVALID after the rebuild."
        cur.execute(INDEX_DEFINITION_SQL, (step.schema_name, step.object_name))
        size_row = cur.fetchone()
        sizes = ""
        if size_row is not None and step.object_bytes is not None:
            sizes = f" Size {format_bytes(step.object_bytes)} → {format_bytes(size_row[2])}."
        return True, f"The index {step.schema_name}.{step.object_name} was rebuilt and is valid.{sizes}"
    if step.kind == KIND_ALTER_TABLE and "statistics" in step.expect:
        cur.execute(ATTSTATTARGET_SQL, (step.schema_name, step.table_name, step.expect["column"]))
        row = cur.fetchone()
        now = row[0] if row and row[0] is not None else -1
        ok = now == step.expect["statistics"]
        return ok, f"The statistics target is {now}." + ("" if ok else f" Expected {step.expect['statistics']}.")
    if step.kind == KIND_ALTER_TABLE and "options" in step.expect:
        cur.execute(RELOPTIONS_SQL, (step.schema_name, step.table_name))
        row = cur.fetchone()
        current = reloptions_dict(row[0] if row else None)
        wrong = [k for k, v in step.expect["options"].items() if current.get(k) != v]
        if wrong:
            return False, f"Not in place: {', '.join(wrong)}."
        return True, "The storage parameters are in place."
    return None, step.verify


def _actor_name() -> str:
    actor = current_actor()
    return actor.username if actor is not None else "system"


def _record_pending(target_id: uuid.UUID, step: Step, source_finding_id: str | None) -> uuid.UUID:
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO applied_actions
                (target_id, action, schema_name, table_name, object_name, executed_ddl, rollback_ddl,
                 object_bytes, source_finding_id, status, applied_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending', %s)
            RETURNING id
            """,
            (
                target_id,
                step.kind,
                step.schema_name,
                step.table_name,
                step.object_name,
                step.statement,
                step.rollback,
                step.object_bytes,
                source_finding_id,
                _actor_name(),
            ),
        )
        action_id = cur.fetchone()[0]
        conn.commit()
    return action_id


def _finish(action_id: uuid.UUID, status: str, error: str | None, verified: bool | None, message: str | None) -> None:
    try:
        with store_conn() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE applied_actions SET status = %s, error = %s, verified = %s, verify_message = %s WHERE id = %s",
                (status, error, verified, message, action_id),
            )
            conn.commit()
    except psycopg.Error:
        # The change itself went through and its rollback is saved; the
        # row just stays 'pending', which Undo also accepts.
        logger.warning("applied_actions row %s couldn't be updated to %s", action_id, status)


class StepFailed(Exception):
    def __init__(self, step: Step, error: psycopg.Error, done: list[StepResult]):
        super().__init__(first_line(error))
        self.step = step
        self.error = error
        self.done = done


def run_steps(target_cur, target_id: uuid.UUID, steps: list[Step], source_finding_id: str | None) -> list[StepResult]:
    """target_cur: an autocommit connection (CONCURRENTLY refuses to run
    in a transaction block). Stops at the first failing statement and
    raises StepFailed with what had already been done."""
    results: list[StepResult] = []
    for step in steps:
        action_id = None
        if step.rollback is not None:
            # Saved before the statement runs: a store failure here raises
            # before anything on the target changes.
            action_id = _record_pending(target_id, step, source_finding_id)
        try:
            target_cur.execute(step.statement)
        except psycopg.Error as exc:
            if action_id is not None:
                _finish(action_id, "failed", first_line(exc), None, None)
            raise StepFailed(step, exc, results) from exc
        try:
            verified, message = verify_step(target_cur, step)
        except psycopg.Error as exc:
            verified, message = None, f"Couldn't check: {first_line(exc)}"
        if action_id is not None:
            _finish(action_id, "applied", None, verified, message)
        results.append(StepResult(step.statement, action_id, verified, message))
    return results


def action_preview(steps: list[Step]) -> ActionPreview:
    return ActionPreview(
        steps=[ActionPreviewStep(statement=s.statement, rollback=s.rollback, verify=s.verify, kind=s.kind) for s in steps],
        reversible=all(s.rollback is not None or s.kind in NO_ROLLBACK_KINDS for s in steps),
        notes=preview_notes(steps),
    )


def action_run_result(results: list[StepResult]) -> ActionRunResult:
    unverified = [r for r in results if r.verified is False]
    message = "Applied." if not unverified else "Applied, but the check afterwards didn't find the change in place."
    return ActionRunResult(
        ok=not unverified,
        message=message,
        steps=[
            ActionStepResult(
                statement=r.statement,
                applied_action_id=r.applied_action_id,
                verified=r.verified,
                verify_message=r.verify_message,
            )
            for r in results
        ],
    )


def preview_notes(steps: list[Step]) -> list[str]:
    notes = []
    if any(s.kind in (KIND_CREATE_INDEX, KIND_DROP_INDEX) for s in steps):
        notes.append(
            "CONCURRENTLY doesn't block reads or writes, but waits for older transactions to finish and can take "
            "minutes on a big table."
        )
    if any(s.kind == KIND_ALTER_TABLE for s in steps):
        notes.append("ALTER TABLE takes a brief lock on the table to update its catalog entry.")
    for step in steps:
        if step.kind == KIND_REINDEX:
            size = f" (about {format_bytes(step.object_bytes)})" if step.object_bytes else ""
            notes.append(
                "REINDEX … CONCURRENTLY builds a new copy next to the old index and swaps them: reads and writes "
                f"carry on, but it needs free disk about the size of the index{size} and can take minutes. If it "
                f"is interrupted it leaves an INVALID {step.object_name}_ccnew behind — drop that before retrying."
            )
    return notes
