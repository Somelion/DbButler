"""Session timeout suggestions from the lock history (Sprint 12).

A DBA sets idle_in_transaction_session_timeout, statement_timeout and
lock_timeout after seeing what goes wrong without them. This reads the
same history: the Time Machine's lock snapshots (lock_snapshots.sessions)
and the live cycle's idle-in-transaction findings, both from the store,
and suggests only what that history shows a need for:

- idle_in_transaction_session_timeout: a session idle in an open
  transaction was at the head of a lock chain, or idle-in-transaction
  findings opened this week;
- statement_timeout, per role: a role's query ran for minutes while others
  queued behind it;
- lock_timeout, per role: a role's statement waited for a lock while
  others queued behind *it* (the DDL-in-a-busy-table pattern: an ALTER
  waiting for one long transaction blocks every query after it).

Settings already in place are respected: per role and per database from
pg_db_role_setting, server-wide from pg_file_settings when DbButler's role
may read it (superuser or pg_read_all_settings), since DbButler's own
session runs with its own timeouts and can't see the server's from
current_setting(). Pure functions; the SQL is in routers/config_advisor.py.
"""

from app.sql_ident import quote_ident
from app.time_machine import root_blockers

HISTORY_DAYS = 7
CATEGORY = "configuration advisor"

IDLE_MIN_SECONDS = 60
LONG_QUERY_MIN_SECONDS = 300
LOCK_QUEUE_MIN_WAIT_SECONDS = 5
LONG_LOCK_WAIT_SECONDS = 120
MAX_ROLES = 5

SUGGESTED = {
    "idle_in_transaction_session_timeout": "5min",
    "statement_timeout": "5min",
    "lock_timeout": "5s",
}
# ALTER SYSTEM, when no role is known: a little more lenient.
SUGGESTED_SERVER_IDLE_TIMEOUT = "10min"

_IDLE_STATES = ("idle in transaction", "idle in transaction (aborted)")


def parse_setconfig(setconfig) -> dict[str, str]:
    """pg_db_role_setting.setconfig ['statement_timeout=5min', …] as a dict."""
    out = {}
    for item in setconfig or []:
        name, _, value = item.partition("=")
        out[name] = value
    return out


def is_enabled(value: str | None) -> bool:
    """A timeout setting that actually limits something (not unset, not 0)."""
    if value is None:
        return False
    stripped = value.strip().lower()
    return stripped not in ("", "0", "0ms", "0s", "0min")


class History:
    """What the lock snapshots say, per role."""

    def __init__(self):
        self.idle_blockers: dict[str, int] = {}  # role -> longest idle seconds at the head of a chain
        self.long_queries: dict[str, int] = {}  # role -> longest query seconds at the head of a chain
        self.lock_queuers: dict[str, int] = {}  # role -> longest wait while others queued behind it

    @staticmethod
    def _bump(target: dict[str, int], role: str | None, seconds) -> None:
        if role:
            target[role] = max(target.get(role, 0), int(seconds or 0))


def read_history(snapshots: list[list[dict]], own_application: str | None = None) -> History:
    """snapshots: each lock snapshot's `sessions` list (app/time_machine.py
    build_lock_snapshot shape). DbButler's own sessions are ignored."""
    history = History()
    for sessions in snapshots:
        sessions = [s for s in sessions if s.get("application_name") != own_application or own_application is None]
        roots = set(root_blockers(sessions))
        blocking = {pid for s in sessions for pid in s.get("blocked_by") or []}
        for s in sessions:
            role = s.get("usename")
            if s["pid"] in roots:
                if s.get("state") in _IDLE_STATES and (s.get("state_seconds") or 0) >= IDLE_MIN_SECONDS:
                    History._bump(history.idle_blockers, role, s.get("state_seconds"))
                elif s.get("state") == "active" and (s.get("query_seconds") or 0) >= LONG_QUERY_MIN_SECONDS:
                    History._bump(history.long_queries, role, s.get("query_seconds"))
            waited = s.get("wait_seconds") or 0
            if s.get("blocked_by") and (
                (s["pid"] in blocking and waited >= LOCK_QUEUE_MIN_WAIT_SECONDS) or waited >= LONG_LOCK_WAIT_SECONDS
            ):
                History._bump(history.lock_queuers, role, waited)
    return history


def _needs(
    setting: str,
    role: str,
    role_settings: dict[str, dict[str, str]],
    db_settings: dict[str, str],
    server_settings: dict[str, str] | None,
) -> bool:
    if is_enabled((role_settings.get(role) or {}).get(setting)):
        return False
    if is_enabled(db_settings.get(setting)):
        return False
    return not (server_settings is not None and is_enabled(server_settings.get(setting)))


def _minutes(seconds: int) -> str:
    return f"{seconds // 60} min" if seconds >= 120 else f"{seconds}s"


def _role_ddl(setting: str, roles: list[str]) -> str:
    return "\n".join(f"ALTER ROLE {quote_ident(role)} SET {setting} = '{SUGGESTED[setting]}';" for role in roles)


