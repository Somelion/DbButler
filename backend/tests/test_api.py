"""HTTP-level checks through FastAPI's TestClient. The client is created
without a `with` block, so the app's lifespan (store migrations, scheduler)
never runs — nothing here needs a database."""

import os
import re

import pytest
from fastapi.testclient import TestClient

import app.main as main_module
from app.main import app
from app.version import APP_VERSION

client = TestClient(app)
AUTH = {"Authorization": f"Bearer {os.environ['AUTH_TOKEN']}"}


def test_health_is_open():
    assert client.get("/health").json() == {"status": "ok"}


@pytest.mark.parametrize("path", ["/version", "/api/version"])
def test_version_is_open_and_matches_the_version_file(path):
    response = client.get(path)
    assert response.status_code == 200
    assert response.json() == {"version": APP_VERSION}
    assert APP_VERSION != "unknown"


def test_api_requires_the_token():
    assert client.get("/api/auth/check").status_code == 401
    assert client.get("/api/auth/check", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/api/auth/check", headers=AUTH).json() == {
        "ok": True,
        "username": "api-token",
        "role": "admin",
        "kind": "api-token",
    }


def test_non_ascii_auth_header_is_a_401_not_a_500():
    response = client.get("/api/auth/check", headers={"Authorization": "Bearer töken".encode("latin-1")})
    assert response.status_code == 401


def test_every_api_route_is_protected():
    # /api/auth/* checks what it needs itself (log in, log out, a password
    # change), see routers/auth.py.
    open_paths = {
        "/api/version",
        "/api/auth/status",
        "/api/auth/login",
        "/api/auth/logout",
        "/api/auth/password",
    }
    # The machine integrations carry their own narrower token instead.
    integration_guards = {"/api/mcp": "require_mcp_token", "/api/metrics": "require_metrics_token", "/metrics": "require_metrics_token"}
    # FastAPI 0.16x keeps an included router as one private entry in
    # app.routes (its dependencies aren't on the route objects), so this
    # checks behaviour: every API route answers 401 without credentials,
    # before any handler or parameter validation runs.
    routers = [value for name, value in vars(main_module).items() if name.endswith("_router")]
    routes = [*app.router.routes, *(route for router in routers for route in router.routes)]
    checked = 0
    for route in routes:
        path = getattr(route, "path", "")
        if path in integration_guards:
            names = [dep.call.__name__ for dep in route.dependant.dependencies]
            assert names == [integration_guards[path]], path
            continue
        if not path.startswith("/api/") or path in open_paths:
            continue
        url = re.sub(r"\{[^}]+\}", "11111111-2222-4333-8444-555555555555", path)
        for method in route.methods - {"HEAD", "OPTIONS"}:
            response = client.request(method, url, json={})
            assert response.status_code == 401, (method, path, response.status_code)
            checked += 1
    assert checked > 120


def test_openapi_reports_the_app_version():
    assert app.version == APP_VERSION
    assert app.title == "DbButler API"


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"])
def test_api_docs_are_not_served(path):
    # Security audit 2026-11-25, M1: unauthenticated, they mapped every route.
    assert client.get(path).status_code == 404


def _request(scheme: str, headers: dict[str, str]):
    from starlette.requests import Request

    raw = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    scope = {"type": "http", "scheme": scheme, "server": ("testserver", 80), "headers": raw, "method": "GET"}
    return Request({**scope, "path": "/", "query_string": b""})


def test_session_cookie_secure_flag_ignores_a_client_sent_forwarded_proto(monkeypatch):
    # uvicorn applies X-Forwarded-Proto to the scheme only from a trusted
    # proxy (FORWARDED_ALLOW_IPS); a header that reaches the app untouched
    # came from somewhere else and mustn't decide (audit M1).
    from app.routers import auth as auth_router

    monkeypatch.setattr(auth_router.settings, "session_cookie_always_secure", False)
    assert auth_router._is_https(_request("http", {"X-Forwarded-Proto": "https"})) is False
    assert auth_router._is_https(_request("https", {})) is True
    monkeypatch.setattr(auth_router.settings, "session_cookie_always_secure", True)
    assert auth_router._is_https(_request("http", {})) is True
