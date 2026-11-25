"""Local users, passwords and login sessions (Sprint 16, migration 015).

No SSO and no new dependency: passwords are hashed with the stdlib's
hashlib.scrypt, and a session is a random cookie value of which only a
SHA-256 is stored. routers/auth.py logs people in and out, routers/users.py
lets an admin manage users, and app/auth.py checks every API request.
"""

import base64
import hashlib
import hmac
import logging
import secrets
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

import psycopg

from app.config import settings
from app.db.store import store_conn

logger = logging.getLogger(__name__)

ROLES = ("viewer", "dba", "admin")
ROLE_RANK = {"viewer": 1, "dba": 2, "admin": 3}

MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 256

# scrypt cost: n=2^15, r=8, p=1 uses 32 MB and takes ~50-100 ms, the
# interactive-login setting from the scrypt paper. Stored with each hash so
# it can be raised later without breaking existing passwords.
SCRYPT_N = 2**15
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
SCRYPT_MAXMEM = 64 * 1024 * 1024

# Last-seen time is written at most this often per session, not on every
# request (a screen fires several requests at once).
LAST_SEEN_WRITE_INTERVAL = timedelta(seconds=60)

# Login throttling, per username: after this many failures in a row the
# username is locked for LOCKOUT_SECONDS. In memory, so a backend restart
# clears it; it's a brake on guessing, not an account state.
MAX_FAILED_LOGINS = 5
LOCKOUT_SECONDS = 300


@dataclass(frozen=True)
class Actor:
    """Who a request (or an audit line) is from.
    kind: user | api-token | system."""

    username: str
    role: str
    kind: str = "user"
    user_id: uuid.UUID | None = None
    must_change_password: bool = False

    def can(self, role: str) -> bool:
        return ROLE_RANK.get(self.role, 0) >= ROLE_RANK[role]


API_TOKEN_ACTOR = Actor(username="api-token", role="admin", kind="api-token")
SYSTEM_ACTOR = Actor(username="system", role="admin", kind="system")


# --- Passwords ----------------------------------------------------------------


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def hash_password(password: str, *, n: int = SCRYPT_N, r: int = SCRYPT_R, p: int = SCRYPT_P) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=n, r=r, p=p, maxmem=SCRYPT_MAXMEM, dklen=SCRYPT_DKLEN
    )
    return f"scrypt${n}${r}${p}${_b64(salt)}${_b64(digest)}"


# Compared against when the username doesn't exist, so a login for an
# unknown user takes as long as one with a wrong password.
_DUMMY_HASH = None


def verify_password(password: str, stored: str | None) -> bool:
    global _DUMMY_HASH
    if not stored:
        if _DUMMY_HASH is None:
            _DUMMY_HASH = hash_password(secrets.token_hex(8))
        stored, password = _DUMMY_HASH, password + "\x00never"
    try:
        scheme, n, r, p, salt, expected = stored.split("$")
        if scheme != "scrypt":
            return False
        digest = hashlib.scrypt(
            password.encode("utf-8"),
            salt=base64.b64decode(salt),
            n=int(n),
            r=int(r),
            p=int(p),
            maxmem=SCRYPT_MAXMEM,
            dklen=len(base64.b64decode(expected)),
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest, base64.b64decode(expected))


def password_problem(password: str, username: str | None = None) -> str | None:
    """Why a new password isn't accepted, or None. Length is what matters
    (NIST 800-63B): no composition rules, just long and not the username."""
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"Use at least {MIN_PASSWORD_LENGTH} characters."
    if len(password) > MAX_PASSWORD_LENGTH:
        return f"Use at most {MAX_PASSWORD_LENGTH} characters."
    if username and password.strip().lower() == username.strip().lower():
        return "The password can't be the username."
    if len(set(password)) < 4:
        return "This password is too easy to guess."
    return None


# --- Users --------------------------------------------------------------------

USER_COLUMNS = (
    "id, username, display_name, role, disabled, must_change_password, created_at, updated_at, last_login_at"
)


def user_row_to_dict(row) -> dict:
    keys = [c.strip() for c in USER_COLUMNS.split(",")]
    return dict(zip(keys, row, strict=True))


def count_users(cur) -> int:
    cur.execute("SELECT count(*) FROM users")
    return cur.fetchone()[0]


def count_active_admins(cur, excluding: uuid.UUID | None = None) -> int:
    cur.execute(
        "SELECT count(*) FROM users WHERE role = 'admin' AND NOT disabled AND (%s::uuid IS NULL OR id <> %s)",
        (excluding, excluding),
    )
    return cur.fetchone()[0]


def insert_user(
    cur, username: str, role: str, password: str, display_name: str | None = None, must_change: bool = False
) -> dict:
    cur.execute(
        f"""
        INSERT INTO users (username, display_name, role, password_hash, must_change_password)
        VALUES (%s, %s, %s, %s, %s)
        RETURNING {USER_COLUMNS}
        """,
        (username.strip(), display_name, role, hash_password(password), must_change),
    )
    return user_row_to_dict(cur.fetchone())


def find_user_for_login(cur, username: str):
    cur.execute(
        "SELECT id, username, role, password_hash, disabled, must_change_password FROM users "
        "WHERE lower(username) = lower(%s)",
        (username.strip(),),
    )
    return cur.fetchone()


DEFAULT_ADMIN_USERNAME = "admin"
DEFAULT_ADMIN_PASSWORD = "admin"


