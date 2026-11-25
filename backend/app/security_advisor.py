"""Security/Compliance Advisor analyzers — pure functions over
pg_extension / pg_settings / pg_roles rows (routers/security_advisor.py).
Narrower audience than the performance/ops Advisor categories: compliance
and in-transit-encryption gaps rather than anything actively slow or at
risk of data loss today, so severities stay soft (informational or
attention) — these are nudges toward better practice, not alarms, and
several of them are perfectly reasonable choices in a trusted,
single-admin, local-network setup. The one exception (Sprint 14) is a
pg_hba.conf rule that lets anyone on the network in without a password, or
sends passwords in clear text over it: critical.
"""

CATEGORY = "security advisor"


def find_audit_logging_findings(pgaudit_installed: bool, log_statement: str) -> list[dict]:
    """pgaudit_installed: whether the pgaudit extension is created on this
    database. log_statement: the server's current SHOW log_statement value
    ('none'/'ddl'/'mod'/'all'). pgAudit is the go-to answer here because it
    produces structured, SIEM-consumable logs and — importantly — captures
    ad hoc psql/DBA activity and ETL jobs that log_statement-based (or
    application-level) audit trails miss entirely."""
    if pgaudit_installed:
        return []

    if log_statement == "none":
        severity = "attention"
        title = "No SQL-level audit trail exists on this database"
        summary = (
            "Neither pgAudit nor log_statement is capturing SQL activity — there's no record of who "
            "ran what. Compliance reviews (SOC2/HIPAA-style) often fail not because a system was "
            "insecure, but because there was no evidence that it was."
        )
    else:
        severity = "unknown"
        title = f"Audit logging relies on log_statement={log_statement}, not pgAudit"
        summary = (
            f"log_statement={log_statement} produces free-form text log lines, not structured, "
            "SIEM-parseable output, and won't capture ad hoc psql/DBA activity or ETL jobs the way "
            "pgAudit does."
        )

    return [
        {
            "id": "audit-logging-gap",
            "category": CATEGORY,
            "severity": severity,
            "title": title,
            "summary": summary,
            "detail": f"pgaudit_installed=false log_statement={log_statement}",
            "suggested_action": (
                "If compliance or audit requirements apply here, install the pgAudit extension (add "
                "it to shared_preload_libraries, restart, then CREATE EXTENSION pgaudit) for "
                "structured, SIEM-consumable audit logs."
            ),
        }
    ]


def find_ssl_disabled_findings(ssl_enabled: bool) -> list[dict]:
    if ssl_enabled:
        return []
    return [
        {
            "id": "ssl-disabled",
            "category": CATEGORY,
            "severity": "attention",
            "title": "SSL is disabled — connections aren't encrypted in transit",
            "summary": (
                "With ssl off, no client connection to this server is encrypted, including "
                "credentials and query data sent over the network."
            ),
            "detail": "ssl=off",
            "suggested_action": (
                "If any client connects over an untrusted network, enable ssl and configure "
                "ssl_cert_file/ssl_key_file. Safe to leave off only when every connection stays on a "
                "trusted, private network (e.g. a local Docker Compose setup)."
            ),
        }
    ]


# More than the single bootstrap superuser role is a least-privilege signal
# worth a soft nudge — not necessarily wrong (some setups intentionally run
# a couple of admin accounts), so this stays informational rather than a
# hard warning.
EXPECTED_SUPERUSER_COUNT = 1


def find_public_grant_findings(rows: list[tuple]) -> list[dict]:
    """rows: (schema, table, privileges_csv) for user tables with at least
    one privilege explicitly granted to PUBLIC — see PUBLIC_GRANTS_QUERY in
    routers/security_advisor.py. Unlike the schema-level CREATE-on-public
    default (dropped in PG15), a table-level PUBLIC grant is always
    something a human explicitly ran, but it's easy to forget it applies to
    every current and future role on the cluster, not just the one it was
    meant for."""
    findings = []
    for schema, table, privileges_csv in rows:
        full_name = f"{schema}.{table}"
        findings.append(
            {
                "id": f"public-grant-{schema}-{table}",
                "category": CATEGORY,
                "severity": "unknown",
                "title": f"{full_name} grants {privileges_csv} to PUBLIC",
                "summary": (
                    f"Every role on this database — current and future — can {privileges_csv.lower()} "
                    f"{full_name}, not just the role(s) this was meant for."
                ),
                "detail": f"schema={schema} table={table} privileges={privileges_csv}",
                "suggested_action": (
                    "If this was intentional (e.g. a genuinely public reference table), leave it — "
                    "otherwise REVOKE the privilege from PUBLIC and GRANT it to a specific role instead."
                ),
                "schema_name": schema,
                "table_name": table,
            }
        )
    return findings


