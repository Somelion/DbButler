"""The Users screen (Sprint 16): admin only. Create users, change roles,
disable users and reset passwords. There's no delete: a disabled user can't
log in, and their name stays readable in the audit log."""

import uuid

import psycopg
from fastapi import APIRouter, HTTPException

from app.auth import current_actor, requires_role
from app.db.store import store_conn
from app.logging_setup import audit
from app.schemas import PasswordReset, UserCreate, UserOut, UsersResponse, UserUpdate
from app.users import (
    USER_COLUMNS,
    count_active_admins,
    end_user_sessions,
    hash_password,
    insert_user,
    password_problem,
    user_row_to_dict,
)

router = APIRouter(prefix="/api/users", tags=["users"])


def _get_user(cur, user_id: uuid.UUID) -> dict:
    cur.execute(f"SELECT {USER_COLUMNS} FROM users WHERE id = %s", (user_id,))
    row = cur.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="No such user.")
    return user_row_to_dict(row)


@router.get("", response_model=UsersResponse)
@requires_role("admin")
def list_users():
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(f"SELECT {USER_COLUMNS} FROM users ORDER BY lower(username)")
        return UsersResponse(users=[UserOut(**user_row_to_dict(row)) for row in cur.fetchall()])


@router.post("", response_model=UserOut, status_code=201)
@requires_role("admin")
def create_user(payload: UserCreate):
    problem = password_problem(payload.password, payload.username)
    if problem:
        raise HTTPException(status_code=422, detail=problem)
    try:
        with store_conn() as conn, conn.cursor() as cur:
            user = insert_user(
                cur, payload.username, payload.role, payload.password, payload.display_name, must_change=True
            )
            conn.commit()
    except psycopg.errors.UniqueViolation as exc:
        raise HTTPException(status_code=409, detail="A user with this name already exists.") from exc
    audit("create user", None, f"{user['username']} ({user['role']})")
    return UserOut(**user)


@router.patch("/{user_id}", response_model=UserOut)
@requires_role("admin")
def update_user(user_id: uuid.UUID, payload: UserUpdate):
    me = current_actor()
    with store_conn() as conn, conn.cursor() as cur:
        user = _get_user(cur, user_id)
        demotes = payload.role is not None and payload.role != "admin" and user["role"] == "admin"
        disables = payload.disabled is True and not user["disabled"]
        if (demotes or disables) and user["role"] == "admin" and count_active_admins(cur, excluding=user_id) == 0:
            raise HTTPException(
                status_code=409, detail="This is the last active admin. Make someone else an admin first."
            )
        if disables and me is not None and me.user_id == user_id:
            raise HTTPException(status_code=409, detail="You can't disable your own account.")
        changes = []
        if payload.display_name is not None and payload.display_name != user["display_name"]:
            changes.append("display name")
        if payload.role is not None and payload.role != user["role"]:
            changes.append(f"role {user['role']} → {payload.role}")
        if payload.disabled is not None and payload.disabled != user["disabled"]:
            changes.append("disabled" if payload.disabled else "enabled")
        cur.execute(
            f"""
            UPDATE users SET
                display_name = COALESCE(%s, display_name),
                role = COALESCE(%s, role),
                disabled = COALESCE(%s, disabled),
                updated_at = now()
            WHERE id = %s
            RETURNING {USER_COLUMNS}
            """,
            (payload.display_name, payload.role, payload.disabled, user_id),
        )
        updated = user_row_to_dict(cur.fetchone())
        if disables or (payload.role is not None and payload.role != user["role"]):
            # A new role takes effect at once: their sessions end and they log
            # in again with the new rights (or not at all, if disabled).
            end_user_sessions(cur, user_id)
        conn.commit()
    if changes:
        audit("change user", None, f"{updated['username']}: {', '.join(changes)}")
    return UserOut(**updated)


@router.post("/{user_id}/reset-password", response_model=UserOut)
@requires_role("admin")
def reset_password(user_id: uuid.UUID, payload: PasswordReset):
    """Sets a one-time password: the user must change it at their next
    login, and every session they have now ends."""
    with store_conn() as conn, conn.cursor() as cur:
        user = _get_user(cur, user_id)
        problem = password_problem(payload.password, user["username"])
        if problem:
            raise HTTPException(status_code=422, detail=problem)
        cur.execute(
            f"UPDATE users SET password_hash = %s, must_change_password = true, updated_at = now() "
            f"WHERE id = %s RETURNING {USER_COLUMNS}",
            (hash_password(payload.password), user_id),
        )
        updated = user_row_to_dict(cur.fetchone())
        end_user_sessions(cur, user_id)
        conn.commit()
    audit("reset password", None, updated["username"])
    return UserOut(**updated)
