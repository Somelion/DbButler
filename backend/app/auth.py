"""Who may call the API (Sprint 16: local users with roles).

Every /api/* route depends on require_auth. A request is accepted with
either
- the HttpOnly session cookie set at login (app/users.py), as that user, or
- `Authorization: Bearer <AUTH_TOKEN>`, the API token for scripts, which
  acts as an admin and is audited as "api-token".

Then the route's role is checked, server-side: viewer < dba < admin.
- GET routes need viewer, any other method needs dba, unless the endpoint
  says otherwise with @requires_role (admin for users, connections and
  settings; viewer for the few POSTs that only read, like the migration
  linter).
- A viewer therefore can't call any write action or AI feature: a direct
  API call gets the same 403 the hidden button would have led to.

Cookie-authenticated writes must also carry the X-DbButler-Request header.
The UI always sends it; a cross-site form or image can't, and a
cross-origin fetch can't add it without a CORS preflight the backend
refuses (SameSite=Strict already keeps the cookie off cross-site requests;
this is the second lock).

require_auth is async on purpose: it sets the acting user in a context
variable, and only a dependency that runs in the request's own task (not a
worker thread) passes that on to the sync endpoint and to audit().

The MCP and metrics tokens are separate and unchanged (require_mcp_token,
require_metrics_token below).
"""

import contextvars
import secrets

from fastapi import Header, HTTPException, Request, status
from fastapi.concurrency import run_in_threadpool

from app.config import settings
from app.users import API_TOKEN_ACTOR, ROLE_RANK, Actor, actor_for_session

SESSION_COOKIE = "dbbutler_session"
CSRF_HEADER = "X-DbButler-Request"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

_current_actor: contextvars.ContextVar[Actor | None] = contextvars.ContextVar("dbbutler_actor", default=None)


def current_actor() -> Actor | None:
    """The user the current request is from; None outside a request (the
    scheduler)."""
    return _current_actor.get()


def set_current_actor(actor: Actor | None) -> contextvars.Token:
    return _current_actor.set(actor)


def reset_current_actor(token: contextvars.Token) -> None:
    """Undoes a set_current_actor() — for work done on a user's behalf
    outside their request (a background job)."""
    _current_actor.reset(token)


def requires_role(role: str):
    """Marks an endpoint as needing a role other than the default (viewer
    for GET, dba otherwise). Put it under the @router decorator."""
    if role not in ROLE_RANK:
        raise ValueError(f"unknown role {role!r}")

    def mark(endpoint):
        endpoint.__dbbutler_role__ = role
        return endpoint

    return mark


def required_role(endpoint, method: str) -> str:
    explicit = getattr(endpoint, "__dbbutler_role__", None)
    if explicit:
        return explicit
    return "viewer" if method.upper() in SAFE_METHODS else "dba"


def bearer_matches(authorization: str | None, token: str) -> bool:
    # Compared as bytes: compare_digest raises TypeError (a 500) on a str
    # holding non-ASCII characters, which any client can send in a header.
    expected = f"Bearer {token}".encode()
    return bool(authorization) and secrets.compare_digest(authorization.encode("utf-8", "surrogateescape"), expected)



async def authenticate(request: Request) -> Actor:
    """The actor behind a request, or 401. Doesn't check roles."""
    authorization = request.headers.get("authorization")
    if authorization:
        if settings.auth_token and bearer_matches(authorization, settings.auth_token):
            return API_TOKEN_ACTOR
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or missing auth token.")
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        actor = await run_in_threadpool(actor_for_session, token)
        if actor is not None:
            return actor
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Your session has ended. Log in again.")
    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Log in to continue.")


async def require_auth(request: Request) -> Actor:
    actor = await authenticate(request)
    method = request.method.upper()
    if actor.kind == "user" and method not in SAFE_METHODS and request.headers.get(CSRF_HEADER) != "1":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Missing request header.")
    if actor.must_change_password:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Change your password before you continue."
        )
    endpoint = request.scope.get("endpoint")
    role = required_role(endpoint, method)
    if not actor.can(role):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Your role ({actor.role}) can't do this. It needs the {role} role.",
        )
    set_current_actor(actor)
    return actor


def _require_integration_token(token: str, authorization: str | None) -> None:
    """An integration endpoint whose token isn't configured doesn't exist
    (404) — it's opt-in."""
    if not token:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")
    if not bearer_matches(authorization, token):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or missing token.")


def require_mcp_token(authorization: str | None = Header(default=None)) -> None:
    """MCP_TOKEN, for the read-only MCP endpoint only (routers/mcp.py)."""
    _require_integration_token(settings.mcp_token, authorization)


def require_metrics_token(authorization: str | None = Header(default=None)) -> None:
    """METRICS_TOKEN, for the Prometheus endpoint only (routers/prometheus.py)."""
    _require_integration_token(settings.metrics_token, authorization)
