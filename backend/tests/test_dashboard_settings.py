"""UX4: the Dashboard layout (hidden tiles, "Show trends") is per user,
falling back to the shared row until a user saves their own. Nothing here
needs a database."""

import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from app import auth
from app.auth import SESSION_COOKIE
from app.main import app
from app.routers import dashboard_settings
from app.users import Actor

client = TestClient(app)
VIEWER = Actor(username="vera", role="viewer", user_id=uuid.uuid4())
COOKIE = {"Cookie": f"{SESSION_COOKIE}=abc", auth.CSRF_HEADER: "1"}
TOKEN = {"Authorization": f"Bearer {os.environ['AUTH_TOKEN']}"}
NOW = datetime(2026, 11, 27, tzinfo=timezone.utc)
MIGRATION = (
    Path(dashboard_settings.__file__).resolve().parents[1] / "db" / "migrations" / "018_user_dashboard_settings.sql"
)


class FakeStore:
    """Holds the shared row and the per-user rows; answers the router's SQL."""

    def __init__(self, shared=("wait_events",), users=None):
        self.shared = list(shared)
        self.users = dict(users or {})
        self.result = None
        self.statements = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return self

    def commit(self):
        pass

    def execute(self, sql, params=None):
        self.statements.append(sql.split()[0])
        if "FROM user_dashboard_settings" in sql:
            row = self.users.get(params[0])
            self.result = (row["hidden"], row["show_trends"], NOW) if row else None
        elif "FROM dashboard_settings" in sql:
            self.result = (self.shared, NOW)
        elif "INSERT INTO user_dashboard_settings" in sql:
            before = self.users.get(params["user_id"], {"show_trends": False})
            show = params["show_trends"] if params["show_trends"] is not None else before["show_trends"]
            self.users[params["user_id"]] = {"hidden": list(params["hidden"]), "show_trends": show}
        elif sql.startswith("UPDATE dashboard_settings"):
            self.shared = list(params[0])

    def fetchone(self):
        return self.result


def _setup(monkeypatch, actor, store):
    monkeypatch.setattr(auth, "actor_for_session", lambda _token: actor)
    monkeypatch.setattr(dashboard_settings, "store_conn", lambda: store)


def test_a_user_without_a_layout_gets_the_shared_one(monkeypatch):
    _setup(monkeypatch, VIEWER, FakeStore())
    body = client.get("/api/dashboard-settings", headers=COOKIE).json()
    assert body["hidden_categories"] == ["wait_events"]
    assert body["personal"] is False and body["show_trends"] is False


def test_a_viewer_saves_their_own_layout_and_the_shared_one_is_untouched(monkeypatch):
    store = FakeStore()
    _setup(monkeypatch, VIEWER, store)

    response = client.put(
        "/api/dashboard-settings", headers=COOKIE, json={"hidden_categories": ["disk"], "show_trends": True}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["hidden_categories"], body["show_trends"], body["personal"]) == (["disk"], True, True)
    assert store.shared == ["wait_events"]

    # Leaving show_trends out keeps it.
    body = client.put("/api/dashboard-settings", headers=COOKIE, json={"hidden_categories": []}).json()
    assert (body["hidden_categories"], body["show_trends"]) == ([], True)


def test_the_api_token_edits_the_shared_default(monkeypatch):
    store = FakeStore()
    monkeypatch.setattr(dashboard_settings, "store_conn", lambda: store)
    body = client.put("/api/dashboard-settings", headers=TOKEN, json={"hidden_categories": ["io"]}).json()
    assert store.shared == ["io"] and body["personal"] is False
    assert store.users == {}


def test_migration_018_is_additive():
    sql = MIGRATION.read_text(encoding="utf-8").upper()
    assert "CREATE TABLE IF NOT EXISTS USER_DASHBOARD_SETTINGS" in sql
    for forbidden in ("DROP ", "ALTER ", "RENAME", "TRUNCATE"):
        assert forbidden not in sql