def find_rls_policy_without_enforcement_findings(rows: list[tuple]) -> list[dict]:
    """rows: (schema, table) for tables that have at least one row-level
    security policy defined via CREATE POLICY, but ROW LEVEL SECURITY was
    never turned on with ENABLE ROW LEVEL SECURITY. Postgres silently
    ignores policies on a table where RLS isn't enabled — every row stays
    fully visible, which is the opposite of what writing a policy usually
    signals the author intended."""
    findings = []
    for schema, table in rows:
        full_name = f"{schema}.{table}"
        findings.append(
            {
                "id": f"rls-policy-not-enforced-{schema}-{table}",
                "category": CATEGORY,
                "severity": "attention",
                "title": f"{full_name} has row-level security policies but RLS isn't enabled",
                "summary": (
                    f"{full_name} has one or more CREATE POLICY definitions, but without "
                    "ENABLE ROW LEVEL SECURITY those policies are never enforced — every role sees "
                    "every row, same as if no policy existed."
                ),
                "detail": f"schema={schema} table={table}",
                "suggested_action": f"Run ALTER TABLE {full_name} ENABLE ROW LEVEL SECURITY, if that was the intent.",
                "schema_name": schema,
                "table_name": table,
            }
        )
    return findings


def find_rls_enabled_without_policy_findings(rows: list[tuple]) -> list[dict]:
    """rows: (schema, table) for tables where RLS is enabled but no policy
    exists. With RLS on and zero policies, Postgres denies all rows to every
    non-owner, non-superuser role by default — a common "why does this
    table look empty to my application" trap right after enabling RLS but
    before writing the first policy."""
    findings = []
    for schema, table in rows:
        full_name = f"{schema}.{table}"
        findings.append(
            {
                "id": f"rls-enabled-no-policy-{schema}-{table}",
                "category": CATEGORY,
                "severity": "unknown",
                "title": f"{full_name} has RLS enabled with no policies",
                "summary": (
                    f"{full_name} has ROW LEVEL SECURITY enabled but no CREATE POLICY exists — "
                    "non-owner, non-superuser roles currently see zero rows. Confirm this is "
                    "intentional (a deny-by-default table awaiting policies) rather than a step "
                    "that was missed."
                ),
                "detail": f"schema={schema} table={table}",
                "suggested_action": "Add the intended CREATE POLICY statements, if rows should be visible to any role.",
                "schema_name": schema,
                "table_name": table,
            }
        )
    return findings


def find_security_definer_search_path_findings(rows: list[tuple]) -> list[dict]:
    """rows: (schema, function_name) for SECURITY DEFINER functions with no
    search_path pinned in their own proconfig. A SECURITY DEFINER function
    runs with its owner's privileges but the caller's search_path unless one
    is set explicitly — a caller who can create objects in an earlier schema
    on that search_path can shadow a table/function the definer relies on
    and have it executed with the owner's privileges (the classic
    search_path hijack, CVE-2018-1058's root cause)."""
    findings = []
    for schema, function_name in rows:
        full_name = f"{schema}.{function_name}"
        findings.append(
            {
                "id": f"security-definer-search-path-{schema}-{function_name}",
                "category": CATEGORY,
                "severity": "attention",
                "title": f"{full_name} is SECURITY DEFINER with no search_path pinned",
                "summary": (
                    f"{full_name} runs with its owner's privileges but resolves unqualified names "
                    "using whatever search_path the caller has — a caller who can create objects "
                    "earlier on that path can shadow a table or function the definer relies on."
                ),
                "detail": f"schema={schema} function={function_name}",
                "suggested_action": (
                    f"ALTER FUNCTION {full_name} SET search_path = '' (or an explicit, fully-qualified "
                    "path), or schema-qualify every reference inside the function body."
                ),
                # A function, not a table — schema_name still lets this
                # finding be narrowed by Advisor's schema filter; table_name
                # doesn't apply here so it's left unset.
                "schema_name": schema,
            }
        )
    return findings