def _top_roles(observed: dict[str, int], setting: str, role_settings, db_settings, server_settings) -> list[str]:
    roles = [r for r in observed if _needs(setting, r, role_settings, db_settings, server_settings)]
    roles.sort(key=lambda r: observed[r], reverse=True)
    return roles[:MAX_ROLES]


def find_session_policy_findings(
    history: History,
    idle_tx_findings: int,
    role_settings: dict[str, dict[str, str]],
    db_settings: dict[str, str],
    server_settings: dict[str, str] | None,
) -> list[dict]:
    """Configuration Advisor findings (ids policy-…). role_settings: role ->
    its own settings (this database or all databases); db_settings: this
    database's settings for every role; server_settings: pg_file_settings
    values, or None when DbButler may not read them."""
    findings = []
    unknown_server = (
        " (DbButler can't read the server's configuration files, so check postgresql.conf too)"
        if server_settings is None
        else ""
    )

    setting = "idle_in_transaction_session_timeout"
    roles = _top_roles(history.idle_blockers, setting, role_settings, db_settings, server_settings)
    server_wide = not history.idle_blockers and idle_tx_findings > 0 and _needs(
        setting, "", {}, db_settings, server_settings
    )
    if roles or server_wide:
        if roles:
            seen = ", ".join(f"{r} (up to {_minutes(history.idle_blockers[r])})" for r in roles)
            evidence = f"In the last {HISTORY_DAYS} days, sessions of {seen} sat idle in an open transaction while others waited for their locks."
            ddl = _role_ddl(setting, roles)
        else:
            evidence = (
                f"In the last {HISTORY_DAYS} days DbButler saw {idle_tx_findings} session(s) left idle in an open "
                "transaction."
            )
            ddl = f"ALTER SYSTEM SET {setting} = '{SUGGESTED_SERVER_IDLE_TIMEOUT}';\nSELECT pg_reload_conf();"
        findings.append(
            {
                "id": "policy-idle-in-transaction-timeout",
                "category": CATEGORY,
                "severity": "attention",
                "title": "Set idle_in_transaction_session_timeout",
                "summary": (
                    f"{evidence} An open transaction keeps its locks and holds back VACUUM until the application "
                    f"finishes it, and nothing currently ends one that was forgotten{unknown_server}."
                ),
                "detail": f"roles={','.join(roles) or '-'} idle_tx_findings={idle_tx_findings} history_days={HISTORY_DAYS}",
                "suggested_action": (
                    "Apply the statement below. A session idle in a transaction longer than that is ended (its work "
                    "rolled back), so fix the code path that leaves transactions open too. Role settings apply "
                    "to new sessions."
                ),
                "recommended_ddl": ddl,
            }
        )

    setting = "statement_timeout"
    roles = _top_roles(history.long_queries, setting, role_settings, db_settings, server_settings)
    if roles:
        seen = ", ".join(f"{r} (up to {_minutes(history.long_queries[r])})" for r in roles)
        findings.append(
            {
                "id": "policy-statement-timeout",
                "category": CATEGORY,
                "severity": "attention",
                "title": "Set statement_timeout for the roles whose queries blocked others",
                "summary": (
                    f"In the last {HISTORY_DAYS} days, queries of {seen} kept running while other sessions "
                    f"queued behind their locks, and these roles have no statement_timeout{unknown_server}."
                ),
                "detail": f"roles={','.join(roles)} history_days={HISTORY_DAYS}",
                "suggested_action": (
                    f"Pick a value above each role's longest legitimate query ({SUGGESTED[setting]} below is a "
                    "start), and leave roles that run long reports or batch jobs out. A query over the limit is "
                    "cancelled with an error the application sees."
                ),
                "recommended_ddl": _role_ddl(setting, roles),
            }
        )

    setting = "lock_timeout"
    roles = _top_roles(history.lock_queuers, setting, role_settings, db_settings, server_settings)
    if roles:
        seen = ", ".join(f"{r} (waited up to {_minutes(history.lock_queuers[r])})" for r in roles)
        findings.append(
            {
                "id": "policy-lock-timeout",
                "category": CATEGORY,
                "severity": "attention",
                "title": "Set lock_timeout for the roles that queued others behind a lock wait",
                "summary": (
                    f"In the last {HISTORY_DAYS} days, statements of {seen} waited for a lock while other sessions "
                    "queued behind them. Typical: an ALTER TABLE or other DDL waits for one long transaction, and "
                    "every query on that table after it waits for the ALTER."
                ),
                "detail": f"roles={','.join(roles)} history_days={HISTORY_DAYS}",
                "suggested_action": (
                    "With lock_timeout the waiting statement gives up after a few seconds instead of stalling "
                    "everyone behind it; retry it later. Most useful for the roles that run migrations."
                ),
                "recommended_ddl": _role_ddl(setting, roles),
            }
        )
    return findings
