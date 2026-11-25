"""Sprint 16 (16.4.1): an on-prem install fetches nothing from the internet
at runtime. These checks keep it that way in the source; the running
install is checked by scripts/check-offline.sh."""

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
APP = REPO / "backend" / "app"

# The only modules allowed to open HTTP connections, each to an address an
# admin configured: the AI provider (the local model, or Gemini when an
# admin entered its key), alert webhooks, and the node_exporter /
# Prometheus / backup exporter inside the customer's network.
ALLOWED_HTTP_MODULES = {"ai_providers.py", "alerting.py", "host_metrics.py"}
_HTTP_IMPORT = re.compile(
    r"^\s*(import requests|from requests|import urllib\.request|from urllib\.request|import urllib3|import httpx|"
    r"from httpx|import http\.client|from http\.client|import aiohttp)",
    re.MULTILINE,
)


def test_only_known_modules_make_http_calls():
    found = {
        path.name for path in APP.rglob("*.py") if _HTTP_IMPORT.search(path.read_text(encoding="utf-8"))
    }
    assert found <= ALLOWED_HTTP_MODULES, found - ALLOWED_HTTP_MODULES


_EXTERNAL_ASSET = re.compile(r"<(script|link)[^>]+(src|href)=\"https?://", re.IGNORECASE)


def test_ui_pages_load_nothing_from_other_hosts():
    ui = REPO / "ui"
    if not ui.is_dir():  # backend-only checkout
        return
    for page in ("index.html", "plan-viewer.html"):
        path = ui / page
        if path.exists():
            assert not _EXTERNAL_ASSET.search(path.read_text(encoding="utf-8")), page


def test_ui_sources_use_no_cdn_or_web_fonts():
    src = REPO / "ui" / "src"
    if not src.is_dir():
        return
    pattern = re.compile(r"fonts\.googleapis|fonts\.gstatic|cdn\.jsdelivr|unpkg\.com|cdnjs\.|@import\s+url\(\s*['\"]?https?:")
    offenders = [
        str(path.relative_to(src))
        for path in src.rglob("*")
        if path.suffix in {".js", ".jsx", ".css", ".html"} and pattern.search(path.read_text(encoding="utf-8"))
    ]
    assert offenders == []


def test_compose_never_forces_a_pull():
    compose = (REPO / "docker-compose.yml").read_text(encoding="utf-8")
    assert "pull_policy: always" not in compose
    # The app's own images are named, so the offline bundle can save and load
    # them and an offline install runs them without building.
    assert "image: dbbutler-backend:" in compose
    assert "image: dbbutler-ui:" in compose