def find_excess_superuser_findings(superuser_roles: list[str]) -> list[dict]:
    if len(superuser_roles) <= EXPECTED_SUPERUSER_COUNT:
        return []
    return [
        {
            "id": "excess-superusers",
            "category": CATEGORY,
            "severity": "unknown",
            "title": f"{len(superuser_roles)} roles have superuser privileges",
            "summary": (
                f"{', '.join(superuser_roles)} all have rolsuper=true. Superuser bypasses every "
                "permission check, including row-level security — worth confirming each of these "
                "roles genuinely needs it, rather than a narrower role (pg_monitor/pg_maintain for "
                "monitoring/maintenance tooling, for instance)."
            ),
            "detail": f"superuser_roles={superuser_roles}",
            "suggested_action": (
                "Review each superuser role and consider downgrading ones that only need monitoring "
                "or maintenance access to pg_monitor/pg_maintain membership instead."
            ),
        }
    ]


# --- Sprint 14: pg_hba.conf, password hashing, role expiry, TLS -----------------------

# Addresses that mean "this machine only". pg_hba_file_rules shows a CIDR as
# address + netmask (127.0.0.1 / 255.255.255.255), "all" as the word itself.
LOOPBACK_ADDRESSES = frozenset({"127.0.0.1", "::1", "localhost", "samehost"})
ANY_ADDRESS = frozenset({"0.0.0.0", "::"})
PASSWORD_METHODS = frozenset({"password", "md5", "scram-sha-256"})
HOST_TYPES = ("host", "hostssl", "hostnossl", "hostgssenc", "hostnogssenc")
MAX_LISTED_RULES = 8


def _hba_line(row: dict) -> str:
    """A pg_hba.conf line, rebuilt for display: type database user address method."""
    address = row.get("address") or ""
    if address and row.get("netmask"):
        address = f"{address}/{row['netmask']}"
    parts = [row.get("type") or "", ",".join(row.get("database") or []), ",".join(row.get("user_name") or [])]
    if address:
        parts.append(address)
    parts.append(row.get("auth_method") or "")
    return " ".join(part for part in parts if part)


def _hba_where(row: dict) -> str:
    return f"line {row.get('line_number')}" + (f" of {row['file_name']}" if row.get("file_name") else "")


def _is_loopback(row: dict) -> bool:
    return row.get("type") == "local" or (row.get("address") or "") in LOOPBACK_ADDRESSES


def _is_any_address(row: dict) -> bool:
    address = row.get("address") or ""
    if address == "all":
        return True
    return address in ANY_ADDRESS and row.get("netmask") in ("0.0.0.0", "::")


def _rule_list(rows: list[dict]) -> str:
    listed = "; ".join(f"{_hba_where(row)}: {_hba_line(row)}" for row in rows[:MAX_LISTED_RULES])
    return listed + (" …" if len(rows) > MAX_LISTED_RULES else "")


def _rules(count: int) -> str:
    return f"{count} rule{'s' if count != 1 else ''}"


def _hba_finding(finding_id: str, severity: str, title: str, summary: str, rows: list[dict], action: str) -> dict:
    return {
        "id": finding_id,
        "category": CATEGORY,
        "severity": severity,
        "title": title,
        "summary": summary,
        "detail": f"rules={_rule_list(rows)}",
        "suggested_action": action,
    }


