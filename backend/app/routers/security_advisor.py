import uuid

import psycopg
from fastapi import APIRouter, HTTPException

from app.routers.advisor_archive import get_hidden_finding_ids
from app.schema_filter import get_allowed_schemas, schema_filter_params, schema_filter_sql
from app.schemas import IndexFinding, SecurityAdvisorResponse
from app.security_advisor import (
    find_audit_logging_findings,
    find_excess_superuser_findings,
    find_hba_findings,
    find_non_tls_session_findings,
    find_password_encryption_findings,
    find_public_grant_findings,
    find_rls_enabled_without_policy_findings,
    find_rls_policy_without_enforcement_findings,
    find_role_expiry_findings,
    find_security_definer_search_path_findings,
    find_ssl_disabled_findings,
)
from app.target_conn import connect_to_target

router = APIRouter(prefix="/api/targets", tags=["security-advisor"])

PGAUDIT_INSTALLED_QUERY = "SELECT 1 FROM pg_extension WHERE extname = 'pgaudit'"
SUPERUSER_ROLES_QUERY = "SELECT rolname FROM pg_roles WHERE rolsuper"

# Only explicit table-level grants to PUBLIC — the implicit schema-level
# CREATE-on-public default (dropped in PG15 anyway) is a different, noisier
# signal not worth conflating with this.
# {schema_filter} — see app/schema_filter.py::schema_filter_sql.
PUBLIC_GRANTS_QUERY = """
    SELECT table_schema, table_name, string_agg(DISTINCT privilege_type, ', ' ORDER BY privilege_type)
    FROM information_schema.table_privileges
    WHERE grantee = 'PUBLIC' AND table_schema NOT IN ('pg_catalog', 'information_schema')
      {schema_filter}
    GROUP BY table_schema, table_name
    ORDER BY table_schema, table_name
"""

RLS_POLICY_WITHOUT_ENFORCEMENT_QUERY = """
    SELECT DISTINCT p.schemaname, p.tablename
    FROM pg_policies p
    JOIN pg_namespace n ON n.nspname = p.schemaname
    JOIN pg_class c ON c.relname = p.tablename AND c.relnamespace = n.oid
    WHERE NOT c.relrowsecurity
      {schema_filter}
    ORDER BY 1, 2
"""

RLS_ENABLED_WITHOUT_POLICY_QUERY = """
    SELECT n.nspname, c.relname
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.relkind = 'r' AND c.relrowsecurity
      AND NOT EXISTS (
          SELECT 1 FROM pg_policies p WHERE p.schemaname = n.nspname AND p.tablename = c.relname
      )
      {schema_filter}
    ORDER BY 1, 2
"""

SECURITY_DEFINER_SEARCH_PATH_QUERY = """
    SELECT n.nspname, p.proname
    FROM pg_proc p
    JOIN pg_namespace n ON n.oid = p.pronamespace
    WHERE p.prosecdef
      AND n.nspname NOT IN ('pg_catalog', 'information_schema')
      AND NOT EXISTS (
          SELECT 1 FROM unnest(COALESCE(p.proconfig, ARRAY[]::text[])) cfg WHERE cfg LIKE 'search_path=%%'
      )
      {schema_filter}
    ORDER BY 1, 2
"""


# --- Sprint 14 ---------------------------------------------------------------
# pg_hba_file_rules and pg_authid are superuser-only by default; each is
# checked for access first, so a monitoring role without it gets a notice
# (hba) or a skipped check (md5 hashes), never a failed request.
HBA_READABLE_QUERY = """
    SELECT CASE WHEN to_regprocedure('pg_catalog.pg_hba_file_rules()') IS NULL THEN false
                ELSE has_table_privilege('pg_catalog.pg_hba_file_rules', 'SELECT')
                     AND has_function_privilege(to_regprocedure('pg_catalog.pg_hba_file_rules()'), 'EXECUTE')
           END
"""
# to_jsonb keeps whatever columns this version has (file_name since PG15).
HBA_RULES_QUERY = "SELECT to_jsonb(r) FROM pg_catalog.pg_hba_file_rules r ORDER BY r.line_number"
AUTHID_READABLE_QUERY = "SELECT has_table_privilege('pg_catalog.pg_authid', 'SELECT')"
# Role names only; the hash itself never leaves the server.
MD5_ROLES_QUERY = "SELECT rolname FROM pg_authid WHERE rolcanlogin AND rolpassword LIKE 'md5%' ORDER BY 1"
NO_EXPIRY_ROLES_WITH_PASSWORD_QUERY = """
    SELECT rolname FROM pg_authid
    WHERE rolcanlogin AND rolvaliduntil IS NULL AND rolpassword IS NOT NULL AND rolname !~ '^pg_'
    ORDER BY 1
"""
# pg_roles hides whether a role has a password, so without pg_authid every
# login role without an expiry is listed.
NO_EXPIRY_ROLES_QUERY = """
    SELECT rolname FROM pg_roles
    WHERE rolcanlogin AND rolvaliduntil IS NULL AND rolname !~ '^pg_'
    ORDER BY 1
"""
# Client sessions from another machine without TLS; DbButler's own session
# is left out.
NON_TLS_SESSIONS_QUERY = """
    SELECT count(*), coalesce(array_agg(DISTINCT host(a.client_addr)), '{}')
    FROM pg_stat_activity a
    JOIN pg_stat_ssl s ON s.pid = a.pid
    WHERE a.backend_type = 'client backend' AND a.pid <> pg_backend_pid()
      AND NOT s.ssl AND a.client_addr IS NOT NULL
      AND NOT (a.client_addr <<= '127.0.0.0/8'::inet OR a.client_addr = '::1'::inet)
"""


