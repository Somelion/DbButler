import uuid
from datetime import datetime, timezone

import psycopg
from fastapi import APIRouter, HTTPException

from app.config_advisor import (
    find_autovacuum_disabled_findings,
    find_checksums_disabled_findings,
    find_fsync_off_findings,
    find_full_page_writes_off_findings,
    find_pg_stat_statements_eviction_findings,
    find_random_page_cost_findings,
    find_server_log_settings_findings,
    find_synchronous_commit_off_findings,
    find_version_eol_findings,
)
from app.db.store import store_conn
from app.pg_stat_statements import is_enabled as pg_stat_statements_enabled
from app.routers.advisor_archive import get_hidden_finding_ids
from app.schema_filter import get_allowed_schemas, schema_filter_params, schema_filter_sql
from app.schemas import ConfigAdvisorResponse, IndexFinding
from app.session_policy import HISTORY_DAYS, find_session_policy_findings, parse_setconfig, read_history
from app.target_conn import APPLICATION_NAME, connect_to_target

router = APIRouter(prefix="/api/targets", tags=["config-advisor"])

LOG_SETTINGS_QUERY = """
    SELECT name, setting FROM pg_settings
    WHERE name IN ('logging_collector', 'log_destination', 'log_lock_waits', 'log_temp_files',
                   'log_autovacuum_min_duration', 'log_checkpoints')
"""

# pg_stat_statements_info (and its `dealloc` column) doesn't exist before
# PostgreSQL 14 — version-gated rather than probed-and-caught, same
# reasoning as dashboard.py's checkpoint-stats branch: a failed query aborts
# the rest of the transaction on the same cursor.
PG_STAT_STATEMENTS_INFO_MIN_VERSION = 140000

# {schema_filter} — see app/schema_filter.py::schema_filter_sql.
PER_TABLE_AUTOVACUUM_DISABLED_QUERY = """
    SELECT n.nspname AS schema_name, c.relname AS table_name
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.relkind = 'r'
      AND n.nspname NOT IN ('pg_catalog', 'information_schema')
      AND EXISTS (
          SELECT 1 FROM unnest(c.reloptions) AS opt
          WHERE opt = 'autovacuum_enabled=false'
      )
      {schema_filter}
"""


# Session timeout suggestions (app/session_policy.py, Sprint 12) --------------

# Per-role and per-database settings in effect for this database.
ROLE_SETTINGS_QUERY = """
    SELECT r.rolname, s.setconfig
    FROM pg_db_role_setting s
    LEFT JOIN pg_roles r ON r.oid = s.setrole
    WHERE s.setdatabase IN (0, (SELECT oid FROM pg_database WHERE datname = current_database()))
"""
CAN_READ_FILE_SETTINGS_QUERY = """
    SELECT coalesce((SELECT rolsuper FROM pg_roles WHERE rolname = current_user), false)
        OR pg_has_role(current_user, 'pg_read_all_settings', 'MEMBER')
"""
FILE_SETTINGS_QUERY = """
    SELECT name, setting FROM pg_file_settings
    WHERE applied AND name = ANY(%s)
"""
POLICY_SETTINGS = ["idle_in_transaction_session_timeout", "statement_timeout", "lock_timeout"]

# Store side: the week's lock snapshots (newest first, capped) and the
# idle-in-transaction findings the live cycle opened.
POLICY_SNAPSHOTS_QUERY = """
    SELECT sessions FROM lock_snapshots
    WHERE target_id = %s AND collected_at >= now() - (%s * interval '1 day')
    ORDER BY collected_at DESC
    LIMIT %s
"""
POLICY_IDLE_FINDINGS_QUERY = """
    SELECT count(*) FROM deep_scan_findings
    WHERE target_id = %s AND finding_id LIKE 'idle-tx-%%' AND first_seen_at >= now() - (%s * interval '1 day')
"""
POLICY_MAX_SNAPSHOTS = 5000


def _session_policy_findings(cur, target_id: uuid.UUID) -> list[dict]:
    role_settings: dict[str, dict[str, str]] = {}
    db_settings: dict[str, str] = {}
    cur.execute(ROLE_SETTINGS_QUERY)
    for rolname, setconfig in cur.fetchall():
        values = parse_setconfig(setconfig)
        if rolname is None:
            db_settings.update(values)
        else:
            role_settings.setdefault(rolname, {}).update(values)
    server_settings = None
    cur.execute(CAN_READ_FILE_SETTINGS_QUERY)
    if cur.fetchone()[0]:
        cur.execute(FILE_SETTINGS_QUERY, (POLICY_SETTINGS,))
        server_settings = dict(cur.fetchall())

    with store_conn() as conn, conn.cursor() as store_cur:
        store_cur.execute(POLICY_SNAPSHOTS_QUERY, (target_id, HISTORY_DAYS, POLICY_MAX_SNAPSHOTS))
        snapshots = [row[0] for row in store_cur.fetchall()]
        store_cur.execute(POLICY_IDLE_FINDINGS_QUERY, (target_id, HISTORY_DAYS))
        idle_tx_findings = store_cur.fetchone()[0]

    history = read_history(snapshots, APPLICATION_NAME)
    return find_session_policy_findings(history, idle_tx_findings, role_settings, db_settings, server_settings)


