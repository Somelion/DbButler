import os

# app/config.py refuses to load with the insecure default secret key or a
# short auth token — give the test process real-looking values before any
# app module is imported. Nothing here connects to a database.
os.environ.setdefault("SECRET_KEY", "test-secret-key-" + "0" * 48)
os.environ.setdefault("AUTH_TOKEN", "test-auth-token-" + "0" * 48)

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def audit_rows(monkeypatch):
    """audit() also writes to the store's audit_log (Sprint 16); tests have
    no store, so the rows are collected here instead."""
    from app import logging_setup

    rows: list[dict] = []
    monkeypatch.setattr(logging_setup, "write_audit_row", rows.append)
    return rows
