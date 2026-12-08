"""PATCH /api/targets/{id}: changing the login (user and/or password) is
tested first and only saved when the test passes. A fake store and a stubbed
connection test stand in for the databases."""

import uuid
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException

from app.crypto import encrypt
from app.routers import targets
from app.schemas import TargetUpdate

TARGET_ID = uuid.UUID("8b0f4c1e-1111-4222-8333-944455556666")
NOW = datetime(2026, 11, 13, tzinfo=timezone.utc)


def returned_row(username):
    return (
        TARGET_ID, "Billing", "db1", 5432, "billing", username, "prefer", "17.2", True, NOW, None, True, NOW, None,
        False, False, True,
    )


class FakeCursor:
    def __init__(self, stored_password="old-secret", stored_user="monitor"):
        self.stored = ("db1", 5432, "billing", stored_user, encrypt(stored_password), "prefer")
        self.executed = []
        self.current = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.executed.append((" ".join(sql.split()), params))
        if sql.lstrip().startswith("SELECT host"):
            self.current = self.stored
        else:
            self.current = returned_row(params[3])

    def fetchone(self):
        return self.current


class FakeConn:
    def __init__(self, cursor):
        self._cursor = cursor
        self.committed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return self._cursor

    def commit(self):
        self.committed = True


@pytest.fixture
def store(monkeypatch):
    cursor = FakeCursor()
    conn = FakeConn(cursor)
    monkeypatch.setattr(targets, "store_conn", lambda: conn)
    return cursor, conn


def stub_test(monkeypatch, ok=True, message=None):
    calls = []

    def fake_test(host, port, dbname, username, password, sslmode):
        calls.append((username, password))
        return {"ok": ok, "pg_version": "17.2" if ok else None, "message": message}

    monkeypatch.setattr(targets, "test_connection", fake_test)
    return calls


def test_new_user_keeps_the_stored_password(store, monkeypatch):
    cursor, conn = store
    calls = stub_test(monkeypatch)
    out = targets.update_target(TARGET_ID, TargetUpdate(username="  dbbutler_ro  "))
    assert calls == [("dbbutler_ro", "old-secret")]  # tested with the stored password
    assert out.username == "dbbutler_ro"
    update_sql, params = cursor.executed[-1]
    assert "username = %s" in update_sql and params[3] == "dbbutler_ro"
    assert conn.committed


def test_new_user_and_password_together(store, monkeypatch):
    calls = stub_test(monkeypatch)
    targets.update_target(TARGET_ID, TargetUpdate(username="reporter", password="new-secret"))
    assert calls == [("reporter", "new-secret")]


def test_password_only_keeps_the_user(store, monkeypatch):
    cursor, _conn = store
    calls = stub_test(monkeypatch)
    targets.update_target(TARGET_ID, TargetUpdate(password="new-secret"))
    assert calls == [("monitor", "new-secret")]
    assert cursor.executed[-1][1][3] == "monitor"


def test_a_failing_login_is_not_saved(store, monkeypatch):
    cursor, conn = store
    stub_test(monkeypatch, ok=False, message='password authentication failed for user "typo"')
    with pytest.raises(HTTPException) as refused:
        targets.update_target(TARGET_ID, TargetUpdate(username="typo"))
    assert refused.value.status_code == 422
    assert "typo" in refused.value.detail and "Nothing was changed" in refused.value.detail
    assert not any(sql.startswith("UPDATE") for sql, _p in cursor.executed)
    assert not conn.committed


def test_empty_user_is_refused(store, monkeypatch):
    stub_test(monkeypatch)
    with pytest.raises(HTTPException) as refused:
        targets.update_target(TARGET_ID, TargetUpdate(username="   "))
    assert refused.value.status_code == 400


def test_undecryptable_password_needs_a_new_one_with_the_new_user(store, monkeypatch):
    cursor, _conn = store
    cursor.stored = ("db1", 5432, "billing", "monitor", "not-a-fernet-token", "prefer")
    stub_test(monkeypatch)
    with pytest.raises(HTTPException) as refused:
        targets.update_target(TARGET_ID, TargetUpdate(username="reporter"))
    assert refused.value.status_code == 409


def test_login_change_saves_the_role_flags(store, monkeypatch):
    cursor, _conn = store

    def fake_test(*_args):
        return {"ok": True, "pg_version": "17.2", "message": None, "is_superuser": True, "has_pg_monitor": True}

    monkeypatch.setattr(targets, "test_connection", fake_test)
    out = targets.update_target(TARGET_ID, TargetUpdate(username="postgres"))
    update_sql, params = cursor.executed[-1]
    assert "role_is_superuser = %s" in update_sql
    assert params[8] is True and params[9] is True
    assert out.role_has_pg_monitor is True


def test_read_only_alone_is_a_valid_update(store, monkeypatch):
    cursor, conn = store
    stub_test(monkeypatch)
    # The plain UPDATE branch: (name, is_active, allowed_schemas, read_only, id).
    cursor.execute = lambda sql, params=None: (
        cursor.executed.append((" ".join(sql.split()), params)),
        setattr(cursor, "current", returned_row("monitor")[:14] + (params[3], None, None)),
    )
    out = targets.update_target(TARGET_ID, TargetUpdate(read_only=True))
    update_sql, params = cursor.executed[-1]
    assert "read_only = COALESCE(%s, read_only)" in update_sql and params[3] is True
    assert out.read_only is True
    assert conn.committed


def test_address_change_is_tested_and_saved(store, monkeypatch):
    cursor, conn = store
    seen = []

    def fake_test(host, port, dbname, username, password, sslmode):
        seen.append((host, port, dbname, username, password, sslmode))
        return {"ok": True, "pg_version": "17.2", "message": None}

    monkeypatch.setattr(targets, "test_connection", fake_test)
    targets.update_target(
        TARGET_ID, TargetUpdate(host=" db2 ", port=6543, dbname="billing2", sslmode="require")
    )
    # Tested with the new address and the stored login.
    assert seen == [("db2", 6543, "billing2", "monitor", "old-secret", "require")]
    update_sql, params = cursor.executed[-1]
    assert "host = %s" in update_sql and "sslmode = %s" in update_sql
    assert params[-5:] == ("db2", 6543, "billing2", "require", TARGET_ID)
    assert conn.committed


def test_a_failing_address_is_not_saved(store, monkeypatch):
    cursor, conn = store
    stub_test(monkeypatch, ok=False, message="could not translate host name")
    with pytest.raises(HTTPException) as refused:
        targets.update_target(TARGET_ID, TargetUpdate(host="nowhere"))
    assert refused.value.status_code == 422
    assert not any(sql.startswith("UPDATE") for sql, _p in cursor.executed)
    assert not conn.committed


@pytest.mark.parametrize(
    "change",
    [{"host": "  "}, {"dbname": ""}, {"port": 0}, {"port": 70000}, {"sslmode": "sometimes"}],
)
def test_invalid_address_fields_are_refused(store, monkeypatch, change):
    stub_test(monkeypatch)
    with pytest.raises(HTTPException) as refused:
        targets.update_target(TARGET_ID, TargetUpdate(**change))
    assert refused.value.status_code == 400


def test_empty_update_is_refused(store, monkeypatch):
    stub_test(monkeypatch)
    with pytest.raises(HTTPException) as refused:
        targets.update_target(TARGET_ID, TargetUpdate())
    assert refused.value.status_code == 400
