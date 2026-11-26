"""Security audit 2026-11-25 (docs/security_audit_251126.md): the fixes that
live in deployment files rather than Python — compose, nginx, the UI's
HTML — checked as text so a later edit can't quietly undo them. The code
side of each fix is tested next to its module (test_api.py, test_time_machine.py,
test_ecosystem.py, test_query_guard.py)."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def _code(text: str, comment: str = "#") -> str:
    return "\n".join(line.split(comment, 1)[0] for line in text.splitlines())


# --- M1: backend port and forwarded headers --------------------------------------


def test_backend_port_is_published_on_localhost_by_default():
    compose = _code(_read("docker-compose.yml"))
    backend = compose.split("pgdba-backend:", 1)[1].split("pgdba-ui:", 1)[0]
    ports = re.findall(r'-\s*"([^"]+:8000)"', backend)
    assert ports == ["${BACKEND_BIND:-127.0.0.1}:${BACKEND_PORT:-8000}:8000"]


def test_backend_trusts_forwarded_headers_only_from_private_networks():
    compose = _code(_read("docker-compose.yml"))
    match = re.search(r"FORWARDED_ALLOW_IPS:\s*\$\{APP_FORWARDED_ALLOW_IPS:-([^}]+)\}", compose)
    assert match is not None
    assert "*" not in match.group(1)
    assert set(match.group(1).split(",")) == {"172.16.0.0/12", "192.168.0.0/16", "10.0.0.0/8"}


def test_login_audit_line_names_the_client_address():
    from starlette.requests import Request

    from app.routers.auth import _client_detail

    scope = {"type": "http", "headers": [], "method": "POST", "path": "/", "client": ("203.0.113.7", 50000)}
    assert _client_detail(Request(scope)) == "from 203.0.113.7"
    assert _client_detail(Request({**scope, "client": None})) == ""


# --- M4: login rate limit in nginx ------------------------------------------------


def test_nginx_rate_limits_login_per_client_address():
    zone = _code(_read("ui/nginx.conf"))
    assert re.search(r"limit_req_zone \$binary_remote_addr zone=dbbutler_login:\d+m rate=\d+r/m;", zone)

    app_conf = _code(_read("ui/nginx/app.conf"))
    block = app_conf.split("location = /api/auth/login {", 1)[1].split("}", 1)[0]
    assert "limit_req zone=dbbutler_login" in block
    assert "limit_req_status 429;" in block
    assert "proxy_pass http://$backend;" in block
    # The 429 carries the backend's JSON shape, so the login screen shows it.
    limited = app_conf.split("location @login_rate_limited {", 1)[1].split("}", 1)[0]
    assert "default_type application/json;" in limited
    assert '"detail":' in limited


# --- M5: Content-Security-Policy and the sandboxed plan viewer --------------------


def _csp() -> dict[str, list[str]]:
    headers = _code(_read("ui/nginx/security-headers.conf"))
    value = re.search(r'add_header Content-Security-Policy "([^"]+)" always;', headers).group(1)
    return {d.split()[0]: d.split()[1:] for d in (part.strip() for part in value.split(";")) if d}


def test_csp_allows_scripts_from_this_origin_only():
    csp = _csp()
    assert "'self'" in csp["script-src"]
    assert not {"'unsafe-inline'", "'unsafe-eval'", "*", "data:", "blob:"} & set(csp["script-src"])
    assert csp["object-src"] == ["'none'"]
    assert csp["frame-ancestors"] == ["'self'"]
    assert csp["base-uri"] == ["'self'"]
    assert csp["form-action"] == ["'self'"]
    assert csp["connect-src"] == ["'self'"]


def test_security_headers_are_on_every_response_and_assets_allow_the_sandboxed_viewer():
    app_conf = _code(_read("ui/nginx/app.conf"))
    include = "include /etc/nginx/dbbutler/security-headers.conf;"
    server_level = app_conf.split("location", 1)[0]
    assert include in server_level
    assets = app_conf.split("location /assets/ {", 1)[1].split("}", 1)[0]
    # A location with its own add_header loses the server-level ones.
    assert include in assets
    assert 'add_header Access-Control-Allow-Origin "*" always;' in assets
    # Any other location that adds headers must include them too.
    for block in re.findall(r"location[^{]*\{([^}]*)\}", app_conf):
        if "add_header" in block:
            assert include in block
    dockerfile = _read("ui/Dockerfile")
    assert "COPY nginx/security-headers.conf /etc/nginx/dbbutler/security-headers.conf" in dockerfile


@pytest.mark.parametrize("page", ["ui/index.html", "ui/plan-viewer.html"])
def test_pages_have_no_inline_script(page):
    html = _read(page)
    for attributes, body in re.findall(r"<script([^>]*)>(.*?)</script>", html, flags=re.DOTALL):
        assert "src=" in attributes and not body.strip(), f"inline script in {page}"


def test_plan_viewer_iframe_is_sandboxed_without_same_origin():
    frame = _read("ui/src/components/PlanViewerFrame.jsx")
    sandbox = re.search(r'sandbox="([^"]*)"', frame)
    assert sandbox is not None
    assert sandbox.group(1).split() == ["allow-scripts"]
    # Replies only from the sandboxed (opaque-origin) frame's own window.
    assert 'event.origin !== "null"' in frame
    assert "event.source !== frameRef.current?.contentWindow" in frame

    viewer = _read("ui/src/planViewer/main.js")
    assert "event.origin !== parentOrigin" in viewer and "event.source !== window.parent" in viewer
    # The storage stand-in must load before pev2 reads localStorage.
    imports = re.findall(r'^import .*?"([^"]+)";', viewer, flags=re.MULTILINE)
    assert imports.index("./storageShim.js") < imports.index("pev2")