def bootstrap_admin() -> None:
    """The first admin, once: only while the users table is still empty.

    - With APP_ADMIN_USERNAME / APP_ADMIN_PASSWORD set, that user (the
      password must pass the usual rules).
    - Otherwise the default admin / admin (product decision, 2026-11-25).
      Changing its password is the user's choice: Change password in the
      navigation rail or on the Users screen.

    After that these do nothing; passwords are changed in the app."""
    username, password = settings.admin_username.strip(), settings.admin_password
    try:
        with store_conn() as conn, conn.cursor() as cur:
            if count_users(cur) > 0:
                return
            if username and password:
                problem = password_problem(password, username)
                if problem is None:
                    insert_user(cur, username, "admin", password, must_change=False)
                    conn.commit()
                    logger.info("created the first admin user %r from APP_ADMIN_USERNAME", username)
                    return
                # Never leave an install nobody can log in to.
                logger.error("APP_ADMIN_PASSWORD isn't accepted (%s) — creating admin / admin instead", problem)
            insert_user(cur, DEFAULT_ADMIN_USERNAME, "admin", DEFAULT_ADMIN_PASSWORD, must_change=False)
            conn.commit()
    except psycopg.errors.UniqueViolation:
        return  # another request created it at the same moment
    logger.warning(
        "created the default admin user (admin / admin). Change its password under Users or Change "
        "password if others can reach this DbButler."
    )


def ensure_admin_exists() -> None:
    """Called by the login screen's status check as well as at startup, so
    an empty users table (a store restored or emptied while the backend
    ran) still ends at the login with admin / admin, never at a dead end."""
    with store_conn() as conn, conn.cursor() as cur:
        empty = count_users(cur) == 0
    if empty:
        bootstrap_admin()


# --- Sessions -----------------------------------------------------------------


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8", "surrogateescape")).hexdigest()


def create_session(cur, user_id: uuid.UUID) -> str:
    token = secrets.token_urlsafe(32)
    cur.execute(
        "INSERT INTO user_sessions (token_hash, user_id, expires_at) "
        "VALUES (%s, %s, now() + (%s * interval '1 hour'))",
        (_token_hash(token), user_id, settings.session_max_hours),
    )
    cur.execute("UPDATE users SET last_login_at = now() WHERE id = %s", (user_id,))
    return token


def session_is_live(last_seen_at: datetime, expires_at: datetime, now: datetime) -> bool:
    idle_limit = timedelta(minutes=settings.session_idle_minutes)
    return now < expires_at and now - last_seen_at < idle_limit


def actor_for_session(token: str) -> Actor | None:
    """The user behind a session cookie, or None when the session is
    unknown, idle too long, expired, or its user is disabled. Refreshes
    last_seen_at (at most once a minute)."""
    if not token or len(token) > 200:
        return None
    token_hash = _token_hash(token)
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT s.last_seen_at, s.expires_at, u.id, u.username, u.role, u.disabled, u.must_change_password,
                   now()
            FROM user_sessions s JOIN users u ON u.id = s.user_id
            WHERE s.token_hash = %s
            """,
            (token_hash,),
        )
        row = cur.fetchone()
        if row is None:
            return None
        last_seen_at, expires_at, user_id, username, role, disabled, must_change, now = row
        if disabled or not session_is_live(last_seen_at, expires_at, now):
            cur.execute("DELETE FROM user_sessions WHERE token_hash = %s", (token_hash,))
            conn.commit()
            return None
        if now - last_seen_at >= LAST_SEEN_WRITE_INTERVAL:
            cur.execute("UPDATE user_sessions SET last_seen_at = now() WHERE token_hash = %s", (token_hash,))
            conn.commit()
    return Actor(username=username, role=role, user_id=user_id, must_change_password=must_change)


def end_session(token: str) -> None:
    if not token:
        return
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM user_sessions WHERE token_hash = %s", (_token_hash(token),))
        conn.commit()


def end_user_sessions(cur, user_id: uuid.UUID, keep_token: str | None = None) -> None:
    cur.execute(
        "DELETE FROM user_sessions WHERE user_id = %s AND token_hash <> %s",
        (user_id, _token_hash(keep_token) if keep_token else ""),
    )


# --- Login throttling ---------------------------------------------------------

_failures: dict[str, tuple[int, float]] = {}
_failures_lock = threading.Lock()


def login_locked_for(username: str, now: float | None = None) -> int:
    """Seconds left on a lockout for this username, 0 if none."""
    now = time.monotonic() if now is None else now
    with _failures_lock:
        count, locked_until = _failures.get(username.strip().lower(), (0, 0.0))
    return max(0, int(locked_until - now + 0.999)) if count >= MAX_FAILED_LOGINS else 0


def record_login_failure(username: str, now: float | None = None) -> None:
    now = time.monotonic() if now is None else now
    key = username.strip().lower()
    with _failures_lock:
        count, locked_until = _failures.get(key, (0, 0.0))
        if count >= MAX_FAILED_LOGINS and now >= locked_until:
            count = 0  # the lockout ran out: start counting again
        count += 1
        _failures[key] = (count, now + LOCKOUT_SECONDS if count >= MAX_FAILED_LOGINS else 0.0)
        if len(_failures) > 10_000:  # unbounded usernames from a guesser: forget the oldest
            _failures.pop(next(iter(_failures)))


def clear_login_failures(username: str) -> None:
    with _failures_lock:
        _failures.pop(username.strip().lower(), None)