def find_hba_findings(rows: list[dict] | None, ssl_enabled: bool) -> list[dict]:
    """rows: pg_hba_file_rules as dicts (line_number, type, database,
    user_name, address, netmask, auth_method, error, file_name), or None
    when the monitoring role may not read them — then one informational
    finding says how to allow it, since these are among the first checks a
    security review asks for. One finding per kind of problem, listing the
    lines, so editing pg_hba.conf doesn't churn finding ids.

    Severity is critical only for a trust or cleartext-password rule reachable
    from the network: the one case in this module where a stranger can get
    in today."""
    if rows is None:
        return [
            {
                "id": "hba-rules-not-readable",
                "category": CATEGORY,
                "severity": "info",
                "title": "pg_hba.conf rules can't be checked with this connection's role",
                "summary": (
                    "Who may connect from where, and how they prove who they are, lives in pg_hba.conf. "
                    "Only superusers can read it by default, so DbButler can't check it for trust rules, "
                    "open-to-anywhere password rules or md5."
                ),
                "detail": "pg_hba_file_rules=not_readable",
                "suggested_action": (
                    "As a superuser: GRANT SELECT ON pg_hba_file_rules TO <monitoring role>; "
                    "GRANT EXECUTE ON FUNCTION pg_hba_file_rules() TO <monitoring role>;"
                ),
            }
        ]

    findings = []
    usable = [row for row in rows if not row.get("error")]
    errors = [row for row in rows if row.get("error")]

    trust = [row for row in usable if row.get("auth_method") == "trust"]
    trust_network = [row for row in trust if not _is_loopback(row)]
    trust_local = [row for row in trust if _is_loopback(row)]
    if trust_network:
        findings.append(
            _hba_finding(
                "hba-trust-network",
                "critical",
                f"pg_hba.conf lets clients on the network connect without a password ({_rules(len(trust_network))})",
                "A trust rule accepts any connection matching it as whatever user it asks to be: no password, "
                "no certificate. From the network, that's anyone who can reach the port.",
                trust_network,
                "Change these lines to scram-sha-256 (or cert), narrow the address to the hosts that need it, "
                "and reload: SELECT pg_reload_conf();",
            )
        )
    if trust_local:
        findings.append(
            _hba_finding(
                "hba-trust-local",
                "attention",
                f"pg_hba.conf trusts local connections without a password ({_rules(len(trust_local))})",
                "Any program or user on the database server itself can connect as any database user, "
                "superusers included. Common in containers and fresh installs, but a risk on a shared host.",
                trust_local,
                "Use peer for local socket connections (the OS user must match the database user) or "
                "scram-sha-256, then SELECT pg_reload_conf();",
            )
        )

    open_password = [
        row
        for row in usable
        if row.get("type") in HOST_TYPES and row.get("auth_method") in PASSWORD_METHODS and _is_any_address(row)
    ]
    if open_password:
        findings.append(
            _hba_finding(
                "hba-open-to-any-address",
                "attention",
                "pg_hba.conf accepts password logins from any address",
                "These rules accept a password login from anywhere that can reach the port, so the only "
                "protection is the password and the firewall. Rules limited to the application's and admins' "
                "networks take away most of the attack surface.",
                open_password,
                "Replace 0.0.0.0/0, ::/0 and 'all' with the networks that really connect, then reload.",
            )
        )

    md5 = [row for row in usable if row.get("auth_method") == "md5"]
    if md5:
        findings.append(
            _hba_finding(
                "hba-md5",
                "attention",
                f"pg_hba.conf still uses md5 authentication ({_rules(len(md5))})",
                "md5 password authentication is deprecated (PostgreSQL 18 warns about it) and weaker than "
                "scram-sha-256: a stolen md5 hash is enough to log in.",
                md5,
                "Set password_encryption = scram-sha-256, have each user set their password again, then change "
                "these lines to scram-sha-256 and reload.",
            )
        )

    cleartext = [row for row in usable if row.get("auth_method") == "password" and row.get("type") != "hostssl"]
    if cleartext:
        findings.append(
            _hba_finding(
                "hba-cleartext-password",
                "critical" if any(not _is_loopback(row) for row in cleartext) else "attention",
                "pg_hba.conf sends passwords in clear text",
                "The 'password' method sends the password itself, unencrypted unless the connection uses TLS, "
                "and these rules don't require TLS.",
                cleartext,
                "Use scram-sha-256 instead of password, then reload.",
            )
        )

    if ssl_enabled:
        no_tls = [
            row
            for row in usable
            if row.get("type") in ("host", "hostnossl")
            and row.get("auth_method") not in ("reject", "trust")
            and not _is_loopback(row)
        ]
        if no_tls:
            findings.append(
                _hba_finding(
                    "hba-allows-non-tls",
                    "attention",
                    "pg_hba.conf allows network connections without TLS",
                    "TLS is on, but 'host' rules accept unencrypted connections too, so a client that doesn't ask "
                    "for TLS sends its queries and results in clear text.",
                    no_tls,
                    "Change these lines from host to hostssl, then reload.",
                )
            )

    if errors:
        findings.append(
            {
                "id": "hba-file-errors",
                "category": CATEGORY,
                "severity": "attention",
                "title": f"pg_hba.conf has {len(errors)} line{'s' if len(errors) != 1 else ''} the server can't parse",
                "summary": (
                    "The file on disk has errors, so the next reload is refused and the server keeps using the "
                    "rules it loaded before: whatever was changed doesn't take effect."
                ),
                "detail": "errors=" + "; ".join(f"{_hba_where(row)}: {row['error']}" for row in errors[:MAX_LISTED_RULES]),
                "suggested_action": "Fix the lines listed, then SELECT pg_reload_conf();",
            }
        )
    return findings


