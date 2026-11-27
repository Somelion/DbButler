"""UX3: "Remind me in 7 days" on the superuser warning — per user, any
role, and written to the audit log. Nothing here needs a database."""

import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from app import auth
from app.auth import SESSION_COOKIE
from app.main import app
from app.routers import notices
from app.users import Actor

client = TestClient(app)
TARGET_ID = uuid.UUID("11111111-2222-4333-8444-555555555555")
VIEWER = Actor(username="vera", role="viewer", user_id=uuid.uuid4())
COOKIE = {"Cookie": f"{SESSION_COOKIE}=abc", auth.CSRF_HEADER: "1"}
SNOOZE_URL = f"/api/targets/{TARGET_ID}/notices/superuser/snooze"
MIGRATION = Path(notices.__file__).resolve().parents[1] / "db" / "migrations" / "017_notice_snoozes.sql"


class FakeStore:
    def __init__(self, rows=()):
        self.rows = list(rows)
        self.executed = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return self

    def commit(self):
        pass

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchall(self):
        return self.rows


def _as(monkeypatch, actor):
    monkeypatch.setattr(auth, "actor_for_session", lambda _token: actor)


def _store(monkeypatch, rows=()):
    store = FakeStore(rows)
    monkeypatch.setattr(notices, "store_conn", lambda: store)
    return store


def test_a_viewer_can_snooze_for_themselves_and_it_is_audited(monkeypatch, audit_rows):
    _as(monkeypatch, VIEWER)
    store = _store(monkeypatch)
    before = datetime.now(timezone.utc)

    response = client.put(SNOOZE_URL, headers=COOKIE, json={"days": 7})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["notice"] == "superuser"
    until = datetime.fromisoformat(body["until"])
    assert before + timedelta(days=7) <= until <= datetime.now(timezone.utc) + timedelta(days=7)
    ((sql, params),) = store.executed
    assert "INSERT INTO notice_snoozes" in sql
    assert params["user_id"] == VIEWER.user_id and params["target_id"] == TARGET_ID
    assert [(r["username"], r["action"], r["detail"], r["result"]) for r in audit_rows] == [
        ("vera", "snooze warning", "superuser for 7 days", "ok")
    ]


def test_snooze_defaults_to_seven_days_and_caps_at_thirty(monkeypatch):
    _as(monkeypatch, VIEWER)
    _store(monkeypatch)
    until = datetime.fromisoformat(client.put(SNOOZE_URL, headers=COOKIE).json()["until"])
    assert timedelta(days=6, hours=23) < until - datetime.now(timezone.utc) <= timedelta(days=7)
    assert client.put(SNOOZE_URL, headers=COOKIE, json={"days": 31}).status_code == 422


def test_only_known_notices(monkeypatch):
    _as(monkeypatch, VIEWER)
    _store(monkeypatch)
    url = f"/api/targets/{TARGET_ID}/notices/anything/snooze"
    assert client.put(url, headers=COOKIE, json={}).status_code == 422


def test_show_again_deletes_and_is_audited(monkeypatch, audit_rows):
    _as(monkeypatch, VIEWER)
    store = _store(monkeypatch)
    assert client.delete(SNOOZE_URL, headers=COOKIE).status_code == 204
    assert "DELETE FROM notice_snoozes" in store.executed[0][0]
    assert audit_rows[-1]["action"] == "show warning again"


def test_list_returns_only_the_callers_active_snoozes(monkeypatch):
    _as(monkeypatch, VIEWER)
    until = datetime(2030, 1, 1, tzinfo=timezone.utc)
    store = _store(monkeypatch, rows=[(TARGET_ID, "superuser", until)])
    body = client.get("/api/notices/snoozes", headers=COOKIE).json()
    assert body == {"snoozes": [{"target_id": str(TARGET_ID), "notice": "superuser", "until": "2030-01-01T00:00:00Z"}]}
    sql, params = store.executed[0]
    assert "until > now()" in sql and params == {"user_id": VIEWER.user_id}


def test_the_api_token_has_no_person_to_remember_for(monkeypatch):
    import os

    _store(monkeypatch)
    token = {"Authorization": f"Bearer {os.environ['AUTH_TOKEN']}"}
    assert client.get("/api/notices/snoozes", headers=token).json() == {"snoozes": []}
    assert client.put(SNOOZE_URL, headers=token, json={}).status_code == 400


def test_migration_017_is_additive():
    sql = MIGRATION.read_text(encoding="utf-8").upper()
    assert "CREATE TABLE IF NOT EXISTS NOTICE_SNOOZES" in sql
    for forbidden in ("DROP ", "ALTER ", "RENAME", "TRUNCATE"):
        assert forbidden not in sql
