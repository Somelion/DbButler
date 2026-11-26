"""Query History endpoints: queryids round-trip through the browser as text.

A pg_stat_statements queryid is a 64-bit integer. Sent as a JSON number the
browser rounds it, the rounded id is sent back as ?queryids=, and the history
lookup matches nothing — Compare and Deep-Dive then show no data.
"""

import os
import uuid
from datetime import datetime, timezone

from fastapi.testclient import TestClient

from app.main import app
from app.routers import query_history

BIG_QUERYID = -8970537398543427781  # well past 2**53, like real queryids
TARGET_ID = uuid.UUID("8b0f4c1e-1111-4222-8333-944455556666")
AUTH = {"Authorization": f"Bearer {os.environ['AUTH_TOKEN']}"}
TS = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)


class FakeCursor:
    def __init__(self, rows):
        self.rows = rows
        self.executed = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchall(self):
        return self.rows


class FakeConn:
    def __init__(self, cursor):
        self._cursor = cursor

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return self._cursor


def _client(monkeypatch, rows):
    cursor = FakeCursor(rows)
    monkeypatch.setattr(query_history, "store_conn", lambda: FakeConn(cursor))
    return TestClient(app, headers=AUTH), cursor


def test_summary_sends_queryid_as_text(monkeypatch):
    client, _ = _client(monkeypatch, [(BIG_QUERYID, "SELECT 1", 10, 50.0, TS)])
    body = client.get(f"/api/targets/{TARGET_ID}/query-history/summary").json()
    assert body["queries"][0]["queryid"] == str(BIG_QUERYID)


def test_history_matches_the_exact_queryid_sent_back(monkeypatch):
    client, cursor = _client(monkeypatch, [(BIG_QUERYID, "SELECT 1", TS, 4, 2.5, 8)])
    body = client.get(
        f"/api/targets/{TARGET_ID}/query-history", params={"hours": 24, "queryids": [str(BIG_QUERYID)]}
    ).json()
    _sql, params = cursor.executed[0]
    assert params[1] == [BIG_QUERYID]  # unrounded
    assert body["queries"][0]["queryid"] == str(BIG_QUERYID)
    assert body["queries"][0]["points"][0]["rows_per_call"] == 2.0