@router.get("/{target_id}/config-advisor", response_model=ConfigAdvisorResponse)
def get_config_advisor(target_id: uuid.UUID):
    allowed_schemas = get_allowed_schemas(target_id)
    try:
        with connect_to_target(target_id) as conn, conn.cursor() as cur:
            findings = compute_config_advisor_findings(cur, allowed_schemas, target_id)
    except psycopg.Error as exc:
        raise HTTPException(status_code=502, detail=f"Could not reach target: {exc}") from exc

    hidden_ids = get_hidden_finding_ids(target_id)
    findings = [finding for finding in findings if finding["id"] not in hidden_ids]
    return ConfigAdvisorResponse(findings=[IndexFinding(**finding) for finding in findings])


def compute_config_advisor_findings(
    cur, allowed_schemas: list[str] | None = None, target_id: uuid.UUID | None = None
) -> list[dict]:
    """Runs all Configuration Advisor checks against an already-open target
    cursor and returns raw finding dicts, unfiltered by archive state. Shared
    by the on-demand endpoint above and the nightly deep scan
    (scheduler.py::run_deep_scan_cycle) so the two never drift apart.
    allowed_schemas (app/schema_filter.py) only narrows the one per-table
    check here (the rest are server-wide settings, not schema-scoped).
    With target_id, the session timeout suggestions (Sprint 12), which read
    the store's lock history, are added."""
    cur.execute("SHOW autovacuum")
    autovacuum_enabled = cur.fetchone()[0] == "on"

    cur.execute(
        PER_TABLE_AUTOVACUUM_DISABLED_QUERY.format(schema_filter=schema_filter_sql("n.nspname", allowed_schemas)),
        schema_filter_params(allowed_schemas),
    )
    per_table_rows = cur.fetchall()

    cur.execute("SHOW fsync")
    fsync_enabled = cur.fetchone()[0] == "on"

    cur.execute("SHOW random_page_cost")
    random_page_cost = float(cur.fetchone()[0])

    cur.execute("SHOW synchronous_commit")
    synchronous_commit = cur.fetchone()[0]

    cur.execute("SHOW full_page_writes")
    full_page_writes = cur.fetchone()[0] == "on"

    cur.execute("SHOW server_version_num")
    version_num = int(cur.fetchone()[0])
    major_version = version_num // 10000

    # pg_control_init() is superuser-only by default and isn't granted to
    # pg_monitor (this app's recommended role) — checked with
    # has_function_privilege() first rather than attempting the call and
    # catching a permission error, since a failed query on this cursor
    # would abort the rest of this function's shared transaction.
    cur.execute("SELECT has_function_privilege('pg_control_init()', 'EXECUTE')")
    data_page_checksum_version = None
    if cur.fetchone()[0]:
        cur.execute("SELECT data_page_checksum_version FROM pg_control_init()")
        data_page_checksum_version = cur.fetchone()[0]

    # Sprint 15: logging settings for the server log lane. pg_settings
    # shows these to every role (none is superuser-only to read).
    cur.execute(LOG_SETTINGS_QUERY)
    log_settings = dict(cur.fetchall())

    pg_stat_statements_findings = []
    if pg_stat_statements_enabled(cur) and version_num >= PG_STAT_STATEMENTS_INFO_MIN_VERSION:
        cur.execute("SELECT dealloc, stats_reset FROM pg_stat_statements_info")
        dealloc, stats_reset = cur.fetchone()
        cur.execute("SHOW pg_stat_statements.max")
        pg_stat_statements_max = int(cur.fetchone()[0])
        pg_stat_statements_findings = find_pg_stat_statements_eviction_findings(
            dealloc, stats_reset, pg_stat_statements_max
        )

    return (
        find_autovacuum_disabled_findings(autovacuum_enabled, per_table_rows)
        + find_fsync_off_findings(fsync_enabled)
        + find_random_page_cost_findings(random_page_cost)
        + find_synchronous_commit_off_findings(synchronous_commit)
        + find_full_page_writes_off_findings(full_page_writes)
        + find_version_eol_findings(major_version, datetime.now(timezone.utc).date())
        + find_checksums_disabled_findings(data_page_checksum_version)
        + pg_stat_statements_findings
        + find_server_log_settings_findings(log_settings, major_version)
        + (_session_policy_findings(cur, target_id) if target_id is not None else [])
    )
