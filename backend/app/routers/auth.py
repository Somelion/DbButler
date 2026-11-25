"""Login, logout, the one-time setup and password change (Sprint 16).

These routes can't sit behind require_auth (you aren't logged in yet), so
each checks what it needs itself. Every POST here still needs the
X-DbButler-Request header, so another site can't log a browser in or out.
"""

import secrets

import psycopg
from fastapi import APIRouter, HTTPException, Request, Response, status
from fastapi.concurrency import run_in_threadpool

from app.auth import CSRF_HEADER, SESSION_COOKIE, authenticate, set_current_actor
from app.config import settings
from app.db.store import store_conn
from app.logging_setup import audit
from app.schemas import (
    AuthStatus,
    CurrentUserOut,
    LoginRequest,
    PasswordChangeRequest,
    SetupRequest,
)
from app.users import (
    DEFAULT_ADMIN_USERNAME,
    Actor,
    actor_for_session,
    clear_login_failures,
    count_users,
    create_session,
    end_session,
    end_user_sessions,
    find_user_for_login,
    hash_password,
    insert_user,
    login_locked_for,
    password_problem,
    record_login_failure,
    verify_password,
)

router = APIRouter(prefix="/api/auth", tags=["auth"])

WRONG_LOGIN = "Wrong username or password."


def _check_header(request: Request) -> None:
    if request.headers.get(CSRF_HEADER) != "1":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Missing request header.")


def _is_https(request: Request) -> bool:
    if settings.session_cookie_always_secure or request.url.scheme == "https":
        return True
    return request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower() == "https"


def _set_cookie(response: Response, request: Request, token: str) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=settings.session_max_hours * 3600,
        httponly=True,
        secure=_is_https(request),
        samesite="strict",
        path="/",
    )


def _clear_cookie(response: Response, request: Request) -> None:
    response.delete_cookie(SESSION_COOKIE, path="/", httponly=True, secure=_is_https(request), samesite="strict")


def _user_out(actor: Actor) -> CurrentUserOut:
    return CurrentUserOut(
        username=actor.username,
        role=actor.role,
        kind=actor.kind,
        must_change_password=actor.must_change_password,
    )


def _setup_state() -> tuple[bool, bool, bool]:
    """(setup_required, setup_possible, default_admin_pending)."""
    with store_conn() as conn, conn.cursor() as cur:
        required = count_users(cur) == 0
        # The default admin / admin exists and has never logged in: the
        # login screen says how to get in the first time.
        cur.execute(
            "SELECT EXISTS (SELECT 1 FROM users WHERE lower(username) = %s "
            "AND last_login_at IS NULL AND NOT disabled)",
            (DEFAULT_ADMIN_USERNAME,),
        )
        default_pending = bool(cur.fetchone()[0])
    return required, bool(settings.auth_token), default_pending


@router.get("/status", response_model=AuthStatus)
async def auth_status(request: Request):
    """What the login screen needs: whether the one-time setup is still
    open, and who is logged in (null when nobody). Never a 401."""
    required, possible, default_pending = await run_in_threadpool(_setup_state)
    actor = None
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        actor = await run_in_threadpool(actor_for_session, token)
    return AuthStatus(
        setup_required=required,
        setup_possible=possible,
        default_admin_pending=default_pending,
        user=_user_out(actor) if actor else None,
        session_idle_minutes=settings.session_idle_minutes,
    )


def _login(username: str, password: str) -> tuple[Actor, str]:
    locked = login_locked_for(username)
    if locked:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many failed logins for this user. Try again in {locked} seconds.",
        )
    with store_conn() as conn, conn.cursor() as cur:
        row = find_user_for_login(cur, username)
        password_ok = verify_password(password, row[3] if row else None)
        if row is None or not password_ok or row[4]:
            record_login_failure(username)
            set_current_actor(Actor(username=username.strip()[:64] or "?", role="viewer"))
            audit("log in", None, error="wrong username or password" if row is None or not password_ok else "disabled")
            # Same message for a disabled user, so the screen doesn't confirm
            # which accounts exist.
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=WRONG_LOGIN)
        user_id, real_name, role, _hash, _disabled, must_change = row
        token = create_session(cur, user_id)
        conn.commit()
    clear_login_failures(username)
    actor = Actor(username=real_name, role=role, user_id=user_id, must_change_password=must_change)
    set_current_actor(actor)
    audit("log in", None)
    return actor, token