def _sprint14_findings(cur, ssl_enabled: bool) -> list[dict]:
    cur.execute(HBA_READABLE_QUERY)
    hba_rows = None
    if cur.fetchone()[0]:
        cur.execute(HBA_RULES_QUERY)
        hba_rows = [row[0] for row in cur.fetchall()]

    cur.execute("SHOW password_encryption")
    password_encryption = cur.fetchone()[0]

    cur.execute(AUTHID_READABLE_QUERY)
    authid_readable = cur.fetchone()[0]
    md5_roles = None
    if authid_readable:
        cur.execute(MD5_ROLES_QUERY)
        md5_roles = [row[0] for row in cur.fetchall()]
    cur.execute(NO_EXPIRY_ROLES_WITH_PASSWORD_QUERY if authid_readable else NO_EXPIRY_ROLES_QUERY)
    no_expiry = [row[0] for row in cur.fetchall()]

    cur.execute(NON_TLS_SESSIONS_QUERY)
    plain_sessions, addresses = cur.fetchone()

    return (
        find_hba_findings(hba_rows, ssl_enabled)
        + find_password_encryption_findings(password_encryption, md5_roles)
        + find_role_expiry_findings(no_expiry)
        + find_non_tls_session_findings(ssl_enabled, plain_sessions, list(addresses or []))
    )


@router.get("/{target_id}/security-advisor", response_model=SecurityAdvisorResponse)
def get_security_advisor(target_id: uuid.UUID):
    allowed_schemas = get_allowed_schemas(target_id)
    try:
        with connect_to_target(target_id) as conn, conn.cursor() as cur:
            findings = compute_security_advisor_findings(cur, allowed_schemas)
    except psycopg.Error as exc:
        raise HTTPException(status_code=502, detail=f"Could not reach target: {exc}") from exc

    hidden_ids = get_hidden_finding_ids(target_id)
    findings = [finding for finding in findings if finding["id"] not in hidden_ids]
    return SecurityAdvisorResponse(findings=[IndexFinding(**finding) for finding in findings])


def compute_security_advisor_findings(cur, allowed_schemas: list[str] | None = None) -> list[dict]:
    """Runs all Security/Compliance Advisor checks against an already-open
    target cursor and returns raw finding dicts, unfiltered by archive
    state. Shared by the on-demand endpoint above and the nightly deep scan
    (scheduler.py::run_deep_scan_cycle) so the two never drift apart.
    allowed_schemas (app/schema_filter.py) narrows the four table/policy/
    function checks — audit logging, SSL, and excess-superuser are
    server-wide, not schema-scoped."""
    schema_params = schema_filter_params(allowed_schemas)

    cur.execute(PGAUDIT_INSTALLED_QUERY)
    pgaudit_installed = cur.fetchone() is not None

    cur.execute("SHOW log_statement")
    log_statement = cur.fetchone()[0]

    cur.execute("SHOW ssl")
    ssl_enabled = cur.fetchone()[0] == "on"

    cur.execute(SUPERUSER_ROLES_QUERY)
    superuser_roles = [row[0] for row in cur.fetchall()]

    cur.execute(PUBLIC_GRANTS_QUERY.format(schema_filter=schema_filter_sql("table_schema", allowed_schemas)), schema_params)
    public_grant_rows = cur.fetchall()

    cur.execute(
        RLS_POLICY_WITHOUT_ENFORCEMENT_QUERY.format(schema_filter=schema_filter_sql("p.schemaname", allowed_schemas)),
        schema_params,
    )
    rls_policy_without_enforcement_rows = cur.fetchall()

    cur.execute(
        RLS_ENABLED_WITHOUT_POLICY_QUERY.format(schema_filter=schema_filter_sql("n.nspname", allowed_schemas)),
        schema_params,
    )
    rls_enabled_without_policy_rows = cur.fetchall()

    cur.execute(
        SECURITY_DEFINER_SEARCH_PATH_QUERY.format(schema_filter=schema_filter_sql("n.nspname", allowed_schemas)),
        schema_params,
    )
    security_definer_rows = cur.fetchall()

    return (
        find_audit_logging_findings(pgaudit_installed, log_statement)
        + find_ssl_disabled_findings(ssl_enabled)
        + find_excess_superuser_findings(superuser_roles)
        + find_public_grant_findings(public_grant_rows)
        + find_rls_policy_without_enforcement_findings(rls_policy_without_enforcement_rows)
        + find_rls_enabled_without_policy_findings(rls_enabled_without_policy_rows)
        + find_security_definer_search_path_findings(security_definer_rows)
        + _sprint14_findings(cur, ssl_enabled)
    )