def find_password_encryption_findings(password_encryption: str, md5_roles: list[str] | None) -> list[dict]:
    """password_encryption: the setting. md5_roles: login roles whose stored
    password is an md5 hash (from pg_authid, which only a superuser can
    read; None when not readable). Only role names are read, never a hash."""
    findings = []
    if password_encryption == "md5":
        findings.append(
            {
                "id": "password-encryption-md5",
                "category": CATEGORY,
                "severity": "attention",
                "title": "New passwords are stored as md5 hashes",
                "summary": (
                    "password_encryption is md5, so every password set from now on is stored with the "
                    "deprecated md5 scheme instead of scram-sha-256."
                ),
                "detail": "password_encryption=md5",
                "suggested_action": "ALTER SYSTEM SET password_encryption = 'scram-sha-256'; SELECT pg_reload_conf();",
            }
        )
    if md5_roles:
        count = len(md5_roles)
        findings.append(
            {
                "id": "md5-role-passwords",
                "category": CATEGORY,
                "severity": "attention",
                "title": f"{count} login role{'s still have' if count != 1 else ' still has'} an md5 password",
                "summary": (
                    f"{', '.join(md5_roles[:10])}{' …' if count > 10 else ''}: the stored password is an md5 "
                    "hash, which is enough to log in with if it leaks. A scram-sha-256 verifier isn't."
                ),
                "detail": f"md5_roles={count}",
                "suggested_action": (
                    "With password_encryption = scram-sha-256, have each role set its password again "
                    "(\\password in psql, or ALTER ROLE ... PASSWORD)."
                ),
            }
        )
    return findings


def find_role_expiry_findings(roles_without_expiry: list[str]) -> list[dict]:
    """Login roles with a password and no VALID UNTIL. Often fine for
    application roles rotated another way, so only a notice."""
    if not roles_without_expiry:
        return []
    count = len(roles_without_expiry)
    return [
        {
            "id": "login-roles-no-expiry",
            "category": CATEGORY,
            "severity": "info",
            "title": f"{count} login role{'s have' if count != 1 else ' has'} a password that never expires",
            "summary": (
                f"{', '.join(roles_without_expiry[:10])}{' …' if count > 10 else ''} have no VALID UNTIL. If "
                "your policy asks for password rotation, an expiry date makes PostgreSQL enforce it."
            ),
            "detail": f"roles_without_expiry={count}",
            "suggested_action": "ALTER ROLE <name> VALID UNTIL '<date>'; for roles that should rotate their password.",
        }
    ]


def find_non_tls_session_findings(ssl_enabled: bool, plain_sessions: int, sample_addresses: list[str]) -> list[dict]:
    """Client sessions from another machine that aren't using TLS while the
    server offers it. plain_sessions counts what this role can see."""
    if not ssl_enabled or plain_sessions == 0:
        return []
    return [
        {
            "id": "non-tls-sessions",
            "category": CATEGORY,
            "severity": "attention",
            "title": f"{plain_sessions} client session{'s are' if plain_sessions != 1 else ' is'} connected without TLS",
            "summary": (
                "These sessions come from other machines but didn't ask for TLS, so their queries, results and "
                f"login exchange cross the network unencrypted (from {', '.join(sample_addresses[:5])})."
            ),
            "detail": f"plain_sessions={plain_sessions}",
            "suggested_action": (
                "Set sslmode=require (or verify-full) in those clients' connection settings, and change their "
                "pg_hba.conf lines from host to hostssl so the server insists on it."
            ),
        }
    ]
