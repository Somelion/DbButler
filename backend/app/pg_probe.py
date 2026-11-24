import re

from app.target_conn import open_target_connection

# The backend runs inside its own container — pointing it at "localhost" hits
# that container, not the host machine. A very common first-connection trip-up.
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _format_uptime(seconds: int) -> str:
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    parts = []
    if days:
        parts.append(f"{days}d")
    parts.append(f"{hours}h")
    parts.append(f"{minutes}m")
    return " ".join(parts)


# What the login role can do. rolsuper: a superuser bypasses every
# permission check, so a leaked DbButler password would be a full takeover —
# the Connections screen warns about it (Sprint 9). pg_monitor (PostgreSQL
# 10+) is the built-in role that can read every statistics view, which is
# all monitoring needs. pg_has_role(..., 'USAGE') counts membership through
# other roles too, and is true for a superuser.
ROLE_PRIVILEGES_QUERY = """
    SELECT r.rolsuper, pg_has_role(current_user, 'pg_monitor', 'USAGE')
    FROM pg_roles r
    WHERE r.rolname = current_user
"""


def fetch_role_privileges(cur) -> tuple[bool | None, bool | None]:
    """(is_superuser, has_pg_monitor); (None, None) when it can't be read,
    e.g. a server older than PostgreSQL 10 without the pg_monitor role."""
    try:
        cur.execute(ROLE_PRIVILEGES_QUERY)
        row = cur.fetchone()
    except Exception:  # noqa: BLE001 — an informational check never fails the test
        cur.connection.rollback()
        return None, None
    if row is None:
        return None, None
    return bool(row[0]), bool(row[1])


def test_connection(host: str, port: int, dbname: str, username: str, password: str, sslmode: str) -> dict:
    """Connects to a target Postgres and reports its version, uptime and
    what the login role may do (is_superuser / has_pg_monitor).

    Never raises — callers get {"ok": False, "message": ...} on any failure
    (bad credentials, unreachable host, timeout).
    """
    try:
        with open_target_connection(host, port, dbname, username, password, sslmode) as conn, conn.cursor() as cur:
            cur.execute("SELECT version(), extract(epoch from (now() - pg_postmaster_start_time()))::bigint")
            version_string, uptime_seconds = cur.fetchone()
            is_superuser, has_pg_monitor = fetch_role_privileges(cur)
    except Exception as exc:
        message = str(exc)
        if host.strip().lower() in LOOPBACK_HOSTS:
            message += (
                ' PostgreDba runs inside its own Docker container, so "localhost"/"127.0.0.1" '
                "points at that container, not your machine — try host.docker.internal instead "
                "if the database is on this machine."
            )
        return {"ok": False, "message": message}

    match = re.search(r"PostgreSQL (\S+)", version_string)
    pg_version = match.group(1) if match else version_string
    uptime_seconds = int(uptime_seconds)
    return {
        "ok": True,
        "pg_version": pg_version,
        "uptime_seconds": uptime_seconds,
        "uptime_human": _format_uptime(uptime_seconds),
        "message": None,
        "is_superuser": is_superuser,
        "has_pg_monitor": has_pg_monitor,
    }