@router.post("/login", response_model=CurrentUserOut)
async def login(payload: LoginRequest, request: Request, response: Response):
    _check_header(request)
    actor, token = await run_in_threadpool(_login, payload.username, payload.password)
    _set_cookie(response, request, token)
    return _user_out(actor)


@router.post("/logout", status_code=204)
async def logout(request: Request, response: Response):
    _check_header(request)
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        actor = await run_in_threadpool(actor_for_session, token)
        await run_in_threadpool(end_session, token)
        if actor is not None:
            set_current_actor(actor)
            await run_in_threadpool(audit, "log out", None)
    _clear_cookie(response, request)
    response.status_code = 204
    return response


def _setup(payload: SetupRequest) -> tuple[Actor, str]:
    if not settings.auth_token:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Setup needs APP_AUTH_TOKEN as proof of access, and it isn't set. Set APP_ADMIN_USERNAME and "
            "APP_ADMIN_PASSWORD in .env instead and restart the backend.",
        )
    if not secrets.compare_digest(payload.setup_token.encode(), settings.auth_token.encode()):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="The setup token isn't APP_AUTH_TOKEN.")
    problem = password_problem(payload.password, payload.username)
    if problem:
        raise HTTPException(status_code=422, detail=problem)
    with store_conn() as conn, conn.cursor() as cur:
        # Serialises two setup attempts racing each other: only one sees 0.
        cur.execute("LOCK TABLE users IN EXCLUSIVE MODE")
        if count_users(cur) > 0:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Setup is already done. Log in instead.")
        user = insert_user(cur, payload.username, "admin", payload.password, payload.display_name)
        token = create_session(cur, user["id"])
        conn.commit()
    actor = Actor(username=user["username"], role="admin", user_id=user["id"])
    set_current_actor(actor)
    audit("create first admin", None, user["username"])
    return actor, token


@router.post("/setup", response_model=CurrentUserOut, status_code=201)
async def setup(payload: SetupRequest, request: Request, response: Response):
    """The one-time setup screen: creates the first admin while there are
    no users at all. Needs APP_AUTH_TOKEN, so only whoever installed
    DbButler can claim it."""
    _check_header(request)
    try:
        actor, token = await run_in_threadpool(_setup, payload)
    except psycopg.errors.UniqueViolation as exc:
        raise HTTPException(status_code=409, detail="Setup is already done. Log in instead.") from exc
    _set_cookie(response, request, token)
    return _user_out(actor)


def _change_password(actor: Actor, payload: PasswordChangeRequest, token: str) -> None:
    problem = password_problem(payload.new_password, actor.username)
    if problem:
        raise HTTPException(status_code=422, detail=problem)
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT password_hash FROM users WHERE id = %s", (actor.user_id,))
        row = cur.fetchone()
        if row is None or not verify_password(payload.current_password, row[0]):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="The current password is wrong.")
        if verify_password(payload.new_password, row[0]):
            raise HTTPException(status_code=422, detail="Choose a password different from the current one.")
        cur.execute(
            "UPDATE users SET password_hash = %s, must_change_password = false, updated_at = now() WHERE id = %s",
            (hash_password(payload.new_password), actor.user_id),
        )
        # Every other session of this user ends: whoever else had it is out.
        end_user_sessions(cur, actor.user_id, keep_token=token)
        conn.commit()
    audit("change own password", None)


@router.post("/password", status_code=204)
async def change_password(payload: PasswordChangeRequest, request: Request, response: Response):
    """Allowed for a user who must change their password first (which
    every other route refuses)."""
    _check_header(request)
    actor = await authenticate(request)
    if actor.kind != "user":
        raise HTTPException(status_code=400, detail="The API token has no password to change.")
    set_current_actor(actor)
    await run_in_threadpool(_change_password, actor, payload, request.cookies.get(SESSION_COOKIE, ""))
    response.status_code = 204
    return response
